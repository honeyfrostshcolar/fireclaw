"""ROS visual observation adapters (RGB-only default + opt-in RGB-D + TF)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
import math
import threading
import time
from typing import Any, Callable

from .depth_grounding import (
    CameraIntrinsics,
    DepthFrame,
    RigidTransform3D,
    decode_depth_message,
    parse_camera_info_message,
)


@dataclass(frozen=True)
class RgbFrame:
    jpeg: bytes
    thumbnail: bytes
    observed_at: str
    received_at: float
    frame_id: str
    sensor_stamp: float
    width: int
    height: int


@dataclass(frozen=True)
class RgbdSample:
    """Bundled RGB observation plus optional aligned depth, intrinsics, and TF."""

    rgb: RgbFrame
    depth: DepthFrame | None = None
    camera_info: CameraIntrinsics | None = None
    camera_to_map: RigidTransform3D | None = None
    depth_to_map: RigidTransform3D | None = None
    tf_age_seconds: float | None = None
    tf_error: str | None = None


def encode_rgb_message(message: Any, *, received_at: float, max_bytes: int) -> RgbFrame:
    # Lazy optional dependency: disabled Plugin registrations need no Pillow/ROS.
    from PIL import Image

    encodings = {"rgb8": ("RGB", 3), "bgr8": ("BGR", 3), "rgba8": ("RGBA", 4),
                 "bgra8": ("BGRA", 4), "mono8": ("L", 1)}
    if message.encoding not in encodings:
        raise ValueError("unsupported_rgb_encoding")
    raw_mode, channels = encodings[message.encoding]
    width, height, step = int(message.width), int(message.height), int(message.step)
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError("invalid_rgb_dimensions")
    if step < width * channels or step > 4096 * 4:
        raise ValueError("invalid_rgb_stride")
    if len(message.data) != step * height or len(message.data) > 32 * 1024 * 1024:
        raise ValueError("invalid_rgb_buffer")
    mode = "L" if channels == 1 else "RGBA" if channels == 4 else "RGB"
    image = Image.frombytes(mode, (width, height), bytes(message.data), "raw", raw_mode, step)
    image = image.convert("RGB")
    image.thumbnail((640, 480))
    thumb = image.resize((16, 12)).tobytes()
    for quality in (80, 65, 45):
        output = BytesIO()
        image.save(output, format="JPEG", quality=quality)
        jpeg = output.getvalue()
        if len(jpeg) <= max_bytes:
            break
    else:
        raise ValueError("image_byte_limit")
    stamp = float(message.header.stamp.to_sec())
    if not math.isfinite(stamp) or stamp < 0:
        raise ValueError("invalid_rgb_timestamp")
    return RgbFrame(
        jpeg=jpeg, thumbnail=thumb,
        # Wall acquisition/receipt time is used in memory. ROS simulated time
        # is retained separately; it must not be interpreted as Unix time.
        observed_at=datetime.now(timezone.utc).isoformat(),
        received_at=received_at, frame_id=str(message.header.frame_id)[:128],
        sensor_stamp=stamp, width=image.width, height=image.height,
    )


class Ros1RgbSource:
    """Owns only its subscriber. Adopts, never initializes/shuts down rospy."""

    def __init__(self, topic: str, sample_interval: float, max_bytes: int) -> None:
        self.topic = topic
        self.sample_interval = sample_interval
        self.max_bytes = max_bytes
        self._subscriber: Any = None
        self._last_sample = float("-inf")
        self._lock = threading.Lock()
        self.last_error: str | None = None

    def start(self, consumer: Callable[[RgbFrame], None]) -> None:
        import PIL.Image  # Fail at service startup, not once per incoming frame.
        import rospy
        from sensor_msgs.msg import Image

        if not rospy.core.is_initialized():
            raise RuntimeError("rgb_source_requires_started_ros_runtime")
        if self._subscriber is not None:
            return

        def on_image(message: Any) -> None:
            now = time.monotonic()
            if not self._lock.acquire(blocking=False):
                return
            try:
                if now - self._last_sample < self.sample_interval:
                    return
                self._last_sample = now
                consumer(encode_rgb_message(message, received_at=now, max_bytes=self.max_bytes))
                self.last_error = None
            except Exception as exc:
                # No ROS buffers/image bytes or provider text in diagnostics.
                self.last_error = type(exc).__name__
            finally:
                self._lock.release()

        self._subscriber = rospy.Subscriber(
            self.topic, Image, on_image, queue_size=1, buff_size=4 * 1024 * 1024,
        )

    def stop(self) -> None:
        subscriber, self._subscriber = self._subscriber, None
        if subscriber is not None:
            subscriber.unregister()


class Ros1RgbdSource:
    """Opt-in RGB + aligned depth + CameraInfo + TF adapter."""

    def __init__(
        self,
        topic: str,
        depth_topic: str,
        camera_info_topic: str,
        map_frame: str,
        sample_interval: float,
        max_bytes: int,
        *,
        allow_latest_tf_fallback: bool = True,
    ) -> None:
        self.topic = topic
        self.depth_topic = depth_topic
        self.camera_info_topic = camera_info_topic
        self.map_frame = map_frame
        self.sample_interval = sample_interval
        self.max_bytes = max_bytes
        self.allow_latest_tf_fallback = bool(allow_latest_tf_fallback)
        self._rgb_sub: Any = None
        self._depth_sub: Any = None
        self._info_sub: Any = None
        self._tf_buffer: Any = None
        self._tf_listener: Any = None
        self._latest_depth: DepthFrame | None = None
        self._depth_frames: deque[DepthFrame] = deque(maxlen=8)
        self._latest_info: CameraIntrinsics | None = None
        self._last_sample = float("-inf")
        self._lock = threading.Lock()
        self.last_error: str | None = None

    def start(self, consumer: Callable[[RgbdSample], None]) -> None:
        import PIL.Image
        import rospy
        from sensor_msgs.msg import CameraInfo, Image
        import tf2_ros

        if not rospy.core.is_initialized():
            raise RuntimeError("rgbd_source_requires_started_ros_runtime")
        if self._rgb_sub is not None:
            return

        if self._tf_buffer is None or self._tf_listener is None:
            self._tf_buffer = tf2_ros.Buffer()
            self._tf_listener = tf2_ros.TransformListener(self._tf_buffer)

        def on_depth(message: Any) -> None:
            now = time.monotonic()
            try:
                frame = decode_depth_message(message, received_at=now)
            except Exception as exc:
                with self._lock:
                    self.last_error = type(exc).__name__
                return
            with self._lock:
                self._latest_depth = frame
                self._depth_frames.append(frame)

        def on_info(message: Any) -> None:
            try:
                info = parse_camera_info_message(message)
            except Exception as exc:
                with self._lock:
                    self.last_error = type(exc).__name__
                return
            with self._lock:
                self._latest_info = info

        def on_rgb(message: Any) -> None:
            now = time.monotonic()
            if not self._lock.acquire(blocking=False):
                return
            try:
                if now - self._last_sample < self.sample_interval:
                    return
                self._last_sample = now
                rgb = encode_rgb_message(message, received_at=now, max_bytes=self.max_bytes)
                if rgb.sensor_stamp > 0.0 and self._depth_frames:
                    stamped_depths = [item for item in self._depth_frames if item.sensor_stamp > 0.0]
                    depth = (
                        min(stamped_depths, key=lambda item: abs(item.sensor_stamp - rgb.sensor_stamp))
                        if stamped_depths
                        else self._latest_depth
                    )
                else:
                    depth = self._latest_depth
                info = self._latest_info
            except Exception as exc:
                self.last_error = type(exc).__name__
                return
            finally:
                self._lock.release()

            camera_to_map, tf_age, tf_error, used_fallback = self._lookup_transform_at_stamp(
                rospy,
                raw_source_frame=rgb.frame_id,
                sensor_stamp=rgb.sensor_stamp,
                allow_latest_fallback=self.allow_latest_tf_fallback,
                missing_error="missing_camera_transform",
            )
            depth_to_map: RigidTransform3D | None = None
            if (
                depth is not None
                and camera_to_map is not None
                and not used_fallback
                and depth.sensor_stamp > 0.0
                and rgb.sensor_stamp > 0.0
                and abs(float(rgb.sensor_stamp) - float(depth.sensor_stamp)) > 0.02
            ):
                depth_to_map, _, _, _ = self._lookup_transform_at_stamp(
                    rospy,
                    raw_source_frame=(depth.frame_id or rgb.frame_id),
                    sensor_stamp=depth.sensor_stamp,
                    allow_latest_fallback=False,
                    missing_error="missing_depth_transform",
                )
            consumer(
                RgbdSample(
                    rgb=rgb,
                    depth=depth,
                    camera_info=info,
                    camera_to_map=camera_to_map,
                    depth_to_map=depth_to_map,
                    tf_age_seconds=tf_age,
                    tf_error=tf_error,
                )
            )
            with self._lock:
                self.last_error = None

        self._depth_sub = rospy.Subscriber(
            self.depth_topic, Image, on_depth, queue_size=1, buff_size=8 * 1024 * 1024,
        )
        self._info_sub = rospy.Subscriber(
            self.camera_info_topic, CameraInfo, on_info, queue_size=1,
        )
        self._rgb_sub = rospy.Subscriber(
            self.topic, Image, on_rgb, queue_size=1, buff_size=4 * 1024 * 1024,
        )

    def _lookup_transform_at_stamp(
        self,
        rospy: Any,
        *,
        raw_source_frame: str,
        sensor_stamp: float,
        allow_latest_fallback: bool,
        missing_error: str = "missing_camera_transform",
    ) -> tuple[RigidTransform3D | None, float | None, str | None, bool]:
        source_frame = (raw_source_frame or "").lstrip("/")
        target_frame = self.map_frame.lstrip("/")
        if not source_frame or not target_frame or self._tf_buffer is None:
            return None, None, missing_error, False
        try:
            transform = None
            used_fallback = False
            if sensor_stamp > 0.0:
                try:
                    transform = self._tf_buffer.lookup_transform(
                        target_frame,
                        source_frame,
                        rospy.Time.from_sec(sensor_stamp),
                        rospy.Duration(0.05),
                    )
                except Exception:
                    transform = None
            if transform is None:
                if not allow_latest_fallback:
                    return None, None, missing_error, False
                used_fallback = True
                transform = self._tf_buffer.lookup_transform(
                    target_frame,
                    source_frame,
                    rospy.Time(0),
                    rospy.Duration(0),
                )
            tr = transform.transform.translation
            rot = transform.transform.rotation
            tf_stamp = float(transform.header.stamp.to_sec())
            tf_age = abs(sensor_stamp - tf_stamp) if tf_stamp > 0.0 else 0.0
            return (
                RigidTransform3D(
                    translation=(float(tr.x), float(tr.y), float(tr.z)),
                    rotation_xyzw=(float(rot.x), float(rot.y), float(rot.z), float(rot.w)),
                    target_frame=self.map_frame,
                    source_frame=raw_source_frame,
                    stamp_seconds=tf_stamp if tf_stamp > 0.0 else None,
                ),
                tf_age,
                None,
                used_fallback,
            )
        except Exception:
            return None, None, "missing_camera_transform", False

    def stop(self) -> None:
        for attr in ("_rgb_sub", "_depth_sub", "_info_sub"):
            sub = getattr(self, attr)
            setattr(self, attr, None)
            if sub is not None:
                sub.unregister()
