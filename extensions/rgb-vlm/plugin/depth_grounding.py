"""Deterministic aligned-depth backprojection for bounded visual grounding.

Pure Python geometry with zero ROS or NumPy dependencies so unit tests and
safety-gate validation stay deterministic offline.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import struct
from typing import Any, Sequence


@dataclass(frozen=True)
class CameraIntrinsics:
    width: int
    height: int
    fx: float
    fy: float
    cx: float
    cy: float
    frame_id: str

    def __post_init__(self) -> None:
        if isinstance(self.width, bool) or not isinstance(self.width, int) or not 1 <= self.width <= 4096:
            raise ValueError("invalid_camera_info_dimensions")
        if isinstance(self.height, bool) or not isinstance(self.height, int) or not 1 <= self.height <= 4096:
            raise ValueError("invalid_camera_info_dimensions")
        if not isinstance(self.frame_id, str) or not self.frame_id.strip():
            raise ValueError("invalid_camera_info_frame")
        for name, val in (("fx", self.fx), ("fy", self.fy), ("cx", self.cx), ("cy", self.cy)):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"invalid_camera_info_{name}")
        if float(self.fx) <= 0.0 or float(self.fy) <= 0.0:
            raise ValueError("invalid_camera_info_focal_length")


@dataclass(frozen=True)
class DepthFrame:
    width: int
    height: int
    depths_m: array | tuple[float, ...]
    observed_at: str
    received_at: float
    frame_id: str
    sensor_stamp: float

    def at(self, u: int, v: int) -> float:
        return float(self.depths_m[v * self.width + u])


@dataclass(frozen=True)
class RigidTransform3D:
    translation: tuple[float, float, float]
    rotation_xyzw: tuple[float, float, float, float]
    target_frame: str
    source_frame: str
    stamp_seconds: float | None = None

    def normalized_rotation(self) -> tuple[float, float, float, float]:
        if len(self.translation) != 3 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
            for v in self.translation
        ):
            raise ValueError("invalid_camera_transform")
        if len(self.rotation_xyzw) != 4 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
            for v in self.rotation_xyzw
        ):
            raise ValueError("invalid_camera_transform")
        qx, qy, qz, qw = (float(v) for v in self.rotation_xyzw)
        norm = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
        if not math.isfinite(norm) or norm <= 1e-9:
            raise ValueError("invalid_camera_transform")
        return (qx / norm, qy / norm, qz / norm, qw / norm)

    def transform_point(self, point_xyz: tuple[float, float, float]) -> tuple[float, float, float]:
        qx, qy, qz, qw = self.normalized_rotation()
        vx, vy, vz = (float(v) for v in point_xyz)
        # Rotate vector by normalized quaternion q: v' = v + 2 * q_xyz x (q_xyz x v + qw * v).
        cx1 = qy * vz - qz * vy + qw * vx
        cy1 = qz * vx - qx * vz + qw * vy
        cz1 = qx * vy - qy * vx + qw * vz
        cx2 = qy * cz1 - qz * cy1
        cy2 = qz * cx1 - qx * cz1
        cz2 = qx * cy1 - qy * cx1
        tx, ty, tz = (float(v) for v in self.translation)
        return (vx + 2.0 * cx2 + tx, vy + 2.0 * cy2 + ty, vz + 2.0 * cz2 + tz)


def transform_angular_delta_rad(
    transform_a: RigidTransform3D,
    transform_b: RigidTransform3D,
) -> float:
    """Return geodesic rotation angle in radians between two RigidTransform3D poses."""
    ax, ay, az, aw = transform_a.normalized_rotation()
    bx, by, bz, bw = transform_b.normalized_rotation()
    dot = abs(ax * bx + ay * by + az * bz + aw * bw)
    return 2.0 * math.acos(min(1.0, max(0.0, dot)))


@dataclass(frozen=True)
class GroundedPoseResult:
    ok: bool
    pose: dict[str, Any] | None
    reason: str | None = None
    median_depth_m: float | None = None
    depth_iqr_m: float | None = None
    valid_pixel_ratio: float | None = None
    valid_pixel_count: int = 0


def decode_depth_message(message: Any, *, received_at: float) -> DepthFrame:
    encodings = {"32FC1": ("f", 4), "16UC1": ("H", 2)}
    encoding = getattr(message, "encoding", None)
    if encoding not in encodings:
        raise ValueError("unsupported_depth_encoding")
    fmt_char, bytes_per_pixel = encodings[encoding]
    width = int(message.width)
    height = int(message.height)
    step = int(message.step)
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError("invalid_depth_dimensions")
    if step < width * bytes_per_pixel or step > 4096 * 4:
        raise ValueError("invalid_depth_stride")
    raw = bytes(message.data)
    if len(raw) != step * height or len(raw) > 32 * 1024 * 1024:
        raise ValueError("invalid_depth_buffer")

    endian = ">" if getattr(message, "is_bigendian", 0) else "<"
    row_fmt = f"{endian}{width}{fmt_char}"
    row_bytes = width * bytes_per_pixel
    depths = array("f")
    if encoding == "32FC1":
        if step == row_bytes:
            depths.extend(struct.unpack(f"{endian}{width * height}f", raw))
        else:
            for row in range(height):
                depths.extend(struct.unpack_from(row_fmt, raw, row * step))
    else:
        nan_value = float("nan")
        if step == row_bytes:
            values = struct.unpack(f"{endian}{width * height}H", raw)
            depths.extend(nan_value if val == 0 else val * 0.001 for val in values)
        else:
            for row in range(height):
                values = struct.unpack_from(row_fmt, raw, row * step)
                depths.extend(nan_value if val == 0 else val * 0.001 for val in values)

    stamp = float(message.header.stamp.to_sec())
    if not math.isfinite(stamp) or stamp < 0.0:
        raise ValueError("invalid_depth_timestamp")
    return DepthFrame(
        width=width,
        height=height,
        depths_m=depths,
        observed_at=datetime.now(timezone.utc).isoformat(),
        received_at=float(received_at),
        frame_id=str(message.header.frame_id)[:128],
        sensor_stamp=stamp,
    )


def parse_camera_info_message(message: Any) -> CameraIntrinsics:
    width = int(message.width)
    height = int(message.height)
    k_matrix = list(message.K)
    if len(k_matrix) != 9:
        raise ValueError("invalid_camera_info_matrix")
    frame_id = str(getattr(getattr(message, "header", None), "frame_id", "") or "").strip()
    return CameraIntrinsics(
        width=width,
        height=height,
        fx=float(k_matrix[0]),
        fy=float(k_matrix[4]),
        cx=float(k_matrix[2]),
        cy=float(k_matrix[5]),
        frame_id=frame_id[:128],
    )


def camera_origin_in_map(
    transform: RigidTransform3D,
    *,
    uncertainty_radius_m: float = 0.05,
) -> dict[str, Any]:
    if not isinstance(transform.target_frame, str) or not transform.target_frame.strip():
        raise ValueError("invalid_camera_transform")
    tx, ty, tz = transform.transform_point((0.0, 0.0, 0.0))
    radius = max(0.0, float(uncertainty_radius_m))
    return {
        "frame_id": transform.target_frame.strip(),
        "x": float(tx),
        "y": float(ty),
        "z": float(tz),
        "uncertainty_radius_m": radius,
    }


def backproject_bbox_to_map(
    *,
    bbox: Sequence[float] | None,
    depth: DepthFrame | None,
    intrinsics: CameraIntrinsics | None,
    camera_to_map: RigidTransform3D | None,
    min_range_m: float = 0.15,
    max_range_m: float = 5.0,
    min_valid_ratio: float = 0.2,
    roi_inner_margin_ratio: float = 0.2,
    max_iqr_m: float | None = None,
    sync_delta_seconds: float = 0.0,
    tf_age_seconds: float = 0.0,
) -> GroundedPoseResult:
    if bbox is None:
        return GroundedPoseResult(ok=False, pose=None, reason="missing_bbox")
    if len(bbox) != 4 or any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
        for v in bbox
    ):
        return GroundedPoseResult(ok=False, pose=None, reason="invalid_bbox")
    x1, y1, x2, y2 = (float(v) for v in bbox)
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        return GroundedPoseResult(ok=False, pose=None, reason="invalid_bbox")
    if depth is None:
        return GroundedPoseResult(ok=False, pose=None, reason="missing_depth_frame")
    if intrinsics is None:
        return GroundedPoseResult(ok=False, pose=None, reason="missing_camera_info")
    if camera_to_map is None or not isinstance(camera_to_map.target_frame, str) or not camera_to_map.target_frame.strip():
        return GroundedPoseResult(ok=False, pose=None, reason="missing_camera_transform")
    if depth.width != intrinsics.width or depth.height != intrinsics.height:
        return GroundedPoseResult(ok=False, pose=None, reason="depth_intrinsics_dimension_mismatch")
    depth_frame_norm = depth.frame_id.strip().lstrip("/")
    source_frame_norm = camera_to_map.source_frame.strip().lstrip("/")
    info_frame_norm = intrinsics.frame_id.strip().lstrip("/")
    if depth_frame_norm and source_frame_norm and depth_frame_norm != source_frame_norm:
        return GroundedPoseResult(ok=False, pose=None, reason="depth_transform_frame_mismatch")
    if depth_frame_norm and info_frame_norm and depth_frame_norm != info_frame_norm:
        return GroundedPoseResult(ok=False, pose=None, reason="depth_intrinsics_frame_mismatch")

    px1 = max(0, min(depth.width - 1, int(math.floor(x1 * depth.width))))
    py1 = max(0, min(depth.height - 1, int(math.floor(y1 * depth.height))))
    px2 = max(px1 + 1, min(depth.width, int(math.ceil(x2 * depth.width))))
    py2 = max(py1 + 1, min(depth.height, int(math.ceil(y2 * depth.height))))

    ix1, ix2 = _inner_bounds(px1, px2, roi_inner_margin_ratio)
    iy1, iy2 = _inner_bounds(py1, py2, roi_inner_margin_ratio)
    roi_count = (ix2 - ix1) * (iy2 - iy1)

    finite_positive = 0
    in_range: list[tuple[int, int, float]] = []
    for v in range(iy1, iy2):
        row_offset = v * depth.width
        for u in range(ix1, ix2):
            val = float(depth.depths_m[row_offset + u])
            if not math.isfinite(val) or val <= 0.0:
                continue
            finite_positive += 1
            if min_range_m <= val <= max_range_m:
                in_range.append((u, v, val))

    if finite_positive == 0:
        return GroundedPoseResult(ok=False, pose=None, reason="no_valid_depth_in_roi")
    if not in_range:
        return GroundedPoseResult(ok=False, pose=None, reason="out_of_depth_range")

    valid_ratio = len(in_range) / float(roi_count)
    if valid_ratio < min_valid_ratio:
        return GroundedPoseResult(
            ok=False,
            pose=None,
            reason="insufficient_valid_depth",
            valid_pixel_ratio=valid_ratio,
            valid_pixel_count=len(in_range),
        )

    sorted_z = sorted(item[2] for item in in_range)
    z_med = _quantile(sorted_z, 0.5)
    q25 = _quantile(sorted_z, 0.25)
    q75 = _quantile(sorted_z, 0.75)
    iqr_m = max(0.0, q75 - q25)
    if max_iqr_m is not None and iqr_m > float(max_iqr_m):
        return GroundedPoseResult(
            ok=False,
            pose=None,
            reason="excessive_depth_iqr",
            median_depth_m=float(z_med),
            depth_iqr_m=float(iqr_m),
            valid_pixel_ratio=float(valid_ratio),
            valid_pixel_count=len(in_range),
        )

    u_rep = _quantile(sorted(float(item[0]) for item in in_range), 0.5)
    v_rep = _quantile(sorted(float(item[1]) for item in in_range), 0.5)

    x_cam = (u_rep - intrinsics.cx) * z_med / intrinsics.fx
    y_cam = (v_rep - intrinsics.cy) * z_med / intrinsics.fy
    try:
        x_map, y_map, z_map = camera_to_map.transform_point((x_cam, y_cam, z_med))
    except ValueError:
        return GroundedPoseResult(ok=False, pose=None, reason="invalid_camera_transform")
    if not (math.isfinite(x_map) and math.isfinite(y_map) and math.isfinite(z_map)):
        return GroundedPoseResult(ok=False, pose=None, reason="invalid_camera_transform")

    lateral_span = max(
        (px2 - px1) * z_med / intrinsics.fx,
        (py2 - py1) * z_med / intrinsics.fy,
    )
    temporal_delta = max(0.0, float(sync_delta_seconds), float(tf_age_seconds))
    uncertainty_radius_m = max(
        0.15,
        0.5 * iqr_m + 0.03 * z_med + 0.10 * temporal_delta + 0.25 * lateral_span,
    )
    return GroundedPoseResult(
        ok=True,
        pose={
            "frame_id": camera_to_map.target_frame.strip(),
            "x": float(x_map),
            "y": float(y_map),
            "z": float(z_map),
            "uncertainty_radius_m": float(uncertainty_radius_m),
        },
        reason=None,
        median_depth_m=float(z_med),
        depth_iqr_m=float(iqr_m),
        valid_pixel_ratio=float(valid_ratio),
        valid_pixel_count=len(in_range),
    )


def _inner_bounds(start: int, stop: int, margin_ratio: float) -> tuple[int, int]:
    span = stop - start
    if span <= 2 or margin_ratio <= 0.0:
        return start, stop
    trim = int(math.floor(span * margin_ratio))
    if start + trim < stop - trim:
        return start + trim, stop - trim
    center = (start + stop) // 2
    return center, center + 1


def _quantile(sorted_values: Sequence[float], fraction: float) -> float:
    count = len(sorted_values)
    if count == 0:
        raise ValueError("empty_sequence")
    if count == 1:
        return float(sorted_values[0])
    pos = max(0.0, min(1.0, fraction)) * (count - 1)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return float(sorted_values[low])
    weight = pos - low
    return float(sorted_values[low]) * (1.0 - weight) + float(sorted_values[high]) * weight
