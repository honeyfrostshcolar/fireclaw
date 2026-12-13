"""Deterministic unit tests for aligned-depth backprojection geometry (zero ROS/NumPy)."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import struct
import sys
from types import SimpleNamespace

import pytest


def _load_depth_module():
    path = Path(__file__).resolve().parents[1] / "extensions/rgb-vlm/plugin/depth_grounding.py"
    spec = importlib.util.spec_from_file_location("fireclaw_test_depth_grounding", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_decode_32fc1_16uc1_and_camera_info():
    dg = _load_depth_module()
    raw_32 = struct.pack("<ffff", 1.5, float("nan"), 0.0, 2.25)
    msg_32 = SimpleNamespace(
        encoding="32FC1",
        width=2,
        height=2,
        step=8,
        is_bigendian=0,
        data=raw_32,
        header=SimpleNamespace(
            frame_id="fireclaw_camera_optical_frame",
            stamp=SimpleNamespace(to_sec=lambda: 12.5),
        ),
    )
    frame_32 = dg.decode_depth_message(msg_32, received_at=100.0)
    assert frame_32.width == 2 and frame_32.height == 2
    assert frame_32.frame_id == "fireclaw_camera_optical_frame"
    assert frame_32.sensor_stamp == 12.5
    assert abs(frame_32.depths_m[0] - 1.5) < 1e-6
    assert math.isnan(frame_32.depths_m[1])
    assert abs(frame_32.depths_m[3] - 2.25) < 1e-6

    raw_16 = struct.pack(">HHHH", 0, 2000, 3500, 1250)
    msg_16 = SimpleNamespace(
        encoding="16UC1",
        width=2,
        height=2,
        step=4,
        is_bigendian=1,
        data=raw_16,
        header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: 5.0)),
    )
    frame_16 = dg.decode_depth_message(msg_16, received_at=50.0)
    assert math.isnan(frame_16.depths_m[0])
    assert abs(frame_16.depths_m[1] - 2.0) < 1e-6
    assert abs(frame_16.depths_m[2] - 3.5) < 1e-6
    assert abs(frame_16.depths_m[3] - 1.25) < 1e-6

    info_msg = SimpleNamespace(
        width=640,
        height=480,
        K=[500.0, 0.0, 320.0, 0.0, 500.0, 240.0, 0.0, 0.0, 1.0],
        header=SimpleNamespace(frame_id="fireclaw_camera_optical_frame"),
    )
    intrinsics = dg.parse_camera_info_message(info_msg)
    assert intrinsics.fx == 500.0 and intrinsics.fy == 500.0
    assert intrinsics.cx == 320.0 and intrinsics.cy == 240.0

    with pytest.raises(ValueError, match="unsupported_depth_encoding"):
        dg.decode_depth_message(
            SimpleNamespace(
                encoding="rgb8", width=2, height=1, step=6, is_bigendian=0,
                data=b"\x00" * 6, header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: 0.0)),
            ),
            received_at=1.0,
        )


def test_backproject_inner_roi_median_filters_background_and_transforms_to_map():
    dg = _load_depth_module()
    width, height = 20, 20
    # Target occupies center pixels [6..13, 6..13] at 2.0 m; outer border at 4.8 m.
    depths = [
        2.0 if (6 <= x < 14 and 6 <= y < 14) else 4.8
        for y in range(height)
        for x in range(width)
    ]
    msg = SimpleNamespace(
        encoding="32FC1",
        width=width,
        height=height,
        step=width * 4,
        is_bigendian=0,
        data=struct.pack("<" + "f" * len(depths), *depths),
        header=SimpleNamespace(frame_id="optical", stamp=SimpleNamespace(to_sec=lambda: 10.0)),
    )
    depth = dg.decode_depth_message(msg, received_at=10.0)
    intrinsics = dg.CameraIntrinsics(
        width=20, height=20, fx=20.0, fy=20.0, cx=9.5, cy=9.5, frame_id="optical"
    )
    # Standard ROS optical_frame -> map (+Z_opt -> +X_map, +X_opt -> -Y_map, +Y_opt -> -Z_map)
    # Quaternion: q = (-0.5, 0.5, -0.5, 0.5) maps (0,0,1)->(1,0,0), (1,0,0)->(0,-1,0), (0,1,0)->(0,0,-1).
    tf = dg.RigidTransform3D(
        translation=(1.0, -2.0, 0.25),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="optical",
        stamp_seconds=10.0,
    )
    result = dg.backproject_bbox_to_map(
        bbox=[0.2, 0.2, 0.8, 0.8],  # Pixel box [4..16, 4..16]; 20% inner margin trims [4..6] & [14..16]
        depth=depth,
        intrinsics=intrinsics,
        camera_to_map=tf,
        roi_inner_margin_ratio=0.2,
    )
    assert result.ok and result.pose is not None
    assert result.pose["frame_id"] == "map"
    # Center of optical ROI gives Z_med=2.0 along optical +Z -> +X_map = 1.0 + 2.0 = 3.0
    assert abs(result.pose["x"] - 3.0) < 0.15
    assert abs(result.pose["y"] - (-2.0)) < 0.15
    assert abs(result.pose["z"] - 0.25) < 0.15
    assert abs(result.median_depth_m - 2.0) < 1e-6
    assert result.pose["uncertainty_radius_m"] >= 0.15

    origin = dg.camera_origin_in_map(tf)
    assert origin == {
        "frame_id": "map",
        "x": 1.0,
        "y": -2.0,
        "z": 0.25,
        "uncertainty_radius_m": 0.05,
    }


def test_backprojection_degrades_gracefully_on_nan_out_of_range_or_mismatch():
    dg = _load_depth_module()
    intrinsics = dg.CameraIntrinsics(width=2, height=2, fx=10.0, fy=10.0, cx=1.0, cy=1.0, frame_id="cam")
    tf = dg.RigidTransform3D((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), "map", "cam")

    out_range_bytes = struct.pack("<ffff", float("nan"), float("inf"), 8.5, 0.05)
    depth = dg.decode_depth_message(
        SimpleNamespace(
            encoding="32FC1", width=2, height=2, step=8, is_bigendian=0, data=out_range_bytes,
            header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: 1.0)),
        ),
        received_at=1.0,
    )
    res_range = dg.backproject_bbox_to_map(
        bbox=[0.0, 0.0, 1.0, 1.0],
        depth=depth,
        intrinsics=intrinsics,
        camera_to_map=tf,
        min_range_m=0.15,
        max_range_m=5.0,
    )
    assert not res_range.ok and res_range.pose is None
    assert res_range.reason == "out_of_depth_range"

    nan_only = dg.decode_depth_message(
        SimpleNamespace(
            encoding="32FC1", width=2, height=2, step=8, is_bigendian=0,
            data=struct.pack("<ffff", float("nan"), float("nan"), float("nan"), float("nan")),
            header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: 1.0)),
        ),
        received_at=1.0,
    )
    res_nan = dg.backproject_bbox_to_map(bbox=[0.0, 0.0, 1.0, 1.0], depth=nan_only, intrinsics=intrinsics, camera_to_map=tf)
    assert not res_nan.ok and res_nan.reason == "no_valid_depth_in_roi"

    mismatch_intrinsics = dg.CameraIntrinsics(width=4, height=4, fx=10.0, fy=10.0, cx=2.0, cy=2.0, frame_id="cam")
    res_dim = dg.backproject_bbox_to_map(bbox=[0.0, 0.0, 1.0, 1.0], depth=nan_only, intrinsics=mismatch_intrinsics, camera_to_map=tf)
    assert not res_dim.ok and res_dim.reason == "depth_intrinsics_dimension_mismatch"

    bad_tf = dg.RigidTransform3D((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), "map", "other_cam")
    res_tf_frame = dg.backproject_bbox_to_map(bbox=[0.0, 0.0, 1.0, 1.0], depth=nan_only, intrinsics=intrinsics, camera_to_map=bad_tf)
    assert not res_tf_frame.ok and res_tf_frame.reason == "depth_transform_frame_mismatch"

    bimodal_bytes = struct.pack("<ffff", 0.6, 0.6, 4.2, 4.2)
    bimodal_depth = dg.decode_depth_message(
        SimpleNamespace(
            encoding="32FC1", width=2, height=2, step=8, is_bigendian=0, data=bimodal_bytes,
            header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: 1.0)),
        ),
        received_at=1.0,
    )
    res_bimodal_default = dg.backproject_bbox_to_map(
        bbox=[0.0, 0.0, 1.0, 1.0], depth=bimodal_depth, intrinsics=intrinsics, camera_to_map=tf,
    )
    assert res_bimodal_default.ok and res_bimodal_default.pose is not None
    res_bimodal_capped = dg.backproject_bbox_to_map(
        bbox=[0.0, 0.0, 1.0, 1.0], depth=bimodal_depth, intrinsics=intrinsics, camera_to_map=tf, max_iqr_m=0.35,
    )
    assert not res_bimodal_capped.ok and res_bimodal_capped.pose is None
    assert res_bimodal_capped.reason == "excessive_depth_iqr"

    rot_zero = dg.RigidTransform3D((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), "map", "cam")
    rot_90_yaw = dg.RigidTransform3D((0.0, 0.0, 0.0), (0.0, 0.0, math.sin(math.pi / 4.0), math.cos(math.pi / 4.0)), "map", "cam")
    assert dg.transform_angular_delta_rad(rot_zero, rot_zero) == pytest.approx(0.0)
    assert dg.transform_angular_delta_rad(rot_zero, rot_90_yaw) == pytest.approx(math.pi / 2.0, abs=1e-6)
