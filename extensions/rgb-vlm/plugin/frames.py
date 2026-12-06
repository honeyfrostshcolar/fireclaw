"""RGB-only ROS adapter. No cv_bridge, CameraInfo, depth or TF lookups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
import math
import threading
import time
from typing import Any, Callable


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
