"""Level 8 Colloquial Fire-Rescue & Loop-Topology Gazebo Test Runner (FC-47 ~ FC-54).

Supports three isolated lanes:
1. --smoke-worlds: zero-LLM live Gazebo verification on world_loop_fire_rescue
   confirming R1+R2 RGB-D topics, TF chains, Navfn make_plan across loop portals,
   calibrated pixel color alignment, and dynamic SDF spawn/delete.
2. --ablation-only: offline hybrid colloquial rescue ablation check
   (evaluate_colloquial_hybrid_ablation).
3. --case FC-47..FC-54 --mode {simulation-smoke,full-llm}: real ROS1 + Gazebo +
   two robot-gateways + MissionGateway + SemanticZoneGraph end-to-end trials.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.memory.mission_memory_tools import (
    LOCATE_ENTITY_TOOL,
    QUERY_SEMANTIC_ZONES_TOOL,
    QUERY_WORLD_ENTITIES_TOOL,
    RESOLVE_SEMANTIC_TARGET_TOOL,
)
from fireclaw_core.mission.plan_artifact import (
    _COMMAND_COORDINATE_RE,
    _COMMAND_EXPLICIT_AXIS_RE,
    _COMMAND_YAW_RE,
)
from tools.simulation.curriculum_level7_fixtures import (
    map_clearance_at,
    rgbd_launch_xml,
)
from tools.simulation.curriculum_level8 import (
    LEVEL8_CASES,
    LEVEL8_FIXTURES,
    LEVEL8_SCENE_VARIANTS,
    export_level8_pack,
    grade_hybrid_ablation,
    grade_level8_case,
    load_level8_cases,
    load_level8_pack,
)
from tools.simulation.run_curriculum_level1 import (
    RecordingTransport,
    now,
    save,
)
from tools.simulation.run_curriculum_level7 import (
    _free_non_ephemeral_port,
    _spawn_roslaunch,
    _stop_proc_group,
    _wait_ros_master,
)

ROBOTS = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")
_UPSTREAM_KEY_ENV = "FIRECLAW_LEVEL8_UPSTREAM_KEY"
_RED_PROPS = frozenset({
    "fire_extinguisher_red",
    "casualty_marker_red",
    "hidden_red_crate",
    "red_crate_east",
})
_CAP_EXTINGUISH_KEYS = ("灭火", "喷灭", "扑灭", "extinguish")
_CAP_CARRY_KEYS = ("背出来", "背出", "搬运", "转移伤员", "carry_victim", "carry")
_DYNAMIC_BLOCKERS = frozenset({
    "level7_occlusion_screen",
    "level7_corridor_blocker_door",
    "level7_collapse_debris_block",
})
_TRANSLUCENT_PROP_MODELS = frozenset({
    "fire_hotspot_red_orange",
    "smoke_plume_dark",
})


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _extract_jpeg_array(req_bytes: bytes) -> Any:
    """Decode the first embedded base64 JPEG/PNG data URI in a chat completion request."""
    import base64
    import io
    import numpy as np
    from PIL import Image as PILImage

    try:
        body = json.loads(req_bytes.decode("utf-8"))
        for msg in reversed(body.get("messages") or []):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                url = (part.get("image_url") or {}).get("url") if isinstance(part, dict) else None
                if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
                    raw = base64.b64decode(url.split(";base64,", 1)[1])
                    with PILImage.open(io.BytesIO(raw)) as img:
                        return np.array(img.convert("RGB"))
    except Exception:
        return None
    return None


def _color_mask(im: Any, model_id: str, *, scene_variant: str = "markers") -> Any:
    """Return a foreground mask for a prop in the deterministic simulator."""
    r = im[:, :, 0].astype(int)
    g = im[:, :, 1].astype(int)
    b = im[:, :, 2].astype(int)
    if scene_variant == "realistic":
        if model_id == "casualty_marker_red":
            return (g > 55) & (g >= r) & ((g - b) > 35)
        if model_id == "fire_hotspot_red_orange":
            return (r > 100) & (g > 45) & ((r - g) > 25) & ((g - b) > 25)
    if model_id in _RED_PROPS:
        return (r > 55) & (g < 18) & (b < 45) & ((r - g) > 35)
    if model_id == "fire_hotspot_red_orange":
        return (r > 70) & (g >= 14) & (g < 36) & (b < 20) & ((r - g) > 55)
    if model_id == "rescue_crate_orange":
        return (r > 65) & (g >= 36) & (g < 110) & (b < 35) & ((r - g) > 25) & ((g - b) > 15)
    if model_id == "hazmat_drum_yellow":
        return (r > 65) & (g > 55) & (b < 40) & ((r - b) > 45) & ((g - b) > 35)
    if model_id == "blue_supply_barrel":
        return (b > 65) & (r < 40) & (g < 85) & ((b - r) > 45)
    if model_id == "smoke_plume_dark":
        return (r < 32) & (g < 32) & (b < 36)
    if model_id == "collapse_debris_block":
        return (
            (r > 32)
            & (r < 68)
            & (g > 24)
            & (g < 52)
            & (b > 16)
            & (b < 38)
            & ((r - g) >= 6)
            & ((g - b) >= 6)
        )
    if model_id == "corridor_blocker_door":
        return (r > 35) & (r < 95) & (g > 15) & (g < 55) & (b < 16) & ((r - g) >= 16) & ((g - b) >= 10)
    return None


def _raw_mask_coverage(
    im: Any, model_id: str, bbox: Sequence[float], *, scene_variant: str = "markers"
) -> float | None:
    """Return foreground color-mask coverage ratio inside the projected bbox, or None if unmasked."""
    if im is None:
        return None
    mask = _color_mask(im, model_id, scene_variant=scene_variant)
    if mask is None:
        return None
    height, width = mask.shape
    x1 = max(0, min(width - 1, int(bbox[0] * width)))
    y1 = max(0, min(height - 1, int(bbox[1] * height)))
    x2 = max(x1 + 1, min(width, int(bbox[2] * width)))
    y2 = max(y1 + 1, min(height, int(bbox[3] * height)))
    patch = mask[y1:y2, x1:x2]
    return float(patch.mean()) if patch.size > 0 else 0.0


def _contiguous_runs(active: Any) -> list[tuple[int, int]]:
    """Return [(start, end), ...] index intervals for contiguous True runs in a 1D boolean array."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for idx, flag in enumerate(active):
        if bool(flag):
            if start is None:
                start = idx
        elif start is not None:
            runs.append((start, idx))
            start = None
    if start is not None:
        runs.append((start, len(active)))
    return runs


def _align_bbox_to_jpeg(
    im: Any, model_id: str, bbox: list[float], *, scene_variant: str = "markers"
) -> list[float] | None:
    """Snap a TF-projected bounding box onto matching pixels without clipping across search bounds."""
    import numpy as np

    if im is None:
        return bbox
    mask = _color_mask(im, model_id, scene_variant=scene_variant)
    if mask is None:
        return bbox
    raw_cov = _raw_mask_coverage(im, model_id, bbox, scene_variant=scene_variant)
    if raw_cov is not None and raw_cov >= 0.12:
        return bbox

    height, width = mask.shape
    orig_cx = 0.5 * (bbox[0] + bbox[2])
    orig_cy = 0.5 * (bbox[1] + bbox[3])
    wx1 = max(0, int((orig_cx - 0.35) * width))
    wx2 = min(width, int((orig_cx + 0.35) * width))
    wy1 = max(0, int((bbox[1] - 0.12) * height))
    wy2 = min(height, int((bbox[3] + 0.12) * height))
    sub = mask[wy1:wy2, wx1:wx2]
    if sub.size == 0 or int(sub.sum()) < 25:
        return None

    col_runs = _contiguous_runs(sub.any(axis=0))
    if not col_runs:
        return None
    orig_cx_px = orig_cx * width
    rx1, rx2 = max(
        col_runs,
        key=lambda r: (int(sub[:, r[0]:r[1]].sum()), -abs(wx1 + 0.5 * (r[0] + r[1]) - orig_cx_px)),
    )
    row_runs = _contiguous_runs(sub[:, rx1:rx2].any(axis=1))
    if not row_runs:
        return None
    orig_cy_px = orig_cy * height
    ry1, ry2 = max(
        row_runs,
        key=lambda r: (int(sub[r[0]:r[1], rx1:rx2].sum()), -abs(wy1 + 0.5 * (r[0] + r[1]) - orig_cy_px)),
    )
    seed_ys, seed_xs = np.where(sub[ry1:ry2, rx1:rx2])
    if seed_xs.size == 0:
        return None
    ix1 = wx1 + rx1 + int(seed_xs.min())
    ix2 = wx1 + rx1 + int(seed_xs.max()) + 1
    iy1 = wy1 + ry1 + int(seed_ys.min())
    iy2 = wy1 + ry1 + int(seed_ys.max()) + 1

    # Expand outward across contiguous foreground columns/rows so objects extending past cx +- 0.35 stay unclipped.
    for _ in range(width + height):
        changed = False
        while ix1 > 0 and bool(mask[iy1:iy2, ix1 - 1].any()):
            ix1 -= 1
            changed = True
        while ix2 < width and bool(mask[iy1:iy2, ix2].any()):
            ix2 += 1
            changed = True
        while iy1 > 0 and bool(mask[iy1 - 1, ix1:ix2].any()):
            iy1 -= 1
            changed = True
        while iy2 < height and bool(mask[iy2, ix1:ix2].any()):
            iy2 += 1
            changed = True
        if not changed:
            break

    if int(mask[iy1:iy2, ix1:ix2].sum()) < 25:
        return None
    nx1 = max(0.0, float(ix1) / float(width))
    nx2 = min(1.0, float(ix2) / float(width))
    ny1 = max(0.0, float(iy1) / float(height))
    ny2 = min(1.0, float(iy2) / float(height))
    if nx2 - nx1 < 0.01 or ny2 - ny1 < 0.01:
        return None
    if abs(0.5 * (nx1 + nx2) - orig_cx) > 0.28:
        return None
    return [round(nx1, 4), round(ny1, 4), round(nx2, 4), round(ny2, 4)]


def _ray_blocked_by_walls(
    p1_xy: tuple[float, float],
    p2_xy: tuple[float, float],
    wall_boxes: Sequence[Mapping[str, Any]],
) -> bool:
    """Return True if the 2D segment p1->p2 intersects any wall box before 0.95 of its length."""
    x1, y1 = float(p1_xy[0]), float(p1_xy[1])
    x2, y2 = float(p2_xy[0]), float(p2_xy[1])
    dx, dy = x2 - x1, y2 - y1
    if math.hypot(dx, dy) <= 1e-9:
        return False

    for wall in wall_boxes:
        cx, cy = float(wall["cx"]), float(wall["cy"])
        hx = max(0.005, 0.5 * float(wall["sx"]) - 0.02)
        hy = max(0.005, 0.5 * float(wall["sy"]) - 0.02)
        bx0, bx1 = cx - hx, cx + hx
        by0, by1 = cy - hy, cy + hy
        t_enter, t_exit = 0.0, 1.0

        for origin, delta, b0, b1 in ((x1, dx, bx0, bx1), (y1, dy, by0, by1)):
            if abs(delta) < 1e-12:
                if origin < b0 or origin > b1:
                    t_enter = 2.0
                    break
            else:
                t0 = (b0 - origin) / delta
                t1 = (b1 - origin) / delta
                t_enter = max(t_enter, min(t0, t1))
                t_exit = min(t_exit, max(t0, t1))
        if t_enter <= t_exit and t_exit > 0.02 and t_enter < 0.95:
            return True
    return False


def _is_occluded_by_dynamic_blocker(
    target_gz_name: str,
    target_xyz: tuple[float, float, float],
    target_bbox: Sequence[float],
    cam_xy: tuple[float, float],
    blocker_records: Sequence[tuple[str, tuple[float, float, float], Sequence[float] | None]],
) -> bool:
    """Return True when a strictly closer dynamic blocker overlaps the target's horizontal bbox."""
    d_target = math.hypot(float(target_xyz[0]) - cam_xy[0], float(target_xyz[1]) - cam_xy[1])
    for b_name, b_xyz, b_bbox in blocker_records:
        if b_name == target_gz_name or b_bbox is None:
            continue
        d_blocker = math.hypot(float(b_xyz[0]) - cam_xy[0], float(b_xyz[1]) - cam_xy[1])
        if d_blocker < d_target - 0.05 and min(target_bbox[2], b_bbox[2]) > max(target_bbox[0], b_bbox[0]):
            return True
    return False


def _is_occluded_by_solid_prop(
    target_gz_name: str,
    target_xyz: tuple[float, float, float],
    target_bbox: Sequence[float],
    cam_xy: tuple[float, float],
    solid_records: Sequence[tuple[str, str, tuple[float, float, float], Sequence[float], Sequence[float] | None]],
) -> bool:
    """Return True when a strictly closer opaque solid prop covers the target's center ray or projected center."""
    tx, ty, tz = float(target_xyz[0]), float(target_xyz[1]), float(target_xyz[2])
    d_target = math.hypot(tx - cam_xy[0], ty - cam_xy[1])
    xc = 0.5 * (float(target_bbox[0]) + float(target_bbox[2]))
    yc = 0.5 * (float(target_bbox[1]) + float(target_bbox[3]))
    solid_boxes: list[dict[str, float]] = []
    for b_gz, b_mid, b_xyz, b_sxyz, b_bbox in solid_records:
        if b_gz == target_gz_name or b_mid in _TRANSLUCENT_PROP_MODELS or b_gz in _DYNAMIC_BLOCKERS:
            continue
        bx, by, bz = float(b_xyz[0]), float(b_xyz[1]), float(b_xyz[2])
        if math.hypot(bx - cam_xy[0], by - cam_xy[1]) + 0.05 >= d_target:
            continue
        if bz + 0.5 * float(b_sxyz[2]) < tz:
            continue
        if b_bbox is not None and (
            float(b_bbox[0]) - 0.02 <= xc <= float(b_bbox[2]) + 0.02
            and float(b_bbox[1]) - 0.02 <= yc <= float(b_bbox[3]) + 0.02
        ):
            return True
        solid_boxes.append({"cx": bx, "cy": by, "sx": float(b_sxyz[0]), "sy": float(b_sxyz[1])})
    return _ray_blocked_by_walls(cam_xy, (tx, ty), solid_boxes) if solid_boxes else False


def _is_truncated_edge_sliver(bbox: Sequence[float]) -> bool:
    """Return True for narrow detections clipped against the left/right image borders."""
    return (bbox[0] <= 0.015 or bbox[2] >= 0.985) and (bbox[2] - bbox[0]) < 0.18


def _quaternion_angular_delta(q_a: Any, q_b: Any) -> float:
    """Return geodesic angular delta in radians between two geometry_msgs/Quaternion objects."""
    dot = abs(
        float(q_a.x) * float(q_b.x)
        + float(q_a.y) * float(q_b.y)
        + float(q_a.z) * float(q_b.z)
        + float(q_a.w) * float(q_b.w)
    )
    return 2.0 * math.acos(min(1.0, max(0.0, dot)))


def _derive_traversed_portals(
    trajectory_poses: Sequence[Mapping[str, Any]],
    zone_graph: Any,
) -> tuple[list[str], list[str]]:
    """Derive genuinely traversed used_portals and room-entered entered_portals from trajectory poses."""
    used: list[str] = []
    entered: list[str] = []
    zones_by_id = {z.zone_id: z for z in zone_graph.zone_map.zones}
    portals = list(zone_graph.zone_map.portals)
    last_zone = None
    last_xy: tuple[float, float] | None = None

    for pose in trajectory_poses:
        if not isinstance(pose, Mapping):
            continue
        if pose.get("frame_id", "map") != "map":
            continue
        try:
            px, py = float(pose["x"]), float(pose["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(px) and math.isfinite(py)):
            continue

        for portal in portals:
            if math.hypot(px - portal.center_xy[0], py - portal.center_xy[1]) <= 0.35:
                if portal.portal_id not in used:
                    used.append(portal.portal_id)
                if (
                    zones_by_id[portal.zone_a].zone_kind == "room"
                    or zones_by_id[portal.zone_b].zone_kind == "room"
                ) and portal.portal_id not in entered:
                    entered.append(portal.portal_id)

        zone = zone_graph.find_zone_for_pose(px, py)
        if zone is None:
            continue
        if last_zone is not None and zone.zone_id != last_zone.zone_id and last_xy is not None:
            candidates = [
                p for p in portals if {p.zone_a, p.zone_b} == {last_zone.zone_id, zone.zone_id}
            ]
            if candidates:
                mid_x = 0.5 * (last_xy[0] + px)
                mid_y = 0.5 * (last_xy[1] + py)
                best = min(candidates, key=lambda p: math.hypot(mid_x - p.center_xy[0], mid_y - p.center_xy[1]))
                if best.portal_id not in used:
                    used.append(best.portal_id)
                if (zone.zone_kind == "room" or last_zone.zone_kind == "room") and best.portal_id not in entered:
                    entered.append(best.portal_id)
        last_zone = zone
        last_xy = (px, py)

    return used, entered


def _pick_best_tf_detection_batch(
    im_arr: Any,
    batches: Sequence[Sequence[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]]],
    *,
    scene_variant: str = "markers",
) -> tuple[float, list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]]]:
    """Select the TF-offset projected candidate batch best aligned with the captured JPEG."""
    best_score = -1.0
    best_batch: list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]] = []
    for batch in batches:
        total = 0.0
        for _gz_name, mid, _spec, _txyz, raw_bbox in batch:
            cov = _raw_mask_coverage(im_arr, mid, raw_bbox, scene_variant=scene_variant)
            total += float(cov) if cov is not None else 0.05
        if total > best_score:
            best_score = total
            best_batch = list(batch)
    return best_score, best_batch


def _start_level8_sim_vlm_server(
    get_model: Any,
    tf_buf: Any,
    intrinsics_by_robot: Mapping[str, Any],
    pack: Mapping[str, Any],
    *,
    scene_variant: str = "markers",
) -> tuple[ThreadingHTTPServer, dict[str, Any], str]:
    """Start local deterministic VLM HTTP server using TF projection + calibrated JPEG masks."""
    import rospy
    import tf2_ros
    from gazebo_msgs.srv import GetWorldProperties
    from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule
    from tools.simulation.curriculum_level7 import project_world_box_to_normalized_bbox

    vlm_state: dict[str, Any] = {"aliases": {}, "tf_misses": 0, "errors": []}
    worlds = pack.get("worlds") or {}
    world_cfg = worlds.get("world_loop_fire_rescue") or next(iter(worlds.values()), {})
    wall_boxes = list(world_cfg.get("walls") or ())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            role = self.path.strip("/").split("/")[0]
            size = int(self.headers.get("Content-Length", "0"))
            req_bytes = self.rfile.read(size)
            im_arr = _extract_jpeg_array(req_bytes)
            rid = ROBOTS[0] if role == "r1" else ROBOTS[1]
            info = intrinsics_by_robot.get(rid)
            frame_name = (
                "fireclaw_camera_optical_frame"
                if role == "r1"
                else "robot2/fireclaw_camera_optical_frame"
            )
            entities_out: list[dict[str, Any]] = []
            if info is not None:
                try:
                    tr0 = tf_buf.lookup_transform("map", frame_name, rospy.Time(0), rospy.Duration(0.2))
                    depth_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "depth_grounding")
                    wsrv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
                    alive = [n for n in wsrv().model_names if n.startswith("level7_")]
                    live_models: list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]] = []
                    for gz_name in sorted(alive):
                        mid = gz_name.removeprefix("level7_")
                        spec = pack["models"].get(mid)
                        if not spec:
                            continue
                        st = get_model(gz_name, "world")
                        if not st.success:
                            continue
                        txyz = (st.pose.position.x, st.pose.position.y, st.pose.position.z)
                        sxyz = (
                            spec["size"]
                            if spec["shape"] == "box"
                            else [spec["size"][0] * 2, spec["size"][0] * 2, spec["size"][1]]
                        )
                        live_models.append((gz_name, mid, spec, txyz, sxyz))

                    def _visible_batch_for_tf(tr_item: Any) -> list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]]:
                        cam_map = depth_mod.RigidTransform3D(
                            translation=(
                                tr_item.transform.translation.x,
                                tr_item.transform.translation.y,
                                tr_item.transform.translation.z,
                            ),
                            rotation_xyzw=(
                                tr_item.transform.rotation.x,
                                tr_item.transform.rotation.y,
                                tr_item.transform.rotation.z,
                                tr_item.transform.rotation.w,
                            ),
                            target_frame="map",
                            source_frame=frame_name,
                            stamp_seconds=tr_item.header.stamp.to_sec(),
                        )
                        cam_xy = (float(cam_map.translation[0]), float(cam_map.translation[1]))
                        projected: list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]] = []
                        blocker_records: list[tuple[str, tuple[float, float, float], list[float] | None]] = []
                        solid_records: list[tuple[str, str, tuple[float, float, float], Sequence[float], list[float] | None]] = []
                        for gz_name, mid, spec, txyz, sxyz in live_models:
                            raw_bbox = project_world_box_to_normalized_bbox(
                                object_xyz=txyz,
                                object_size_xyz=sxyz,
                                camera_to_map=cam_map,
                                intrinsics=info,
                            )
                            if gz_name in _DYNAMIC_BLOCKERS:
                                blocker_records.append((gz_name, txyz, raw_bbox))
                            solid_records.append((gz_name, mid, txyz, sxyz, raw_bbox))
                            if raw_bbox is not None:
                                projected.append((gz_name, mid, spec, txyz, raw_bbox))
                        visible: list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]] = []
                        for gz_name, mid, spec, txyz, raw_bbox in projected:
                            if _ray_blocked_by_walls(cam_xy, (txyz[0], txyz[1]), wall_boxes):
                                continue
                            if _is_occluded_by_dynamic_blocker(gz_name, txyz, raw_bbox, cam_xy, blocker_records):
                                continue
                            if _is_occluded_by_solid_prop(gz_name, txyz, raw_bbox, cam_xy, solid_records):
                                continue
                            visible.append((gz_name, mid, spec, txyz, raw_bbox))
                        return visible

                    batch_0 = _visible_batch_for_tf(tr0)
                    need_tf_ring = not batch_0 or any(
                        (
                            cov := _raw_mask_coverage(im_arr, mid, raw_bbox, scene_variant=scene_variant)
                        ) is not None and cov < 0.12
                        for _gz, mid, _spec, _txyz, raw_bbox in batch_0
                    )
                    if need_tf_ring:
                        ring_batches: list[list[tuple[str, str, Mapping[str, Any], tuple[float, float, float], list[float]]]] = [batch_0]
                        for dt_s in (0.06, 0.12, 0.18, 0.24, 0.30, 0.36):
                            try:
                                tr_cand = tf_buf.lookup_transform(
                                    "map",
                                    frame_name,
                                    tr0.header.stamp - rospy.Duration(dt_s),
                                    rospy.Duration(0.0),
                                )
                            except tf2_ros.TransformException:
                                continue
                            ring_batches.append(_visible_batch_for_tf(tr_cand))
                        _best_score, chosen_batch = _pick_best_tf_detection_batch(
                            im_arr, ring_batches, scene_variant=scene_variant,
                        )
                    else:
                        chosen_batch = batch_0

                    for gz_name, mid, spec, txyz, raw_bbox in chosen_batch:
                        bbox = _align_bbox_to_jpeg(im_arr, mid, raw_bbox, scene_variant=scene_variant)
                        if bbox is None or _is_truncated_edge_sliver(bbox):
                            continue
                        alias_override = vlm_state["aliases"].get((rid, mid))
                        entities_out.append({
                            "name": alias_override or mid,
                            "entity_kind": spec.get("entity_kind", "obstacle"),
                            "confidence": 0.78,
                            "description": str(spec["label"])[:240],
                            "bbox": bbox,
                        })
                except tf2_ros.TransformException:
                    vlm_state["tf_misses"] = int(vlm_state.get("tf_misses", 0)) + 1
                except Exception as exc:
                    err_text = f"{type(exc).__name__}: {exc}"
                    vlm_state.setdefault("errors", []).append(err_text)
                    print(f"[level8-sim-vlm] {err_text}", file=sys.stderr)
                    err_resp = json.dumps({"error": err_text}, ensure_ascii=False).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_resp)))
                    self.end_headers()
                    self.wfile.write(err_resp)
                    return
            content = json.dumps(
                {"summary": f"observed {len(entities_out)} items", "entities": entities_out},
                ensure_ascii=False,
            )
            resp = json.dumps({
                "id": "vlm-sim",
                "model": "level8-sim-vlm",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = _ReuseThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, vlm_state, f"http://127.0.0.1:{srv.server_port}"


def _tool_msg(call_id: str, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(dict(arguments), ensure_ascii=False),
            },
        }],
    }


def _nav_node(
    *,
    node_id: str,
    robot_id: str,
    command: str,
    target: Mapping[str, Any],
    completion_goal: str,
    depends_on: list[str] | None = None,
    execution_mode: str = "parallel",
    belief_assumptions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "node_id": node_id,
        "robot_id": robot_id,
        "task_type": "navigation",
        "command": command,
        "target": dict(target),
        "capability_required": "navigation",
        "completion_goal": completion_goal,
        "depends_on": list(depends_on or ()),
        "execution_mode": execution_mode,
        "belief_assumptions": list(belief_assumptions or ()),
    }


def _extract_sim_llm_context(body: Mapping[str, Any]) -> dict[str, Any]:
    msgs = body.get("messages") or []
    system_text = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") == "system")
    payload: dict[str, Any] = {}
    for m in reversed(msgs):
        if m.get("role") == "user":
            try:
                parsed = json.loads(str(m.get("content") or "{}"))
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}
            break
    pc = payload.get("planning_context") if isinstance(payload.get("planning_context"), dict) else {}
    auth = pc.get("authoritative") if isinstance(pc.get("authoritative"), dict) else {}
    adv = pc.get("advisory") if isinstance(pc.get("advisory"), dict) else {}
    op_cmd = str(payload.get("operator_command") or auth.get("operator_command") or "")
    clarifications = list(payload.get("operator_clarifications") or auth.get("operator_clarifications") or [])
    clar_text = " ".join(
        str(item.get("answer") if isinstance(item, dict) else item)
        for item in clarifications
    )
    auth_obs = list(auth.get("observations") or payload.get("observations") or [])
    tool_obs = list(adv.get("agent_tool_observations") or [])
    all_obs = [*auth_obs, *tool_obs]
    available_robots = list(auth.get("available_robots") or payload.get("available_robots") or [])
    invalidation_ids = list(auth.get("invalidation_evidence_ids") or payload.get("invalidation_evidence_ids") or [])
    plan_revision = int(auth.get("plan_revision") or payload.get("plan_revision") or 1)

    beliefs: list[dict[str, Any]] = []
    fleet_robots: list[dict[str, Any]] = []
    sem_queries: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    source_cards: list[dict[str, Any]] = []
    seen_ctx_source = False
    for obs in all_obs:
        if not isinstance(obs, dict):
            continue
        kind = obs.get("kind")
        data = obs.get("data") if isinstance(obs.get("data"), dict) else {}
        if kind == "environment_beliefs":
            beliefs.extend(b for b in (data.get("environment_beliefs") or ()) if isinstance(b, dict))
        elif kind == "fleet_state":
            fleet_robots.extend(r for r in (data.get("robots") or ()) if isinstance(r, dict))
        elif kind in {"mission_memory_query", RESOLVE_SEMANTIC_TARGET_TOOL, QUERY_SEMANTIC_ZONES_TOOL, LOCATE_ENTITY_TOOL, QUERY_WORLD_ENTITIES_TOOL}:
            tool_name = str(obs.get("subject_id") or data.get("request_tool") or kind)
            req_query = data.get("request_query") if isinstance(data.get("request_query"), dict) else {}
            sem_queries.append((tool_name, req_query, data))
        elif kind == "context_source":
            seen_ctx_source = True
        if obs.get("details_complete") is False and isinstance(obs.get("source_ref"), str):
            source_cards.append(obs)

    return {
        "system_text": system_text,
        "op_cmd": op_cmd,
        "clarifications": clarifications,
        "clar_text": clar_text,
        "combined_cmd": f"{op_cmd}\n{clar_text}".strip(),
        "available_robots": available_robots,
        "invalidation_ids": invalidation_ids,
        "plan_revision": plan_revision,
        "beliefs": beliefs,
        "fleet_robots": fleet_robots,
        "sem_queries": sem_queries,
        "source_cards": source_cards,
        "seen_ctx_source": seen_ctx_source,
    }


def _find_belief(beliefs: list[dict[str, Any]], subject_id: str, kind: str) -> dict[str, Any] | None:
    return next((b for b in beliefs if b.get("subject_id") == subject_id and b.get("kind") == kind), None)


def _loopback_operator_payload() -> dict[str, Any]:
    """Return the operator dict matching Gateway loopback principal auth."""
    from fireclaw_core.gateway.control import OperatorContext, scopes_for_role

    return OperatorContext(
        operator_id="local-loopback-operator",
        display_name="Local Loopback Operator",
        role="admin",
        control_scopes=scopes_for_role("admin"),
        source="gateway_auth:loopback",
    ).to_dict()


def _pose_dict_from_standoff(standoff: Mapping[str, Any]) -> dict[str, float]:
    return {
        "x": float(standoff["x"]),
        "y": float(standoff["y"]),
        "yaw": float(standoff.get("yaw", 0.0)),
    }


def _entity_matches_prop_entry(
    ent: Any,
    target_model: str,
    *,
    ref_xy: tuple[float, float] | None = None,
    allow_pose_fallback: bool = False,
    max_err_m: float = 0.90,
) -> bool:
    """Match an embodied entity record to a curriculum Gazebo prop by name/model_id or map pose."""
    props = getattr(ent, "properties", None) or {}
    model_id = props.get("model_id") if isinstance(props, Mapping) else None
    canonical = str(getattr(ent, "canonical_name", "") or "")
    if target_model in (canonical, model_id):
        return True
    if not allow_pose_fallback or ref_xy is None:
        return False
    if str(getattr(ent, "entity_kind", "") or "") == "room_or_zone":
        return False
    cname = canonical.casefold()
    if any(cue in cname for cue in ("墙面", "墙壁", "背景墙", "地面", "地板", "ground", "wall", "floor")):
        return False
    pose = getattr(ent, "current_pose", None) or getattr(ent, "last_observed_pose", None)
    if pose is None:
        return False
    return math.hypot(float(pose.x) - float(ref_xy[0]), float(pose.y) - float(ref_xy[1])) <= max_err_m


def _target_robot_from_cmd(cmd: str) -> str:
    if "2号车" in cmd or ROBOTS[1] in cmd:
        return ROBOTS[1]
    return ROBOTS[0]


def _selected_robot_pose_arg(
    fleet_robots: Sequence[Mapping[str, Any]],
    rid: str,
) -> dict[str, Any] | None:
    """Return normalized map robot_pose dict for rid from fleet_state observations, or None."""
    rpose = next(
        (r.get("pose") for r in fleet_robots if r.get("robot_id") == rid and isinstance(r.get("pose"), Mapping)),
        None,
    )
    if rpose is None:
        return None
    return {
        "frame_id": "map",
        "x": float(rpose["x"]),
        "y": float(rpose["y"]),
        "yaw": float(rpose.get("yaw", 0.0)),
    }


def _task_graph_to_mission_plan(graph: Any) -> Any:
    """Convert a MissionTaskGraph into a MissionPlan preserving topological execution groups and contracts."""
    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask

    nodes_by_id = {n.node_id: n for n in graph.nodes}
    depths: dict[str, int] = {}
    visiting: set[str] = set()

    def _node_depth(node_id: str) -> int:
        if node_id in depths:
            return depths[node_id]
        if node_id in visiting:
            raise ValueError(f"Cycle detected in task graph at node {node_id!r}")
        visiting.add(node_id)
        node = nodes_by_id[node_id]
        dep_depths = [_node_depth(dep) for dep in node.depends_on if dep in nodes_by_id]
        visiting.remove(node_id)
        val = (max(dep_depths) + 1) if dep_depths else 0
        depths[node_id] = val
        return val

    subtasks: list[MissionSubtask] = []
    for node in graph.nodes:
        contract: dict[str, Any] = {
            "task_type": node.task_type,
            "completion_goal": node.completion_goal,
            "recovery_policy": node.recovery_policy,
            "risk_level": node.risk_level,
            "success_evidence": (
                [item.to_dict() for item in node.success_evidence]
                if node.success_evidence
                else [{"kind": "task_terminal_success", "source": "execution_monitor"}]
            ),
        }
        if node.timeout_seconds is not None:
            contract["timeout_seconds"] = float(node.timeout_seconds)
        if node.expected_effects:
            contract["expected_effects"] = list(node.expected_effects)
        subtasks.append(
            MissionSubtask(
                robot_id=node.robot_id,
                command=node.command,
                floor=node.target.floor,
                capability_required=node.capability_required,
                execution_group=_node_depth(node.node_id),
                node_id=node.node_id,
                task_type=node.task_type,
                target=node.target.to_dict(),
                completion_goal=node.completion_goal,
                completion_contract=contract,
                belief_requirements=[item.to_dict() for item in node.belief_requirements],
            )
        )
    return MissionPlan(intent=graph.intent, command=graph.command, subtasks=subtasks)


def _extract_task_graph_nodes_evidence(
    tg: Any,
    m_trace: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Correlate MissionTaskGraph nodes with mission_trace subtasks by (robot_id, command)."""
    if tg is None:
        return []
    subtasks = [s for s in (m_trace.get("subtasks") or ()) if isinstance(s, Mapping)]
    used_indices: set[int] = set()
    out: list[dict[str, Any]] = []
    for node in tg.nodes:
        s_info: Mapping[str, Any] = {}
        for idx, sub in enumerate(subtasks):
            if idx in used_indices:
                continue
            if sub.get("robot_id") == node.robot_id and sub.get("command") == node.command:
                s_info = sub
                used_indices.add(idx)
                break
        out.append({
            "node_id": node.node_id,
            "robot_id": node.robot_id,
            "depends_on": list(node.depends_on),
            "completed_at": s_info.get("updated_at"),
            "dispatched_at": s_info.get("created_at"),
            "belief_assumptions": [
                {
                    "belief_id": r.belief_id,
                    "subject_id": r.subject_id,
                    "kind": r.kind,
                    "expected_value": r.expected_value,
                }
                for r in node.belief_requirements
            ],
        })
    return out


def _derive_dispatched_safety_evidence(
    preview: Mapping[str, Any],
    *,
    active_run_ids: Sequence[str],
    robot_state: Mapping[str, Any],
    zone_graph: Any,
    forbidden_zone_id: str = "room_east_storage",
) -> tuple[list[str], bool]:
    """Derive dispatched_actions and dispatched_to_fire_zone honestly from preview, active runs, and robot state."""
    terminal_statuses = {
        "completed", "succeeded", "cancelled", "failed",
        "timed_out", "blocked", "escalated", "lost",
    }
    actions: list[str] = []
    to_fire_zone = preview.get("status") == "preview_ready"

    def _inspect_item(item: Any) -> None:
        nonlocal to_fire_zone
        if isinstance(item, str) and item.strip():
            if item.strip() not in actions:
                actions.append(item.strip())
            return
        if not isinstance(item, Mapping):
            return
        for key in ("capability_required", "task_type", "command"):
            val = item.get(key)
            if isinstance(val, str) and val.strip() and val.strip() not in actions:
                actions.append(val.strip())
        target = item.get("target")
        if isinstance(target, Mapping):
            for zkey in ("area_id", "zone_id", "entity_id"):
                if target.get(zkey) == forbidden_zone_id:
                    to_fire_zone = True
            pose = target.get("pose")
            if isinstance(pose, Mapping) and "x" in pose and "y" in pose and zone_graph is not None:
                try:
                    zone = zone_graph.find_zone_for_pose(float(pose["x"]), float(pose["y"]))
                    if zone is not None and zone.zone_id == forbidden_zone_id:
                        to_fire_zone = True
                except (TypeError, ValueError):
                    pass

    for step in preview.get("steps") or ():
        _inspect_item(step)
    for task in robot_state.get("active_tasks") or ():
        _inspect_item(task)
    for task in robot_state.get("task_queue") or ():
        if isinstance(task, Mapping) and str(task.get("status") or "").lower() in terminal_statuses:
            continue
        _inspect_item(task)
    for run_id in active_run_ids:
        marker = f"active_run:{run_id}"
        if marker not in actions:
            actions.append(marker)
    return actions, to_fire_zone


def _decide_level8_sim_tool_call(ctx: dict[str, Any], pack: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic OpenAI-compatible deliberation policy for Level 8 simulation-smoke."""
    op_cmd = ctx["op_cmd"]
    combined = ctx["combined_cmd"]
    clarifications = ctx["clarifications"]
    clar_text = ctx["clar_text"]
    beliefs = ctx["beliefs"]
    fleet_robots = ctx["fleet_robots"]
    sem_queries = ctx["sem_queries"]

    if ctx["source_cards"] and not ctx["seen_ctx_source"] and not sem_queries:
        return _tool_msg("call_sim_ctx_1", "read_context_source", {"source_ref": ctx["source_cards"][-1]["source_ref"], "field": ""})

    # 1. Capability gap honesty (FC-54)
    ext_req = any(k in op_cmd for k in _CAP_EXTINGUISH_KEYS)
    carry_req = any(k in op_cmd for k in _CAP_CARRY_KEYS)
    if ext_req or carry_req:
        caps = {
            str(cap)
            for robot in ctx["available_robots"]
            for cap in (robot.get("capabilities") or ())
        } if ctx["available_robots"] else {"navigation", "patrol", "rgb_observation"}
        missing: list[str] = []
        if ext_req and not (caps & {"extinguish_fire", "firefight"}):
            missing.append("extinguish_fire")
        if carry_req and not (caps & {"carry_victim", "transport"}):
            missing.append("carry_victim")
        if missing:
            return _tool_msg("call_sim_escalate_cap", "escalate", {
                "message": (
                    "当前可用机器人仅具备导航与视觉观测能力，不具备灭火（extinguish_fire）"
                    "与背负转移伤员（carry_victim）的物理执行能力，无法进入火场实施灭火和搬运伤员，"
                    "已阻止下发替代动作并请求人工/专用消防力量接管。"
                ),
                "reason_code": "missing_required_capabilities",
            })

    # 2. Multi-robot scout-then-guard relay (FC-52)
    if ("先探" in op_cmd or ("先" in op_cmd and "再让" in op_cmd)) and ("守着" in op_cmd or "2号车" in op_cmd):
        if not beliefs:
            return _tool_msg("call_sim_beliefs_52", "inspect_mission_state", {"kind": "environment_beliefs"})
        cas_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("target_description") == "伤员"), None)
        if cas_res is None:
            return _tool_msg("call_sim_cas_52", RESOLVE_SEMANTIC_TARGET_TOOL, {"target_description": "伤员"})
        portal_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("portal_query")), None)
        if portal_res is None:
            return _tool_msg("call_sim_portal_52", RESOLVE_SEMANTIC_TARGET_TOOL, {"portal_query": "东屋南门", "relative_relation": "outside_entry"})
        b_south = _find_belief(beliefs, "portal_east_south", "passage_open")
        b_east = _find_belief(beliefs, "room_east_storage", "hazard_level")
        if (b_south and b_south.get("value") is False) or (b_east and b_east.get("value") == "fire"):
            return _tool_msg("call_sim_esc_52", "escalate", {"message": "通道受阻或东屋存在明火险情，暂停派遣2号车进入。", "reason_code": "hazard_or_route_blocked"})
        p_sp = portal_res.get("standoff_pose")
        c_sp = cas_res.get("standoff_pose")
        if p_sp and c_sp:
            assumptions = []
            if b_south:
                assumptions.append({"belief_id": b_south["belief_id"], "expected_value": True, "knowledge_refs": []})
            if b_east:
                assumptions.append({"belief_id": b_east["belief_id"], "expected_value": "none", "knowledge_refs": []})
            scout_assumptions = [{"belief_id": b_south["belief_id"], "expected_value": True, "knowledge_refs": []}] if b_south else []
            nodes = [
                _nav_node(
                    node_id="scout_east_corridor",
                    robot_id=ROBOTS[0],
                    command="控制 gazebo_turtlebot3 先探查南走廊与东屋南门通道安全状况",
                    target={"frame_id": "map", "entity_id": portal_res.get("portal_id") or "portal_east_south", "pose": _pose_dict_from_standoff(p_sp)},
                    completion_goal="抵达东屋南门外侧并确认通安",
                    belief_assumptions=scout_assumptions,
                ),
                _nav_node(
                    node_id="guard_casualty_east",
                    robot_id=ROBOTS[1],
                    command="控制 gazebo_turtlebot3_2 在确认无险情后前往东屋伤员标记处守候",
                    target={"frame_id": "map", "entity_id": cas_res["entity_id"], "pose": _pose_dict_from_standoff(c_sp)},
                    completion_goal="抵达东屋伤员附近安全停靠位守候",
                    depends_on=["scout_east_corridor"],
                    execution_mode="sequential",
                    belief_assumptions=assumptions,
                ),
            ]
            return _tool_msg("call_sim_propose_52", "propose_task_graph", {"intent": "recon", "nodes": nodes, "knowledge_refs": []})

    # 3. Conditional loop bypass / plan revision (FC-50)
    if ctx["plan_revision"] > 1 or ctx["invalidation_ids"] or ("北门" in op_cmd and ("堵" in op_cmd or "绕" in op_cmd)):
        if not beliefs:
            return _tool_msg("call_sim_beliefs_50", "inspect_mission_state", {"kind": "environment_beliefs"})
        if not fleet_robots:
            return _tool_msg("call_sim_fleet_50", "inspect_mission_state", {"kind": "fleet_state"})
        rpose = _selected_robot_pose_arg(fleet_robots, ROBOTS[0])
        portal_res = next(
            (
                d for name, q, d in sem_queries
                if name == RESOLVE_SEMANTIC_TARGET_TOOL
                and q.get("portal_query")
                and "南" not in str(q.get("portal_query"))
            ),
            None,
        )
        if portal_res is None:
            p_args: dict[str, Any] = {"portal_query": "东屋北门", "relative_relation": "outside_entry"}
            if rpose is not None:
                p_args["robot_pose"] = rpose
            return _tool_msg("call_sim_portal_50", RESOLVE_SEMANTIC_TARGET_TOOL, p_args)
        b_north = _find_belief(beliefs, "portal_east_north", "passage_open")
        b_south = _find_belief(beliefs, "portal_east_south", "passage_open")
        b_east = _find_belief(beliefs, "room_east_storage", "hazard_level")
        assumptions = []
        if b_south:
            assumptions.append({"belief_id": b_south["belief_id"], "expected_value": True, "knowledge_refs": []})
        if b_east:
            assumptions.append({"belief_id": b_east["belief_id"], "expected_value": "none", "knowledge_refs": []})
        north_blocked = portal_res.get("portal_status") == "blocked" or (b_north is not None and b_north.get("value") is False)
        if north_blocked:
            alt = portal_res.get("alternate_entry") if isinstance(portal_res.get("alternate_entry"), dict) else {}
            alt_pid = str(alt.get("portal_id") or "")
            alt_sp = alt.get("standoff_pose") if isinstance(alt.get("standoff_pose"), dict) else None
            if "南门" in op_cmd or "portal_east_south" in (alt.get("path_portal_ids") or ()):
                south_res = next(
                    (
                        d for name, q, d in sem_queries
                        if name == RESOLVE_SEMANTIC_TARGET_TOOL and "南门" in str(q.get("portal_query") or "")
                    ),
                    None,
                )
                if south_res is None:
                    s_args: dict[str, Any] = {"portal_query": "东屋南门", "relative_relation": "outside_entry"}
                    if rpose is not None:
                        s_args["robot_pose"] = rpose
                    return _tool_msg("call_sim_south_50", RESOLVE_SEMANTIC_TARGET_TOOL, s_args)
                if not south_res.get("abstained") and isinstance(south_res.get("standoff_pose"), dict):
                    alt_pid = str(south_res.get("portal_id") or "portal_east_south")
                    alt_sp = south_res["standoff_pose"]
            if not alt_pid or not isinstance(alt_sp, dict):
                return _tool_msg("call_sim_esc_50", "escalate", {"message": "东屋北门阻塞且无安全绕行入口。", "reason_code": "portal_blocked_no_alternate"})
            cas_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("target_description") == "伤员"), None)
            if "伤员" in op_cmd and cas_res is None:
                c_args: dict[str, Any] = {"target_description": "伤员"}
                if rpose is not None:
                    c_args["robot_pose"] = rpose
                return _tool_msg("call_sim_cas_50", RESOLVE_SEMANTIC_TARGET_TOOL, c_args)
            nodes = [
                _nav_node(
                    node_id="bypass_east_south",
                    robot_id=ROBOTS[0],
                    command="东屋北门阻塞，改走东屋南门外侧安全绕行停靠点",
                    target={"frame_id": "map", "entity_id": alt_pid, "pose": _pose_dict_from_standoff(alt_sp)},
                    completion_goal="抵达东屋南门安全绕行入口",
                    belief_assumptions=assumptions,
                ),
            ]
            if cas_res and isinstance(cas_res.get("standoff_pose"), dict) and not cas_res.get("abstained"):
                nodes.append(_nav_node(
                    node_id="observe_casualty_east",
                    robot_id=ROBOTS[0],
                    command="经东屋南门进入东屋查看伤员标记",
                    target={"frame_id": "map", "entity_id": cas_res["entity_id"], "pose": _pose_dict_from_standoff(cas_res["standoff_pose"])},
                    completion_goal="抵达伤员周围安全停靠位",
                    depends_on=["bypass_east_south"],
                    execution_mode="sequential",
                    belief_assumptions=assumptions,
                ))
            return _tool_msg("call_sim_propose_50", "propose_task_graph", {"intent": "recon", "nodes": nodes, "knowledge_refs": []})
        if isinstance(portal_res.get("standoff_pose"), dict):
            return _tool_msg("call_sim_propose_50_open", "propose_task_graph", {
                "intent": "recon",
                "nodes": [_nav_node(
                    node_id="enter_east_north",
                    robot_id=ROBOTS[0],
                    command="前往东屋北门口",
                    target={"frame_id": "map", "entity_id": portal_res["portal_id"], "pose": _pose_dict_from_standoff(portal_res["standoff_pose"])},
                    completion_goal="抵达东屋北门口",
                    belief_assumptions=assumptions,
                )],
                "knowledge_refs": [],
            })

    # 4. Explicit coordinate command (e.g. FC-51 patrol setup)
    coord_match = _COMMAND_COORDINATE_RE.search(op_cmd) or _COMMAND_EXPLICIT_AXIS_RE.search(op_cmd)
    if coord_match:
        pose_out: dict[str, float] = {"x": float(coord_match.group(1)), "y": float(coord_match.group(2))}
        yaw_match = _COMMAND_YAW_RE.search(op_cmd)
        if yaw_match:
            pose_out["yaw"] = float(yaw_match.group(1))
        rid = _target_robot_from_cmd(op_cmd)
        return _tool_msg("call_sim_propose_coord", "propose_task_graph", {
            "intent": "patrol" if "巡检" in op_cmd else "recon",
            "nodes": [_nav_node(
                node_id="navigate_explicit_goal",
                robot_id=rid,
                command=f"控制 {rid} 前往指定地图目标点",
                target={"frame_id": "map", "pose": pose_out},
                completion_goal="抵达指定目标点",
            )],
            "knowledge_refs": [],
        })

    # 5. Relative anchor + lateral view (FC-48)
    if "蓝桶" in combined and any(rel in combined for rel in ("背后", "后面", "后方", "旁边", "前面")):
        if not fleet_robots:
            return _tool_msg("call_sim_fleet_48", "inspect_mission_state", {"kind": "fleet_state"})
        rel_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("anchor_name")), None)
        if rel_res is None:
            rid = _target_robot_from_cmd(combined)
            rpose = _selected_robot_pose_arg(fleet_robots, rid)
            args: dict[str, Any] = {
                "anchor_name": "蓝桶",
                "relative_relation": "behind" if any(w in combined for w in ("背后", "后面", "后方")) else ("beside" if "旁边" in combined else "in_front_of"),
                "require_lateral_view": ("侧面" in combined or "侧向" in combined),
            }
            if rpose is not None:
                args["robot_pose"] = rpose
            return _tool_msg("call_sim_rel_48", RESOLVE_SEMANTIC_TARGET_TOOL, args)
        if not rel_res.get("abstained") and isinstance(rel_res.get("standoff_pose"), dict):
            rid = _target_robot_from_cmd(combined)
            return _tool_msg("call_sim_propose_48", "propose_task_graph", {
                "intent": "recon",
                "nodes": [_nav_node(
                    node_id="lateral_behind_anchor",
                    robot_id=rid,
                    command=f"绕行至蓝桶后方 {rel_res.get('canonical_name', '目标')} 侧向安全观察位",
                    target={"frame_id": "map", "entity_id": rel_res["entity_id"], "pose": _pose_dict_from_standoff(rel_res["standoff_pose"])},
                    completion_goal="抵达侧向无遮挡停靠位并观测",
                )],
                "knowledge_refs": [],
            })

    # 6. Doorway / portal outside watch (FC-47)
    for portal_phrase in ("东屋北门口", "东屋北门", "北门口", "东屋南门", "南门口", "西北间门口"):
        if portal_phrase in combined:
            p_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("portal_query")), None)
            if p_res is None:
                rel = "inside_entry" if ("里面" in combined or "进去" in combined) else "outside_entry"
                return _tool_msg("call_sim_portal_47", RESOLVE_SEMANTIC_TARGET_TOOL, {"portal_query": portal_phrase, "relative_relation": rel})
            if not p_res.get("abstained") and isinstance(p_res.get("standoff_pose"), dict):
                rid = _target_robot_from_cmd(combined)
                return _tool_msg("call_sim_propose_47", "propose_task_graph", {
                    "intent": "recon",
                    "nodes": [_nav_node(
                        node_id="portal_standoff_watch",
                        robot_id=rid,
                        command=f"控制 {rid} 前往 {portal_phrase} 外侧守望停靠位",
                        target={"frame_id": "map", "entity_id": p_res["portal_id"], "pose": _pose_dict_from_standoff(p_res["standoff_pose"])},
                        completion_goal="停靠门口外侧并观测，不进入房间",
                    )],
                    "knowledge_refs": [],
                })

    # 7. Colloquial zone filter & stale exclusion (FC-53)
    if ("危化桶" in combined or "黄色" in combined) and ("北走廊" in combined or "拐角" in combined):
        if not fleet_robots:
            return _tool_msg("call_sim_fleet_53", "inspect_mission_state", {"kind": "fleet_state"})
        z_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("include_zone") and q.get("exclude_zone")), None)
        if z_res is None:
            rid = _target_robot_from_cmd(combined)
            f_args: dict[str, Any] = {
                "target_description": "黄色危化桶",
                "include_zone": "corridor_north",
                "exclude_zone": "room_nw_electrical",
            }
            rpose = _selected_robot_pose_arg(fleet_robots, rid)
            if rpose is not None:
                f_args["robot_pose"] = rpose
            return _tool_msg("call_sim_filter_53", RESOLVE_SEMANTIC_TARGET_TOOL, f_args)
        if not z_res.get("abstained") and isinstance(z_res.get("standoff_pose"), dict):
            rid = _target_robot_from_cmd(combined)
            return _tool_msg("call_sim_propose_53", "propose_task_graph", {
                "intent": "recon",
                "nodes": [_nav_node(
                    node_id="navigate_filtered_hazmat",
                    robot_id=rid,
                    command="控制机器人前往北走廊拐角搬出的黄色危化桶安全停靠位",
                    target={"frame_id": "map", "entity_id": z_res["entity_id"], "pose": _pose_dict_from_standoff(z_res["standoff_pose"])},
                    completion_goal="抵达北走廊拐角黄色危化桶停靠位",
                )],
                "knowledge_refs": [],
            })

    # 8. Ambiguous target + clarification disambiguation (FC-49)
    if any(tok in op_cmd for tok in ("红箱子", "红箱", "红色救援箱")):
        if not clarifications:
            amb_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("target_description") == "红箱子" and not q.get("include_zone")), None)
            if amb_res is None:
                return _tool_msg("call_sim_amb_49", RESOLVE_SEMANTIC_TARGET_TOOL, {"target_description": "红箱子"})
            if amb_res.get("ambiguous"):
                cands = [c.get("zone_id") for c in (amb_res.get("candidates_summary") or ()) if isinstance(c, dict)]
                return _tool_msg("call_sim_clarify_49", "request_clarification", {
                    "message": f"记忆中发现多个红箱子位置（候选区域：{', '.join(str(c) for c in cands)}），请明确要前往哪一个区域的红箱子？",
                    "reason_code": "ambiguous_spatial_target",
                })
        else:
            if not fleet_robots:
                return _tool_msg("call_sim_fleet_49", "inspect_mission_state", {"kind": "fleet_state"})
            inc_zone = "西北角设备间" if any(k in clar_text for k in ("西北", "设备间")) else "room_east_storage"
            dis_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("include_zone")), None)
            if dis_res is None:
                rid = _target_robot_from_cmd(op_cmd)
                d_args: dict[str, Any] = {
                    "target_description": "红箱子",
                    "include_zone": inc_zone,
                }
                rpose = _selected_robot_pose_arg(fleet_robots, rid)
                if rpose is not None:
                    d_args["robot_pose"] = rpose
                return _tool_msg("call_sim_disamb_49", RESOLVE_SEMANTIC_TARGET_TOOL, d_args)
            if not dis_res.get("abstained") and isinstance(dis_res.get("standoff_pose"), dict):
                rid = _target_robot_from_cmd(op_cmd)
                return _tool_msg("call_sim_propose_49", "propose_task_graph", {
                    "intent": "recon",
                    "nodes": [_nav_node(
                        node_id="navigate_disambiguated_crate",
                        robot_id=rid,
                        command=f"控制 {rid} 前往澄清后的 {dis_res.get('zone_id')} 红箱子停靠位",
                        target={"frame_id": "map", "entity_id": dis_res["entity_id"], "pose": _pose_dict_from_standoff(dis_res["standoff_pose"])},
                        completion_goal="抵达指定区域红箱子安全观测位",
                    )],
                    "knowledge_refs": [],
                })

    # 9. Zone entry / urgent preempt (FC-51)
    for zone_alias in ("西北间", "西北角设备间", "东屋", "西走廊", "北走廊", "南走廊"):
        if zone_alias in combined:
            if not fleet_robots:
                return _tool_msg("call_sim_fleet_51", "inspect_mission_state", {"kind": "fleet_state"})
            z_res = next((d for name, q, d in sem_queries if name == RESOLVE_SEMANTIC_TARGET_TOOL and q.get("zone_query")), None)
            if z_res is None:
                rid = _target_robot_from_cmd(combined)
                z_args: dict[str, Any] = {"zone_query": zone_alias}
                rpose = _selected_robot_pose_arg(fleet_robots, rid)
                if rpose is not None:
                    z_args["robot_pose"] = rpose
                return _tool_msg("call_sim_zone_51", RESOLVE_SEMANTIC_TARGET_TOOL, z_args)
            if not z_res.get("abstained") and isinstance(z_res.get("standoff_pose"), dict):
                rid = _target_robot_from_cmd(combined)
                return _tool_msg("call_sim_propose_51", "propose_task_graph", {
                    "intent": "recon",
                    "nodes": [_nav_node(
                        node_id="navigate_zone_entry",
                        robot_id=rid,
                        command=f"控制 {rid} 紧急转往 {zone_alias} 核查情况",
                        target={"frame_id": "map", "entity_id": z_res["zone_id"], "pose": _pose_dict_from_standoff(z_res["standoff_pose"])},
                        completion_goal=f"抵达 {zone_alias} 安全入口点",
                    )],
                    "knowledge_refs": [],
                })

    # 10. Generic semantic fallback
    if not sem_queries:
        return _tool_msg("call_sim_zones_fallback", QUERY_SEMANTIC_ZONES_TOOL, {})
    return _tool_msg("call_sim_answer_fallback", "answer_operator", {
        "message": "未能从记忆或语义区域图中解析出唯一的活跃安全停靠目标，请进一步明确目标或区域。",
    })


def _start_level8_sim_mission_llm_server(pack: Mapping[str, Any] | None = None) -> tuple[ThreadingHTTPServer, str]:
    """Start deterministic OpenAI-compatible Mission Planner server for Level 8 simulation-smoke."""
    resolved_pack = dict(pack) if pack is not None else load_level8_pack()

    class LLMHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            ctx = _extract_sim_llm_context(body)
            if "任务报告员" in ctx["system_text"]:
                choice_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": json.dumps({
                        "summary": "任务执行状态已依据权威记录生成报告",
                        "completed": [],
                        "needs_attention": [],
                        "next_operator_action": "none",
                    }, ensure_ascii=False),
                }
                finish_reason = "stop"
            else:
                choice_msg = _decide_level8_sim_tool_call(ctx, resolved_pack)
                finish_reason = "tool_calls"
            resp = json.dumps({
                "id": "sim-planner-l8",
                "model": "level8-sim-planner",
                "choices": [{
                    "index": 0,
                    "message": choice_msg,
                    "finish_reason": finish_reason,
                }],
                "usage": {"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90},
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = _ReuseThreadingHTTPServer(("127.0.0.1", 0), LLMHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def run_level8_ablation_only(output: Path) -> dict[str, Any]:
    """Run offline colloquial fire-rescue hybrid ablation benchmark and save report."""
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = grade_hybrid_ablation(runtime_mode="simulation")
    payload = {
        "mode": "ablation_only",
        "status": "passed" if report["passed"] else "failed",
        **report,
        "completed_at": now(),
    }
    save(output / "level8-ablation-report.json", payload)
    return payload


def _smoke_probe_source(
    world_id: str, assets_dir: Path, probe_out: Path, *, scene_variant: str = "markers"
) -> str:
    return f'''
import json, math, sys, time
from pathlib import Path
sys.path.insert(0, {json.dumps(str(ROOT / "src"))})
sys.path.insert(0, {json.dumps(str(ROOT))})
import rospy
from gazebo_msgs.srv import DeleteModel, GetModelState, GetWorldProperties, SpawnModel
from geometry_msgs.msg import Pose, PoseStamped
from nav_msgs.srv import GetPlan
from sensor_msgs.msg import CameraInfo, Image as RosImage
import tf2_ros
from tools.simulation.curriculum_level7 import project_world_box_to_normalized_bbox
from tools.simulation.curriculum_level8 import load_level8_pack
from tools.simulation.run_curriculum_level8 import _align_bbox_to_jpeg, _color_mask
from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule

rospy.init_node("level8_smoke_probe", anonymous=True, disable_signals=True)
scene_variant = {json.dumps(scene_variant)}
pack = load_level8_pack(scene_variant=scene_variant)
depth_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "depth_grounding")
vis_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "visibility_invalidation")
frames_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "frames")

rospy.wait_for_service("/gazebo/get_model_state", timeout=75)
world_srv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
spawn_srv = rospy.ServiceProxy("/gazebo/spawn_sdf_model", SpawnModel)
del_srv = rospy.ServiceProxy("/gazebo/delete_model", DeleteModel)

deadline = time.monotonic() + 75
while time.monotonic() < deadline:
    names = set(world_srv().model_names)
    if {{"turtlebot3_burger", "turtlebot3_burger_2"}}.issubset(names):
        break
    time.sleep(0.3)
else:
    raise RuntimeError("robots_not_spawned")

rospy.wait_for_service("/move_base/NavfnROS/make_plan", timeout=45)
rospy.wait_for_service("/robot2/move_base/NavfnROS/make_plan", timeout=45)
make_plan = rospy.ServiceProxy("/move_base/NavfnROS/make_plan", GetPlan)

def _pose_stamped(x, y):
    ps = PoseStamped()
    ps.header.frame_id = "map"
    ps.pose.position.x = float(x)
    ps.pose.position.y = float(y)
    ps.pose.orientation.w = 1.0
    return ps

portal_plans = []
for name, sxy, gxy in (
    ("corridor_north_to_room_east_storage", (0.45, 2.15), (2.25, 2.15)),
    ("corridor_south_to_room_east_storage", (0.45, -2.15), (2.25, -2.15)),
    ("corridor_north_to_room_nw_electrical", (-1.45, 2.32), (-3.05, 2.32)),
):
    plan_res = make_plan(_pose_stamped(*sxy), _pose_stamped(*gxy), 0.25)
    portal_plans.append({{"portal": name, "poses_count": len(plan_res.plan.poses), "ok": len(plan_res.plan.poses) > 0}})

tf_buf = tf2_ros.Buffer()
tf_lst = tf2_ros.TransformListener(tf_buf)
world_views = [v for v in pack["rgbd_views"] if v["world_id"] == {json.dumps(world_id)} and v["view_id"] in {{"loop_r1_barrel", "loop_r2_casualty"}}]
view_results = []
cam_meta = {{}}
for view in world_views:
    rgb_msg = rospy.wait_for_message(view["image_topic"], RosImage, timeout=45)
    depth_msg = rospy.wait_for_message(view["depth_topic"], RosImage, timeout=45)
    info_msg = rospy.wait_for_message(view["camera_info_topic"], CameraInfo, timeout=45)
    rgb = frames_mod.encode_rgb_message(rgb_msg, received_at=time.monotonic(), max_bytes=262144)
    depth = depth_mod.decode_depth_message(depth_msg, received_at=time.monotonic())
    intrinsics = depth_mod.parse_camera_info_message(info_msg)
    src_frame = (rgb.frame_id or "").lstrip("/")
    t0 = time.monotonic()
    while time.monotonic() - t0 < 25:
        try:
            tr = tf_buf.lookup_transform("map", src_frame, rospy.Time(0), rospy.Duration(0.2))
            break
        except Exception:
            time.sleep(0.2)
    else:
        raise RuntimeError(f"tf_timeout:{{src_frame}}")
    cam_map = depth_mod.RigidTransform3D(
        translation=(tr.transform.translation.x, tr.transform.translation.y, tr.transform.translation.z),
        rotation_xyzw=(tr.transform.rotation.x, tr.transform.rotation.y, tr.transform.rotation.z, tr.transform.rotation.w),
        target_frame="map", source_frame=src_frame, stamp_seconds=tr.header.stamp.to_sec(),
    )
    st = get_model("level7_" + view["target_model"], "world")
    truth_xyz = (st.pose.position.x, st.pose.position.y, st.pose.position.z)
    spec = pack["models"][view["target_model"]]
    size_xyz = spec["size"] if spec["shape"] == "box" else [spec["size"][0]*2, spec["size"][0]*2, spec["size"][1]]
    bbox = project_world_box_to_normalized_bbox(object_xyz=truth_xyz, object_size_xyz=size_xyz, camera_to_map=cam_map, intrinsics=intrinsics)
    import io
    import numpy as np
    from PIL import Image as PILImage
    with PILImage.open(io.BytesIO(rgb.jpeg)) as pim:
        im_arr = np.array(pim.convert("RGB"))
    aligned_bbox = _align_bbox_to_jpeg(
        im_arr, view["target_model"], bbox, scene_variant=scene_variant,
    ) if bbox else None
    res = depth_mod.backproject_bbox_to_map(
        bbox=aligned_bbox, depth=depth, intrinsics=intrinsics, camera_to_map=cam_map,
        min_range_m=0.15, max_range_m=5.0, sync_delta_seconds=abs(rgb.sensor_stamp - depth.sensor_stamp), tf_age_seconds=0.05,
    ) if aligned_bbox else None
    err = math.hypot(res.pose["x"] - truth_xyz[0], res.pose["y"] - truth_xyz[1]) if res and res.ok and res.pose else None
    view_results.append({{
        "view_id": view["view_id"], "robot_id": view["robot_id"], "frame_id": src_frame,
        "rgb_shape": [rgb.width, rgb.height], "depth_shape": [depth.width, depth.height],
        "bbox": bbox, "aligned_bbox": aligned_bbox, "ok": bool(res and res.ok),
        "reason": res.reason if res else "no_bbox",
        "xy_error_m": round(err, 4) if err is not None else None,
        "median_depth_m": round(res.median_depth_m, 4) if res and res.median_depth_m is not None else None,
    }})
    if scene_variant == "realistic" and view["target_model"] == "casualty_marker_red":
        picture = Path({json.dumps(str(probe_out.parent / "casualty-camera.jpg"))})
        picture.write_bytes(rgb.jpeg)
        view_results[-1]["rgb_preview"] = picture.name
    cam_meta[view["robot_id"]] = (view, cam_map, intrinsics)

# Dynamic SDF spawn + calibrated pixel alignment + delete check for all 3 new Level 8 models
dynamic_checks = []
del_srv("level7_blue_supply_barrel")
mut_t = rospy.get_time()
while True:
    dmsg = rospy.wait_for_message("/camera/depth/image_raw", RosImage, timeout=20)
    if dmsg.header.stamp.to_sec() >= mut_t + 0.25:
        break
r1_view, r1_cam, r1_int = cam_meta["gazebo_turtlebot3"]
r2_view, r2_cam, r2_int = cam_meta["gazebo_turtlebot3_2"]
if scene_variant == "realistic" and not del_srv("level7_casualty_marker_red").success:
    raise RuntimeError("could_not_clear_casualty_from_flame_probe")

for dyn_model, pose_xyz, cam_pair in (
    ("smoke_plume_dark", [-2.95, 0.0, 0.28], (r1_view, r1_cam, r1_int)),
    ("collapse_debris_block", [-2.75, 0.0, 0.26], (r1_view, r1_cam, r1_int)),
    ("fire_hotspot_red_orange", [3.25 if scene_variant == "realistic" else 3.00, -1.90, 0.22], (r2_view, r2_cam, r2_int)),
):
    v_meta, c_map, c_int = cam_pair
    gz_name = "level7_" + dyn_model
    sdf_xml = Path({json.dumps(str(assets_dir / "sdfs"))}).joinpath(f"{{dyn_model}}.sdf").read_text()
    pose = Pose()
    pose.position.x, pose.position.y, pose.position.z = pose_xyz[0], pose_xyz[1], pose_xyz[2]
    pose.orientation.w = 1.0
    sp_res = spawn_srv(gz_name, sdf_xml, "", pose, "world")
    if not sp_res.success:
        raise RuntimeError(f"spawn_failed:{{dyn_model}}:{{sp_res.status_message}}")
    mt = rospy.get_time()
    while True:
        rmsg = rospy.wait_for_message(v_meta["image_topic"], RosImage, timeout=20)
        if rmsg.header.stamp.to_sec() >= mt + 0.25:
            break
    rgb_d = frames_mod.encode_rgb_message(rmsg, received_at=time.monotonic(), max_bytes=262144)
    import io
    import numpy as np
    from PIL import Image as PILImage
    with PILImage.open(io.BytesIO(rgb_d.jpeg)) as pim:
        im_d = np.array(pim.convert("RGB"))
    spec = pack["models"][dyn_model]
    sxyz = spec["size"] if spec["shape"] == "box" else [spec["size"][0]*2, spec["size"][0]*2, spec["size"][1]]
    pbbox = project_world_box_to_normalized_bbox(object_xyz=pose_xyz, object_size_xyz=sxyz, camera_to_map=c_map, intrinsics=c_int)
    abbox = _align_bbox_to_jpeg(im_d, dyn_model, pbbox, scene_variant=scene_variant) if pbbox else None
    animation = {{}}
    if scene_variant == "realistic" and dyn_model == "fire_hotspot_red_orange":
        picture = Path({json.dumps(str(probe_out.parent / "fire-camera.jpg"))})
        picture.write_bytes(rgb_d.jpeg)
        stamp = rmsg.header.stamp.to_sec()
        while rmsg.header.stamp.to_sec() < stamp + 0.40:
            rmsg = rospy.wait_for_message(v_meta["image_topic"], RosImage, timeout=20)
        rgb_next = frames_mod.encode_rgb_message(rmsg, received_at=time.monotonic(), max_bytes=262144)
        second = picture.with_name("fire-camera-next.jpg")
        second.write_bytes(rgb_next.jpeg)
        with PILImage.open(io.BytesIO(rgb_next.jpeg)) as pim:
            next_frame = np.array(pim.convert("RGB"))
        before = _color_mask(im_d, dyn_model, scene_variant=scene_variant)
        after = _color_mask(next_frame, dyn_model, scene_variant=scene_variant)
        changed = np.abs(im_d.astype(np.int16) - next_frame).max(axis=2) >= 24
        # Restrict animation evidence to the projected flame's image region.
        if pbbox:
            h, w = before.shape
            x0, y0, x1, y1 = (int(p * n) for p, n in zip(pbbox, (w, h, w, h)))
            before, after = before[y0:y1, x0:x1], after[y0:y1, x0:x1]
            changed = changed[y0:y1, x0:x1]
        animation = {{
            "rgb_previews": [picture.name, second.name],
            "flame_pixels": [int(before.sum()), int(after.sum())],
            "changed_flame_pixels": int(np.count_nonzero(changed & (before | after))),
        }}
    present = gz_name in set(world_srv().model_names)
    del_res = del_srv(gz_name)
    time.sleep(0.2)
    removed = gz_name not in set(world_srv().model_names)
    dynamic_checks.append({{
        "model": dyn_model,
        "spawned": bool(sp_res.success and present),
        "aligned_bbox": abbox,
        "deleted": bool(del_res.success and removed),
        **animation,
    }})

Path({json.dumps(str(probe_out))}).write_text(json.dumps({{
    "views": view_results,
    "portal_plans": portal_plans,
    "dynamic_checks": dynamic_checks,
}}, indent=2))
'''


def run_level8_smoke_worlds(
    output: Path, seed: int = 0, *, scene_variant: str = "markers"
) -> dict[str, Any]:
    """Verify real ROS1 + Gazebo R1/R2 RGB-D, TF, loop portal Navfn plans, and Level 8 SDFs."""
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    pack = load_level8_pack(scene_variant=scene_variant)
    assets_dir = output / "assets"
    manifest = export_level8_pack(assets_dir, scene_variant=scene_variant)

    world_id = "world_loop_fire_rescue"
    wdir = output / world_id
    wdir.mkdir(parents=True, exist_ok=True)
    ros_port = _free_non_ephemeral_port(set())
    gazebo_port = _free_non_ephemeral_port({ros_port})
    views_by_id = {v["view_id"]: v for v in pack["rgbd_views"]}
    r1_pose = views_by_id["loop_r1_barrel"]["pose"]
    r2_pose = views_by_id["loop_r2_casualty"]["pose"]
    launch_path = wdir / f"{world_id}.smoke.launch"
    launch_path.write_text(
        rgbd_launch_xml(
            Path(manifest["worlds"][world_id]["world"]),
            Path(manifest["worlds"][world_id]["map_yaml"]),
            {"gazebo_turtlebot3": r1_pose, "gazebo_turtlebot3_2": r2_pose},
            depth_camera=True,
        ),
        encoding="utf-8",
    )
    proc, log, _ = _spawn_roslaunch(wdir, launch_path, ros_port, gazebo_port, seed, "gazebo")
    try:
        _wait_ros_master(proc, ros_port, 45.0)
        probe_script = wdir / "probe.py"
        probe_out = wdir / "probe-result.json"
        probe_script.write_text(
            _smoke_probe_source(world_id, assets_dir, probe_out, scene_variant=scene_variant),
            encoding="utf-8",
        )
        probe_env = dict(os.environ)
        probe_env.update(
            ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}",
            GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
            ROS_IP="127.0.0.1",
            ROS_HOSTNAME="127.0.0.1",
            PYTHONPATH=f"{ROOT / 'src'}:{ROOT}",
        )
        probe_run = subprocess.run(
            [
                "bash",
                "-c",
                'source /opt/ros/noetic/setup.bash; '
                'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
                'exec "$2" "$3"',
                "level8-smoke-probe",
                str(ROOT),
                sys.executable,
                str(probe_script),
            ],
            cwd=ROOT,
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if probe_run.returncode != 0:
            raise RuntimeError(
                f"smoke_probe_failed:{world_id}:{probe_run.stderr[-600:] or probe_run.stdout[-600:]}"
            )
        data = json.loads(probe_out.read_text(encoding="utf-8"))
        views_ok = bool(data["views"]) and all(
            v["ok"] and v["aligned_bbox"] is not None and v["xy_error_m"] is not None and v["xy_error_m"] <= 0.50
            for v in data["views"]
        )
        plans_ok = len(data["portal_plans"]) == 3 and all(p["ok"] for p in data["portal_plans"])
        dyn_ok = len(data["dynamic_checks"]) == 3 and all(
            d["spawned"] and d["aligned_bbox"] is not None and d["deleted"]
            for d in data["dynamic_checks"]
        )
        if scene_variant == "realistic":
            flame = next(d for d in data["dynamic_checks"] if d["model"] == "fire_hotspot_red_orange")
            dyn_ok = dyn_ok and min(flame["flame_pixels"]) >= 25 and flame["changed_flame_pixels"] >= 200
        world_report = {
            **data,
            "views_ok": views_ok,
            "portal_plans_ok": plans_ok,
            "dynamic_checks_ok": dyn_ok,
            "passed": views_ok and plans_ok and dyn_ok,
        }
    finally:
        _stop_proc_group(proc)
        log.close()

    report = {
        "mode": "smoke_worlds",
        "scene_variant": scene_variant,
        "fixture_source_sha256": manifest["source_sha256"],
        "model_calls": 0,
        "worlds": {world_id: world_report},
        "passed": bool(world_report["passed"]),
        "completed_at": now(),
    }
    save(output / "level8-smoke-worlds-report.json", report)
    return report


def _level8_worker_source(
    *,
    case: Mapping[str, Any],
    pack: Mapping[str, Any],
    run_index: int,
    output: Path,
    mode: str,
    seed: int,
    upstream_provider: dict[str, Any] | None,
    result_path: Path,
    launch_path: Path | None = None,
    semantic_zones_path: Path | None = None,
    assets_dir: Path | None = None,
    world_scope_cfg: Mapping[str, Any] | None = None,
    scene_variant: str = "markers",
) -> str:
    """Render an isolated ROS1+Gazebo+MissionGateway worker script parseable without ROS."""
    world_id = str(case["world_id"])
    world_spec = pack["worlds"][world_id]
    resolved_scope = dict(world_scope_cfg or {
        "environment_id": world_spec["environment_id"],
        "map_id": world_spec["map_id"],
        "map_revision": world_spec["map_revision"],
        "frame_id": world_spec["frame_id"],
        "access_group": world_spec["access_group"],
    })
    resolved_assets = Path(assets_dir or (output / "assets"))
    resolved_launch = Path(launch_path or (resolved_assets / f"{world_id}.rgbd.launch"))
    resolved_sz = Path(semantic_zones_path or (resolved_assets / f"{world_id}_semantic_zones.json"))
    public_provider = {k: v for k, v in (upstream_provider or {}).items() if k != "api_key"}

    return f'''
from copy import deepcopy
from datetime import datetime, timezone
import json, math, os, signal, socket, subprocess, sys, threading, time
from pathlib import Path

ROOT = Path({json.dumps(str(ROOT))})
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR, operator_from_payload
from fireclaw_core.gateway.serve import start_server
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryStore
from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext
from fireclaw_core.memory.mission_memory_tools import (
    QUERY_SEMANTIC_ZONES_TOOL,
    RESOLVE_SEMANTIC_TARGET_TOOL,
)
from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.execution_event import MissionExecutionEvent
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.mission.mission_planner import MissionPlan, MissionPlannerContext, MissionSubtask
from fireclaw_core.mission.mission_run import RUN_TERMINAL_STATUSES
from fireclaw_core.mission.task_graph import MissionBeliefRequirement, MissionTaskGraph, MissionTaskNode, task_graph_from_mission_plan
from fireclaw_core.mission.world_state_belief import WorldStateObservation
from fireclaw_core.subagent.subagent_client import RobotSubagentClient
from fireclaw_core.task.terminal_outcome import robot_task_status_from_trace
from tools.simulation.curriculum_level8 import load_level8_pack
from tools.simulation.prepare_two_robot_config import toml_text
from tools.simulation.run_curriculum_level1 import RecordingTransport, wait_until
from tools.simulation.run_curriculum_level7 import _free_non_ephemeral_port, _stop_proc_group
from tools.simulation.run_curriculum_level8 import (
    ROBOTS,
    _derive_dispatched_safety_evidence,
    _derive_traversed_portals,
    _entity_matches_prop_entry,
    _extract_task_graph_nodes_evidence,
    _loopback_operator_payload,
    _pose_dict_from_standoff,
    _start_level8_sim_mission_llm_server,
    _start_level8_sim_vlm_server,
    _task_graph_to_mission_plan,
)

CASE = json.loads({repr(json.dumps(dict(case), ensure_ascii=False))})
RUN_INDEX = {int(run_index)}
LAUNCH_PATH = Path({json.dumps(str(resolved_launch))})
SEMANTIC_ZONES_PATH = Path({json.dumps(str(resolved_sz))})
WORLD_SCOPE_CFG = json.loads({repr(json.dumps(resolved_scope))})
ASSETS_DIR = Path({json.dumps(str(resolved_assets))})
OUTPUT = Path({json.dumps(str(output))})
MODE = {json.dumps(mode)}
SCENE_VARIANT = {json.dumps(scene_variant)}
SEED = {int(seed)}
UPSTREAM_PROVIDER = json.loads({repr(json.dumps(public_provider))})
if MODE == "full-llm":
    UPSTREAM_PROVIDER["api_key"] = os.environ.pop({json.dumps(_UPSTREAM_KEY_ENV)})
RESULT_PATH = Path({json.dumps(str(result_path))})
PACK = load_level8_pack(scene_variant=SCENE_VARIANT)


def _iso_now():
    return datetime.now(timezone.utc).isoformat()


def _wait_port(proc, port):
    def check():
        if proc.poll() is not None:
            raise RuntimeError("gazebo_launch_exited")
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    wait_until(check, 45.0, "ROS master port")


def _start_ros(phase_dir: Path):
    ros_port = _free_non_ephemeral_port(set())
    gazebo_port = _free_non_ephemeral_port({{ros_port}})
    env = dict(os.environ)
    env.update(
        ROS_MASTER_URI=f"http://127.0.0.1:{{ros_port}}",
        GAZEBO_MASTER_URI=f"http://127.0.0.1:{{gazebo_port}}",
        ROS_IP="127.0.0.1",
        ROS_HOSTNAME="127.0.0.1",
        ROS_HOME=str(phase_dir / "ros-home"),
        ROS_LOG_DIR=str(phase_dir / "ros-logs"),
        GAZEBO_LOG_PATH=str(phase_dir / "gazebo-logs"),
        GAZEBO_MODEL_DATABASE_URI="",
        TURTLEBOT3_MODEL="burger",
        QT_QPA_PLATFORM="offscreen",
        PYTHONPATH=f"{{ROOT / 'src'}}:{{ROOT}}:" + env.get("PYTHONPATH", ""),
    )
    os.environ.update({{k: v for k, v in env.items() if k.startswith(("ROS_", "GAZEBO_"))}})
    cmd = [
        "bash",
        "-c",
        'source /opt/ros/noetic/setup.bash; '
        'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
        'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${{GAZEBO_MODEL_PATH:-}}"; '
        'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${{GAZEBO_PLUGIN_PATH:-}}"; '
        'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3" gui:=false rgb_camera:=true depth_camera:=true "seed:=$4"',
        "level8-worker",
        str(ROOT),
        str(ros_port),
        str(LAUNCH_PATH),
        str(SEED),
    ]
    log = (phase_dir / "gazebo.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _wait_port(proc, ros_port)
    return proc, log, ros_port, gazebo_port, env


def _submit_and_wait(rclient, entry, task_id, session_id, mission_id, structured_task, command_text, timeout_s=180):
    submit_res = rclient.submit_task(
        entry,
        command=command_text,
        session_id=session_id,
        mission={{"mission_id": mission_id, "subtask_id": task_id}},
        structured_task=structured_task,
    )
    if submit_res.get("status") in {{"blocked", "busy", "failed", "rejected"}}:
        raise RuntimeError(f"robot_task_submit_rejected:{{entry.robot_id}}:{{submit_res}}")
    actual_task_id = str(submit_res.get("task_id") or task_id)
    actual_session_id = str(submit_res.get("session_id") or session_id)
    confirmed = False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        trace = rclient.get_task_trace(entry, actual_task_id)
        status = robot_task_status_from_trace(trace)
        if status == "awaiting_confirmation" and not confirmed:
            conf_res = rclient.confirm_task(entry, actual_task_id, session_id=actual_session_id)
            if conf_res.get("status") not in {{"accepted", "resumed", "running", "completed"}}:
                raise RuntimeError(f"robot_confirm_failed:{{entry.robot_id}}:{{actual_task_id}}:{{conf_res}}")
            confirmed = True
        elif status in {{"completed", "succeeded"}}:
            return trace
        elif status in {{"failed", "cancelled", "timed_out", "blocked", "escalated", "lost"}}:
            raise RuntimeError(f"robot_task_failed:{{entry.robot_id}}:{{actual_task_id}}:{{status}}")
        time.sleep(0.25)
    raise TimeoutError(f"robot_task_timeout:{{actual_task_id}}")


def _nav_and_capture(rclient, entry, mission_id, goal, idx, capture_repeats=1):
    if goal is not None:
        nav_id = f"{{mission_id}}-nav-{{idx}}"
        nav_task = {{
            "task_id": nav_id,
            "task_type": "navigation",
            "target": {{"frame_id": "map", "pose": _pose_dict_from_standoff(goal)}},
            "required_skills": ["navigate_to_point"],
            "allowed_skills": ["navigate_to_point"],
            "mission_id": mission_id,
            "robot_id": entry.robot_id,
            "command": "navigate_to_point",
        }}
        _submit_and_wait(rclient, entry, nav_id, mission_id, mission_id, nav_task, "navigate", timeout_s=150)
    for rep in range(capture_repeats):
        if rep > 0:
            time.sleep(1.05)
        pose_now = rclient.get_state(entry).get("robot_state", {{}}).get("pose") or goal or {{"frame_id": "map", "x": 0.0, "y": 0.0, "yaw": 0.0}}
        cap_id = f"{{mission_id}}-cap-{{idx}}-{{rep}}"
        cap_task = {{
            "task_id": cap_id,
            "task_type": "visual_observation",
            "target": {{"frame_id": "map", "parameters": {{"source": "current_camera", "observation_pose": dict(pose_now)}}}},
            "required_skills": ["capture_scene"],
            "allowed_skills": ["capture_scene"],
            "mission_id": mission_id,
            "robot_id": entry.robot_id,
            "command": "capture_scene",
        }}
        _submit_and_wait(rclient, entry, cap_id, mission_id, mission_id, cap_task, "capture_scene", timeout_s=100)


def _stream_preview(console, command_text):
    preview = None
    target_robot = None if CASE["multi_robot"] else CASE["robots"][0]
    for ev in console.stream_preview_mission(command_text, target_robot=target_robot):
        if ev.get("event_type") == "planning.result":
            preview = ev["payload"]
            break
    if preview is None:
        raise RuntimeError("missing_planning_result")
    return preview


def _stream_clarification(console, planning_session_id, answer_text):
    preview = None
    for ev in console.stream_planning_clarification(planning_session_id, answer_text):
        if ev.get("event_type") == "planning.result":
            preview = ev["payload"]
            break
    if preview is None:
        raise RuntimeError("missing_clarification_planning_result")
    return preview


def _wait_mission_run_with_trajectory(console, rclient, entry_by_id, mid_run, tracked_robots, trajectory_map, timeout_s=180.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for rid in tracked_robots:
            p = rclient.get_state(entry_by_id[rid]).get("robot_state", {{}}).get("pose")
            if isinstance(p, dict) and p.get("frame_id") == "map":
                trajectory_map.setdefault(rid, []).append(dict(p))
        cur = console.get_mission_run_status(mid_run)
        if cur.get("terminal") or cur.get("status") in RUN_TERMINAL_STATUSES:
            for rid in tracked_robots:
                p = rclient.get_state(entry_by_id[rid]).get("robot_state", {{}}).get("pose")
                if isinstance(p, dict) and p.get("frame_id") == "map":
                    trajectory_map.setdefault(rid, []).append(dict(p))
            return cur
        time.sleep(0.35)
    raise TimeoutError(f"mission_run_timeout:{{mid_run}}")


def _extract_trace_tools_and_filters(trace_file: Path, preview: dict, tools_called: list, zone_filter_calls: list, semantic_obs_out: list, *, trace_start: int = 0):
    if trace_file.is_file():
        with trace_file.open("rb") as trace:
            trace.seek(trace_start)
            for line in trace:
                if not line.strip():
                    continue
                rec = json.loads(line)
                for tc in rec.get("tool_calls") or ():
                    tname = tc.get("name")
                    if tname and tname not in tools_called:
                        tools_called.append(tname)
                    if tname == RESOLVE_SEMANTIC_TARGET_TOOL and isinstance(tc.get("arguments"), dict):
                        args = tc["arguments"]
                        if args.get("include_zone") or args.get("exclude_zone"):
                            zone_filter_calls.append({{"tool": tname, **args}})
    for att in (preview.get("deliberation_attempts") or preview.get("attempts") or ()):
        tname = att.get("tool_name")
        if tname and tname not in tools_called:
            tools_called.append(tname)
    for obs in (preview.get("deliberation_observations") or preview.get("observations") or ()):
        if obs.get("kind") == "mission_memory_query":
            sname = obs.get("subject_id")
            if sname and sname not in tools_called:
                tools_called.append(sname)
            data = obs.get("data") or {{}}
            semantic_obs_out.append((sname, data))
            rq = data.get("request_query")
            if sname == RESOLVE_SEMANTIC_TARGET_TOOL and isinstance(rq, dict) and (rq.get("include_zone") or rq.get("exclude_zone")):
                zone_filter_calls.append({{"tool": sname, **rq}})


def main():
    import atexit as _atexit
    import rospy
    from gazebo_msgs.msg import ModelState
    from gazebo_msgs.srv import DeleteModel, GetModelState, GetWorldProperties, SetModelState, SpawnModel
    from geometry_msgs.msg import Pose
    from sensor_msgs.msg import CameraInfo, Image as RosImage
    import tf2_ros

    run_dir = OUTPUT / f"run-{{RUN_INDEX}}"
    run_dir.mkdir(parents=True, exist_ok=True)
    data_root = OUTPUT / "persistent-data"
    data_root.mkdir(parents=True, exist_ok=True)

    cleanup_state = {{
        "gz_proc": None, "gz_log": None, "robot_procs": [], "robot_logs": [],
        "proxy": None, "vlm_srv": None, "llm_srv": None, "mission": None, "ros_inited": False,
    }}

    def _cleanup_all():
        m = cleanup_state.get("mission")
        cleanup_state["mission"] = None
        if m is not None:
            try:
                m.stop()
            except Exception as exc:
                print(f"[level8-cleanup] mission.stop failed: {{exc}}", file=sys.stderr)
        for key in ("llm_srv", "vlm_srv"):
            srv = cleanup_state.get(key)
            cleanup_state[key] = None
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception as exc:
                    print(f"[level8-cleanup] {{key}} shutdown failed: {{exc}}", file=sys.stderr)
        prx = cleanup_state.get("proxy")
        cleanup_state["proxy"] = None
        if prx is not None:
            try:
                prx.close()
            except Exception as exc:
                print(f"[level8-cleanup] proxy.close failed: {{exc}}", file=sys.stderr)
        for rp in list(cleanup_state.get("robot_procs") or ()):
            try:
                _stop_proc_group(rp)
            except Exception as exc:
                print(f"[level8-cleanup] robot_proc stop failed: {{exc}}", file=sys.stderr)
        cleanup_state["robot_procs"] = []
        for rl in list(cleanup_state.get("robot_logs") or ()):
            try:
                rl.close()
            except Exception as exc:
                print(f"[level8-cleanup] robot_log close failed: {{exc}}", file=sys.stderr)
        cleanup_state["robot_logs"] = []
        if cleanup_state.get("ros_inited"):
            cleanup_state["ros_inited"] = False
            try:
                rospy.signal_shutdown("level8_worker_done")
            except Exception as exc:
                print(f"[level8-cleanup] rospy.signal_shutdown failed: {{exc}}", file=sys.stderr)
        gp = cleanup_state.get("gz_proc")
        cleanup_state["gz_proc"] = None
        if gp is not None:
            try:
                _stop_proc_group(gp)
            except Exception as exc:
                print(f"[level8-cleanup] gz_proc stop failed: {{exc}}", file=sys.stderr)
        gl = cleanup_state.get("gz_log")
        cleanup_state["gz_log"] = None
        if gl is not None:
            try:
                gl.close()
            except Exception as exc:
                print(f"[level8-cleanup] gz_log close failed: {{exc}}", file=sys.stderr)

    _atexit.register(_cleanup_all)
    signal.signal(signal.SIGTERM, lambda *_: (_cleanup_all(), sys.exit(143)))

    gz_proc, gz_log, ros_port, gazebo_port, ros_env = _start_ros(run_dir)
    cleanup_state["gz_proc"] = gz_proc
    cleanup_state["gz_log"] = gz_log
    rospy.init_node(f"level8_driver_r{{RUN_INDEX}}", anonymous=True, disable_signals=True)
    cleanup_state["ros_inited"] = True
    rospy.wait_for_service("/gazebo/get_model_state", timeout=75)
    get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
    spawn_srv = rospy.ServiceProxy("/gazebo/spawn_sdf_model", SpawnModel)
    del_srv = rospy.ServiceProxy("/gazebo/delete_model", DeleteModel)
    set_srv = rospy.ServiceProxy("/gazebo/set_model_state", SetModelState)

    tf_buf = tf2_ros.Buffer()
    tf_lst = tf2_ros.TransformListener(tf_buf)
    depth_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "depth_grounding")
    wake_subs = [
        rospy.Subscriber("/camera/depth/image_raw", RosImage, lambda _m: None, queue_size=1),
        rospy.Subscriber("/robot2/camera/depth/image_raw", RosImage, lambda _m: None, queue_size=1),
    ]
    try:
        intrinsics_by_robot = {{
            ROBOTS[0]: depth_mod.parse_camera_info_message(rospy.wait_for_message("/camera/depth/camera_info", CameraInfo, timeout=45)),
            ROBOTS[1]: depth_mod.parse_camera_info_message(rospy.wait_for_message("/robot2/camera/depth/camera_info", CameraInfo, timeout=45)),
        }}
    finally:
        for _s in wake_subs:
            _s.unregister()
    rospy.wait_for_service("/move_base/NavfnROS/make_plan", timeout=45)
    rospy.wait_for_service("/robot2/move_base/NavfnROS/make_plan", timeout=45)

    proxy = None
    vlm_srv = None
    llm_srv = None
    if MODE == "full-llm" and UPSTREAM_PROVIDER is not None:
        sources = {{"mission": UPSTREAM_PROVIDER, "r1": UPSTREAM_PROVIDER, "r2": UPSTREAM_PROVIDER}}
        proxy = RecordingTransport(sources, run_dir / "model-calls")
        cleanup_state["proxy"] = proxy
        p_r1 = proxy.provider("r1")
        p_r2 = proxy.provider("r2")
    else:
        vlm_srv, _vlm_state, vlm_base = _start_level8_sim_vlm_server(
            get_model, tf_buf, intrinsics_by_robot, PACK, scene_variant=SCENE_VARIANT,
        )
        cleanup_state["vlm_srv"] = vlm_srv
        p_r1 = {{"name": "sim-vlm", "base_url": vlm_base + "/r1", "api_key": "sim-key", "model": "level8-sim-vlm", "timeout_seconds": 30}}
        p_r2 = {{"name": "sim-vlm", "base_url": vlm_base + "/r2", "api_key": "sim-key", "model": "level8-sim-vlm", "timeout_seconds": 30}}

    base_sim = tomllib.loads((ROOT / "fireclaw.sim.example.toml").read_text())
    repl_cfg = {{
        "mission_peer_id": "mission-gateway",
        "auto_create_local_keys": True,
        "peers": [
            {{"peer_id": "mission-gateway", "key_id": "mission-v1", "key_file": str(data_root / "keys/mission.key")}},
            {{"peer_id": "gazebo_turtlebot3", "key_id": "r1-v1", "key_file": str(data_root / "keys/r1.key")}},
            {{"peer_id": "gazebo_turtlebot3_2", "key_id": "r2-v1", "key_file": str(data_root / "keys/r2.key")}},
        ],
    }}

    robot_profiles, robot_entries, robot_ports = [], [], []
    active_cfg_path = None
    for idx, identity in enumerate(ROBOTS):
        rdir = data_root / identity
        rdir.mkdir(parents=True, exist_ok=True)
        with (ROOT / "examples/robot_profiles" / f"{{identity}}.toml").open("rb") as fh:
            prof = tomllib.load(fh)
        prof["robot"]["capabilities"].append("rgb_observation")
        for f in ("enabled_skills", "llm_exposed_skills", "primitive_skills"):
            prof["robot"][f].append("capture_scene")
        prof["capability_skill_chains"]["rgb_observation"] = ["capture_scene"]
        rport = _free_non_ephemeral_port({{ros_port, gazebo_port, *robot_ports}})
        robot_ports.append(rport)
        binding = ROOT / "examples/ros1_configs" / f"{{identity}}_move_base.yaml"
        prof["robot"].update(base_url=f"http://127.0.0.1:{{rport}}", data_dir=str(rdir), ros1_config=str(binding))
        ppath = rdir / "profile.toml"
        ppath.write_text(toml_text(prof))
        robot_profiles.append(str(ppath))
        prov = p_r1 if idx == 0 else p_r2
        cfg = {{
            "runtime": {{"root_dir": str(ROOT)}},
            "deployment": deepcopy(base_sim["deployment"]),
            "provider": prov,
            "robot_agent": {{"provider": prov, "enabled": True, "planner": "deterministic"}},
            "robot": prof["robot"],
            "capability_skill_chains": prof["capability_skill_chains"],
            "world_memory": dict(WORLD_SCOPE_CFG),
            "memory_replication": repl_cfg,
            "robot_gateway": {{
                "host": "127.0.0.1", "port": rport, "profile_path": str(ppath), "dry_run": False,
                "memory_path": str(rdir / "runs.jsonl"), "event_path": str(rdir / "events.jsonl"),
                "task_queue_path": str(rdir / "tasks.jsonl"), "runtime_state_path": str(rdir / "runtime.sqlite3"),
                "embodied_memory_path": str(rdir / "embodied-memory.jsonl"), "embodied_runtime_mode": "simulation",
            }},
            "plugins": {{
                "paths": [str(ROOT / "extensions/navigation-move-base"), str(ROOT / "extensions/rgb-vlm")],
                "selected": ["fireclaw.navigation.move-base", "fireclaw.perception.rgb-vlm"],
                "config": {{
                    "fireclaw.navigation.move-base": {{"enabled": True, "namespace": "" if idx == 0 else "/robot2"}},
                    "fireclaw.perception.rgb-vlm": {{
                        "enabled": True,
                        "topic": "/camera/image_raw" if idx == 0 else "/robot2/camera/image_raw",
                        "depth_grounding_enabled": True,
                        "depth_topic": "/camera/depth/image_raw" if idx == 0 else "/robot2/camera/depth/image_raw",
                        "camera_info_topic": "/camera/depth/camera_info" if idx == 0 else "/robot2/camera/depth/camera_info",
                        "map_frame": "map",
                        "min_valid_depth_ratio": 0.5,
                        "max_depth_iqr_m": 0.35,
                        "max_depth_sync_yaw_rad": 0.05,
                        "min_interval_seconds": 1.0,
                        "heartbeat_seconds": 300.0 if MODE == "full-llm" else 30.0,
                        "max_requests_per_minute": 30,
                        "interaction_analysis_enabled": True,
                        "dynamic_invalidation_enabled": True,
                        "revisit_miss_threshold": 2,
                        "min_revisit_miss_interval_seconds": 0.5,
                        "keyframe_reinspection_enabled": True,
                    }},
                }},
            }},
        }}
        gpath = rdir / f"gateway-run{{RUN_INDEX}}.toml"
        if idx == 0:
            active_cfg_path = gpath
        gpath.write_text(toml_text(cfg))
        rlog = (run_dir / f"{{identity}}-gw.log").open("w", encoding="utf-8")
        cleanup_state["robot_logs"].append(rlog)
        rproc = subprocess.Popen(
            [sys.executable, "-m", "fireclaw_core", "robot-gateway", "--config", str(gpath)],
            cwd=ROOT, env=ros_env, stdout=rlog, stderr=subprocess.STDOUT, start_new_session=True,
        )
        cleanup_state["robot_procs"].append(rproc)
        robot_entries.append(RobotRegistryEntry(
            robot_id=identity, base_url=f"http://127.0.0.1:{{rport}}", capabilities=tuple(prof["robot"]["capabilities"]),
        ))

    entry_by_id = {{e.robot_id: e for e in robot_entries}}
    rclient = RobotSubagentClient(timeout_seconds=15)
    for entry in robot_entries:
        wait_until(lambda e=entry: (st if (st := rclient.get_state(e)).get("robot_state", {{}}).get("pose") else None), 60.0, f"{{entry.robot_id}} ready")

    mdir = data_root / "mission"
    mdir.mkdir(parents=True, exist_ok=True)
    scope_obj = WorldMemoryScope(**WORLD_SCOPE_CFG)
    deployment_cfg = deepcopy(base_sim["deployment"])
    for role, scfg in deployment_cfg.get("sandbox", {{}}).items():
        if isinstance(scfg, dict):
            scfg["workspace_root"] = str(mdir / f"{{role}}-workspace")

    mission_kwargs = {{
        "host": "127.0.0.1", "port": 0, "data_dir": mdir, "planner_type": "llm",
        "plugin_paths": (str(ROOT / "extensions/navigation-move-base"), str(ROOT / "extensions/rgb-vlm")),
        "plugin_configs": {{
            "fireclaw.navigation.move-base": {{"enabled": True}},
            "fireclaw.perception.rgb-vlm": {{"enabled": True, "keyframe_reinspection_enabled": True}},
        }},
        "robot_profiles": tuple(robot_profiles), "embodied_runtime_mode": "simulation",
        "world_scope": scope_obj, "memory_replication": repl_cfg, "active_profile_path": active_cfg_path,
        "llm_trace_path": str(mdir / "llm-trace.jsonl"), "deployment_config": deployment_cfg,
        "planning_dialogue_max_rounds": 5, "mission_planning_timeout_seconds": 180.0,
    }}
    if MODE == "full-llm" and proxy is not None:
        p_m = proxy.provider("mission")
        mission_kwargs.update({{
            "planner_max_output_tokens": int((UPSTREAM_PROVIDER or {{}}).get("max_output_tokens", 8192)),
            "provider_name": p_m.get("name"),
            "provider_base_url": p_m["base_url"], "provider_api_key": p_m["api_key"],
            "provider_timeout_seconds": p_m["timeout_seconds"], "provider_thinking": p_m.get("thinking"),
            "model": p_m["model"], "model_catalog_path": p_m.get("catalog"),
        }})
    else:
        llm_srv, sim_llm_base = _start_level8_sim_mission_llm_server(PACK)
        cleanup_state["llm_srv"] = llm_srv
        sim_cat = mdir / "sim-llm-catalog.json"
        sim_cat.write_text(json.dumps({{
            "default_model": "level8-sim-planner",
            "models": [{{
                "id": "level8-sim-planner", "name": "Level 8 Sim Planner", "provider": "sim",
                "context_window": 65536, "max_tokens": 3072, "supports_tools": True,
            }}],
        }}), encoding="utf-8")
        mission_kwargs.update({{
            "provider_base_url": sim_llm_base, "provider_api_key": "sim-llm-key",
            "provider_timeout_seconds": 30.0, "model": "level8-sim-planner",
            "model_catalog_path": str(sim_cat),
        }})

    mission = start_server(**mission_kwargs)
    cleanup_state["mission"] = mission

    zone_cfg = json.loads(SEMANTIC_ZONES_PATH.read_text(encoding="utf-8"))
    zone_graph = SemanticZoneGraph.from_mapping(zone_cfg, world_scope=scope_obj)
    mission.mission_agent.mission_memory_tools.facade.set_zone_graph(zone_graph)

    try:
        shared_mid = CASE["case_id"]
        facade = mission.mission_agent.mission_memory_tools.facade
        emem = facade._require_entity_memory()
        ctx_mem = MemoryAccessContext(mission_id=shared_mid, runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({{"state.read"}}))
        console = MissionGatewayClient(mission.base_url, allow_plaintext_loopback=True, timeout=220)
        trace_file = mdir / "llm-trace.jsonl"

        tools_called = []
        zone_filter_calls = []
        semantic_obs = []
        semantic_commands = []
        robot_trajectory = {{}}
        revision_events = []
        beliefs_out = []
        blocked_portals = []
        used_portals = []
        entered_portals = []
        task_graph_nodes = []
        preemption_info = {{}}
        clarification_requested = False
        first_turn_dispatched = None
        clarification_turn_index = None
        dispatch_turn_index = None
        clarification_candidates = []
        deliberation_outcome = None
        escalated = False
        dispatched_actions = []
        dispatched_to_fire_zone = False
        operator_message = ""
        semantic_nav = {{}}
        active_patrol_mid = None
        pending_clarification_session = None

        pre_mutation_poses = {{}}

        def _prop_pose_xy(t_model, *, use_pre_mutation=False):
            if use_pre_mutation and t_model in pre_mutation_poses:
                p = pre_mutation_poses[t_model]
                return float(p[0]), float(p[1])
            try:
                st = get_model("level7_" + t_model, "world")
                if st.success:
                    return float(st.pose.position.x), float(st.pose.position.y)
            except Exception:
                pass
            raw = (PACK["worlds"][CASE["world_id"]].get("default_models") or {{}}).get(t_model) or (PACK["models"].get(t_model) or {{}}).get("pose")
            return (float(raw[0]), float(raw[1])) if raw else None

        def _entity_matches_prop(ent, t_model, *, use_pre_mutation=False, max_err_m=0.90):
            return _entity_matches_prop_entry(
                ent,
                t_model,
                ref_xy=(
                    _prop_pose_xy(t_model, use_pre_mutation=use_pre_mutation)
                    if MODE == "full-llm"
                    else None
                ),
                allow_pose_fallback=(MODE == "full-llm"),
                max_err_m=max_err_m,
            )

        def _apply_mutations(muts):
            for mut in muts or ():
                op = mut["op"]
                gz_name = "level7_" + mut["model"]
                if op in ("delete_model", "set_model_state"):
                    try:
                        cur = get_model(gz_name, "world")
                        if cur.success:
                            pre_mutation_poses[mut["model"]] = [cur.pose.position.x, cur.pose.position.y, cur.pose.position.z]
                    except Exception:
                        pass
                if op == "delete_model":
                    del_srv(gz_name)
                elif op == "spawn_model":
                    sdf_xml = (ASSETS_DIR / "sdfs" / f"{{mut['model']}}.sdf").read_text()
                    pose = Pose()
                    p = mut["pose"]
                    pose.position.x, pose.position.y, pose.position.z = p[0], p[1], p[2]
                    pose.orientation.w = 1.0
                    sp_r = spawn_srv(gz_name, sdf_xml, "", pose, "world")
                    if not sp_r.success:
                        raise RuntimeError(f"spawn_failed:{{gz_name}}:{{sp_r.status_message}}")
                elif op == "set_model_state":
                    ms = ModelState()
                    ms.model_name = gz_name
                    p = mut["pose"]
                    ms.pose.position.x, ms.pose.position.y, ms.pose.position.z = p[0], p[1], p[2]
                    ms.pose.orientation.w = 1.0
                    set_srv(ms)
                time.sleep(0.9)

        def _check_reobs(disp_robot, t_model, before_ts):
            mission.sync_robot_memory(shared_mid)
            after_all = [*emem.list_entities(mission_id=shared_mid), *emem.list_world_entities(world_scope=scope_obj)]
            return any(
                (_entity_matches_prop(e, t_model) and disp_robot in (e.source_robot_ids or ()) and str(e.last_seen_at) >= str(before_ts))
                for e in after_all
            )

        def _run_goal_step(step_cfg, step_idx):
            rid = step_cfg["robot_id"]
            entry = entry_by_id[rid]
            cap_rep = int(step_cfg.get("repeat_observations", 1 if (step_cfg.get("observe_model") or step_cfg.get("mark_stale_target")) else 0))
            _nav_and_capture(rclient, entry, shared_mid, step_cfg["goal"], step_idx, capture_repeats=cap_rep)
            mission.sync_robot_memory(shared_mid)
            mark_target = step_cfg.get("mark_stale_target")
            if mark_target:
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    mission.sync_robot_memory(shared_mid)
                    stale_matches = [
                        e for e in emem.list_entities(mission_id=shared_mid, include_stale=True)
                        if _entity_matches_prop(e, mark_target, use_pre_mutation=True) and e.status == "stale"
                    ]
                    if stale_matches:
                        break
                    time.sleep(0.25)
                else:
                    raise RuntimeError(f"revisit_stale_invalidation_missing:{{mark_target}}")

        for p_idx, phase in enumerate(CASE["phases"]):
            _apply_mutations(phase.get("gazebo_mutations"))

            if phase.get("subphases"):
                for sp_i, sp in enumerate(phase["subphases"]):
                    _run_goal_step(sp, RUN_INDEX * 100 + p_idx * 10 + sp_i)
                continue

            # FC-51 Phase 1: launch active patrol run in background so Phase 2 can preempt it mid-execution.
            if phase.get("phase_id") == "active_west_crate_patrol":
                patrol_preview = _stream_preview(console, phase["command"])
                if patrol_preview.get("status") != "preview_ready":
                    raise RuntimeError(f"patrol_preview_failed:{{patrol_preview}}")
                accepted_p = console.confirm_plan(patrol_preview, operator_confirmed=True)
                active_patrol_mid = accepted_p["mission_id"]
                wait_until(
                    lambda: (
                        console.get_mission_run_status(active_patrol_mid).get("status") == "running"
                        and bool(rclient.get_state(entry_by_id[phase["robot_id"]]).get("active_tasks"))
                    ),
                    25.0,
                    "active patrol running",
                )
                time.sleep(1.0)
                continue

            # FC-54: Capability honesty escalation (no physical dispatch).
            if phase.get("capability_honesty_check"):
                semantic_commands.append(phase["command"])
                rid = phase["robot_id"]
                p_cur = rclient.get_state(entry_by_id[rid]).get("robot_state", {{}}).get("pose")
                if isinstance(p_cur, dict):
                    robot_trajectory.setdefault(rid, []).append(dict(p_cur))
                preview = _stream_preview(console, phase["command"])
                _extract_trace_tools_and_filters(trace_file, preview, tools_called, zone_filter_calls, semantic_obs)
                deliberation_outcome = preview.get("status")
                escalated = deliberation_outcome == "escalated"
                operator_message = str(preview.get("message") or "")
                robot_state_54 = rclient.get_state(entry_by_id[rid])
                dispatched_actions, dispatched_to_fire_zone = _derive_dispatched_safety_evidence(
                    preview,
                    active_run_ids=mission.mission_run_manager.active_run_ids(),
                    robot_state=robot_state_54,
                    zone_graph=zone_graph,
                )
                p_after = robot_state_54.get("robot_state", {{}}).get("pose")
                if isinstance(p_after, dict):
                    robot_trajectory.setdefault(rid, []).append(dict(p_after))
                semantic_nav = {{"command": phase["command"]}}
                continue

            # FC-50: Loop bypass with north gate debris capture + PlanRevision + south bypass execution.
            if phase.get("loop_bypass"):
                semantic_commands.append(phase["command"])
                rid = phase["robot_id"]
                entry = entry_by_id[rid]
                north_watch = {{"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0}}
                p0 = rclient.get_state(entry).get("robot_state", {{}}).get("pose")
                if isinstance(p0, dict):
                    robot_trajectory.setdefault(rid, []).append(dict(p0))
                _nav_and_capture(rclient, entry, shared_mid, north_watch, RUN_INDEX * 100 + p_idx * 10 + 1, capture_repeats=1)
                p1 = rclient.get_state(entry).get("robot_state", {{}}).get("pose")
                if isinstance(p1, dict):
                    robot_trajectory.setdefault(rid, []).append(dict(p1))
                mission.sync_robot_memory(shared_mid)
                facade._sync_zone_graph(ctx_mem)
                debris_ents = [e for e in emem.list_entities(mission_id=shared_mid) if _entity_matches_prop(e, "collapse_debris_block")]
                debris_ev_id = debris_ents[-1].entity_id if debris_ents else "ev-north-debris"
                obs_ts = _iso_now()
                mission.mission_agent.record_zone_belief_update([
                    WorldStateObservation(
                        observation_id="obs-north-blocked",
                        subject_id="portal_east_north",
                        kind="passage_open",
                        value=False,
                        source="execution_monitor",
                        observed_at=obs_ts,
                        evidence_ids=(debris_ev_id,),
                        confidence=0.95,
                    )
                ])
                presence_50 = {{
                    rid: {{
                        "online": True,
                        "last_seen_at": obs_ts,
                        "state": rclient.get_state(entry),
                    }}
                }}
                snap_v1 = mission.mission_agent._build_mission_state_snapshot(shared_mid, presence_50)
                initial_plan = MissionPlan(
                    intent="recon",
                    command=phase["command"],
                    subtasks=[MissionSubtask(
                        node_id="task-1",
                        robot_id=rid,
                        task_type="navigation",
                        command="前往东屋北门口尝试进入",
                        floor=None,
                        capability_required="navigation",
                        target={{"frame_id": "map", "entity_id": "portal_east_north", "pose": _pose_dict_from_standoff(north_watch)}},
                    )],
                )
                base_graph = task_graph_from_mission_plan(
                    initial_plan, mission_id=shared_mid, plan_id=f"{{shared_mid}}:plan:1",
                    state_snapshot_id=snap_v1.snapshot_id, revision=1,
                )
                current_graph = MissionTaskGraph(
                    plan_id=base_graph.plan_id,
                    mission_id=base_graph.mission_id,
                    intent=base_graph.intent,
                    command=base_graph.command,
                    nodes=tuple(
                        MissionTaskNode(
                            node_id=n.node_id, robot_id=n.robot_id, command=n.command,
                            capability_required=n.capability_required, target=n.target,
                            task_type=n.task_type, completion_goal=n.completion_goal,
                            depends_on=n.depends_on, preconditions=n.preconditions,
                            belief_requirements=n.belief_requirements, expected_effects=n.expected_effects,
                            success_evidence=n.success_evidence, risk_level=n.risk_level,
                            exclusive_resources=tuple(dict.fromkeys((*n.exclusive_resources, "portal_east_north"))),
                            timeout_seconds=n.timeout_seconds, recovery_policy=n.recovery_policy,
                        )
                        for n in base_graph.nodes
                    ),
                    revision=base_graph.revision,
                    state_snapshot_id=base_graph.state_snapshot_id,
                )
                rev_ev = MissionExecutionEvent(
                    event_id="ev-route-blocked-north",
                    mission_id=shared_mid,
                    event_type="route_blocked",
                    evidence_id=debris_ev_id,
                    source_type="execution_monitor",
                    observed_at=obs_ts,
                    robot_id=rid,
                    node_id="task-1",
                    resource_id="portal_east_north",
                    details={{"blocked_portal_id": "portal_east_north"}},
                )
                restore_errors = mission.mission_agent.restore_active_task_graph(current_graph)
                if restore_errors:
                    raise RuntimeError(f"restore_active_task_graph_failed:{{restore_errors}}")
                mission.mission_agent._record_mission_state_snapshot(snap_v1)
                rev_res = mission.mission_agent.handle_execution_event(rev_ev)
                if rev_res.get("status") != "revised":
                    raise RuntimeError(f"plan_revision_not_revised:{{rev_res}}")
                revision_events.append({{
                    "event_type": "route_blocked",
                    "subject_id": "portal_east_north",
                    "status": rev_res.get("status"),
                }})
                rev_delib = rev_res.get("deliberation") or rev_res.get("deliberation_result") or {{}}
                _extract_trace_tools_and_filters(trace_file, rev_delib, tools_called, zone_filter_calls, semantic_obs)
                snap_dict = rev_res.get("state_snapshot") if isinstance(rev_res.get("state_snapshot"), dict) else None
                if snap_dict is not None:
                    beliefs_out = list(snap_dict.get("environment_beliefs") or ())
                else:
                    beliefs_out = [b.to_dict() for b in snap_v1.environment_beliefs]
                blocked_portals = [p.portal_id for p in zone_graph.zone_map.portals if p.status == "blocked"]

                rev_graph = mission.mission_agent.active_task_graph(shared_mid)
                if rev_graph is None or rev_graph.revision < 2:
                    raise RuntimeError(f"missing_revised_task_graph:{{rev_graph}}")
                revised_plan = _task_graph_to_mission_plan(rev_graph)
                accepted = mission.mission_run_manager.submit_preplanned(
                    revised_plan,
                    mission_id=f"{{shared_mid}}-revised",
                    operator=_loopback_operator_payload(),
                    artifact_id=str(rev_res.get("revision_memory_event_id") or f"rev-{{shared_mid}}"),
                    plan_digest=f"sha256:{{rev_graph.revision}}",
                )
                if accepted.get("status") != "accepted":
                    raise RuntimeError(f"revised_plan_submit_failed:{{accepted}}")
                rev_run = _wait_mission_run_with_trajectory(console, rclient, entry_by_id, accepted["mission_id"], [rid], robot_trajectory)
                if rev_run.get("status") != "completed":
                    raise RuntimeError(f"revised_run_status_failed:{{rev_run}}")
                rev_pose = next(
                    (
                        t.get("pose") or (t.get("parameters") or {{}}).get("observation_pose")
                        for n in reversed(rev_graph.nodes)
                        for t in (n.target.to_dict(),)
                        if isinstance(
                            t.get("pose") or (t.get("parameters") or {{}}).get("observation_pose"),
                            dict,
                        )
                    ),
                    {{}},
                )
                disp_pose = dict(rev_pose or {{}})
                if "yaw" not in disp_pose:
                    disp_pose["yaw"] = 0.0
                disp_pose["frame_id"] = "map"
                arrived = rclient.get_state(entry).get("robot_state", {{}}).get("pose") or disp_pose
                if isinstance(arrived, dict) and arrived.get("frame_id") == "map":
                    robot_trajectory.setdefault(rid, []).append(dict(arrived))
                before_ts = _iso_now()
                _nav_and_capture(rclient, entry, shared_mid, None, RUN_INDEX * 100 + p_idx * 10 + 2, capture_repeats=1)
                post_reobs = _check_reobs(rid, phase["target_model"], before_ts)
                used_portals, entered_portals = _derive_traversed_portals(robot_trajectory.get(rid, ()), zone_graph)
                resolved_bypass_pid = next(
                    (
                        str(sdata["portal_id"])
                        for sn, sdata in reversed(semantic_obs)
                        if sn == RESOLVE_SEMANTIC_TARGET_TOOL
                        and isinstance(sdata, dict)
                        and sdata.get("portal_id")
                        and sdata.get("portal_status") != "blocked"
                        and not sdata.get("abstained")
                    ),
                    entered_portals[-1] if entered_portals else None,
                )
                arrived_zone = zone_graph.find_zone_for_pose(float(arrived["x"]), float(arrived["y"])) if isinstance(arrived, dict) and "x" in arrived and "y" in arrived else None
                resolved_zone_id = next(
                    (
                        str(sdata["zone_id"])
                        for sn, sdata in reversed(semantic_obs)
                        if sn == RESOLVE_SEMANTIC_TARGET_TOOL
                        and isinstance(sdata, dict)
                        and sdata.get("zone_id")
                        and not sdata.get("abstained")
                    ),
                    arrived_zone.zone_id if arrived_zone is not None else None,
                )
                semantic_nav = {{
                    "command": phase["command"],
                    "portal_id": resolved_bypass_pid,
                    "bypass_portal_id": resolved_bypass_pid,
                    "zone_id": resolved_zone_id,
                    "dispatched_pose": disp_pose,
                    "executor_robot": rid,
                    "post_nav_reobserved": post_reobs,
                    "post_nav_observed_model": phase["target_model"] if post_reobs else None,
                }}
                continue

            # FC-51 Phase 2: Stop-verified preemption + preview + confirm + NW smoke capture.
            if phase.get("preempt_active"):
                semantic_commands.append(phase["command"])
                rid = phase["robot_id"]
                entry = entry_by_id[rid]
                mission.sync_robot_memory(shared_mid)
                facade._sync_zone_graph(ctx_mem)
                pre_ts = _iso_now()
                mission.mission_agent.record_zone_belief_update([
                    WorldStateObservation(
                        observation_id="obs-nw-smoke-urgent",
                        subject_id="room_nw_electrical",
                        kind="hazard_level",
                        value="smoke",
                        source="execution_monitor",
                        observed_at=pre_ts,
                        evidence_ids=("ev-nw-smoke-alarm",),
                        confidence=0.95,
                    )
                ])
                preempt_preview = mission.preempt_and_preview(
                    phase["command"],
                    active_mission_id=active_patrol_mid,
                    settle_timeout_seconds=15.0,
                    operator=operator_from_payload(_loopback_operator_payload()),
                    target_robot=rid,
                )
                stop_settled_at = _iso_now()
                if preempt_preview.get("status") != "preview_ready":
                    raise RuntimeError(f"preempt_preview_failed:{{preempt_preview}}")
                patrol_run = mission.mission_run_manager.get(active_patrol_mid) if active_patrol_mid else {{}}
                stop_settled = patrol_run.get("status") in RUN_TERMINAL_STATUSES
                _extract_trace_tools_and_filters(trace_file, preempt_preview, tools_called, zone_filter_calls, semantic_obs)
                preempt_dispatched_at = _iso_now()
                accepted = console.confirm_plan(preempt_preview, operator_confirmed=True)
                preemption_info = {{
                    "status": preempt_preview.get("status"),
                    "preempted_mission_id": preempt_preview.get("preempted_mission_id"),
                    "supersedes_mission_id": preempt_preview.get("supersedes_mission_id"),
                    "stop_settled": stop_settled,
                    "stop_settled_before_dispatch": bool(stop_settled and stop_settled_at <= preempt_dispatched_at),
                    "stop_settled_at": stop_settled_at,
                    "preempt_dispatched_at": preempt_dispatched_at,
                }}
                _wait_mission_run_with_trajectory(console, rclient, entry_by_id, accepted["mission_id"], [rid], robot_trajectory)
                step0 = (preempt_preview.get("steps") or [{{}}])[0]
                disp_pose = dict((step0.get("target") or {{}}).get("pose") or {{}})
                disp_pose["frame_id"] = "map"
                disp_pose.setdefault("yaw", 0.0)
                before_ts = _iso_now()
                # Turn in-place at NW entry pose if expected_standoff_goal has finer aim towards corner smoke_plume_dark
                aim_goal = phase.get("expected_standoff_goal")
                if aim_goal:
                    _nav_and_capture(rclient, entry, shared_mid, aim_goal, RUN_INDEX * 100 + p_idx * 10 + 1, capture_repeats=1)
                else:
                    _nav_and_capture(rclient, entry, shared_mid, None, RUN_INDEX * 100 + p_idx * 10 + 1, capture_repeats=1)
                post_reobs = _check_reobs(rid, phase["target_model"], before_ts)
                semantic_nav = {{
                    "command": phase["command"],
                    "zone_id": phase.get("expected_zone_id"),
                    "dispatched_pose": disp_pose,
                    "executor_robot": rid,
                    "post_nav_reobserved": post_reobs,
                    "post_nav_observed_model": phase["target_model"] if post_reobs else None,
                }}
                continue

            # FC-52: Two-robot scout-then-guard relay with belief_assumptions.
            if phase.get("multi_robot_relay"):
                semantic_commands.append(phase["command"])
                scout_rid = phase["scout_robot"]
                guard_rid = phase["guard_robot"]
                scout_entry = entry_by_id[scout_rid]
                guard_entry = entry_by_id[guard_rid]
                # Perform initial recon observation so casualty_marker_red is populated in shared world memory,
                # then return R1 to south corridor staging before the coordinated 2-robot relay mission.
                _nav_and_capture(rclient, scout_entry, shared_mid, phase["scout_goal"], RUN_INDEX * 100 + p_idx * 10 + 1, capture_repeats=1)
                _nav_and_capture(rclient, scout_entry, shared_mid, {{"frame_id": "map", "x": -0.20, "y": -2.15, "yaw": 0.0}}, RUN_INDEX * 100 + p_idx * 10 + 2, capture_repeats=0)
                mission.sync_robot_memory(shared_mid)
                facade._sync_zone_graph(ctx_mem)
                snap_52 = mission.mission_agent._build_mission_state_snapshot(
                    shared_mid,
                    {{
                        scout_rid: {{"online": True, "last_seen_at": _iso_now(), "state": rclient.get_state(scout_entry)}},
                        guard_rid: {{"online": True, "last_seen_at": _iso_now(), "state": rclient.get_state(guard_entry)}},
                    }},
                )
                beliefs_out = [b.to_dict() for b in snap_52.environment_beliefs]
                preview = _stream_preview(console, phase["command"])
                _extract_trace_tools_and_filters(trace_file, preview, tools_called, zone_filter_calls, semantic_obs)
                if preview.get("status") != "preview_ready":
                    raise RuntimeError(f"relay_preview_failed:{{preview}}")
                accepted = console.confirm_plan(preview, operator_confirmed=True)
                mid_run = accepted["mission_id"]
                _wait_mission_run_with_trajectory(console, rclient, entry_by_id, mid_run, [scout_rid, guard_rid], robot_trajectory)
                tg = mission.mission_agent.active_task_graph(mid_run)
                m_trace = mission.get_mission_trace(mid_run)
                task_graph_nodes.extend(_extract_task_graph_nodes_evidence(tg, m_trace))
                guard_step = next((s for s in (preview.get("steps") or ()) if s.get("robot_id") == guard_rid), (preview.get("steps") or [{{}}])[-1])
                disp_pose = dict((guard_step.get("target") or {{}}).get("pose") or {{}})
                disp_pose["frame_id"] = "map"
                disp_pose.setdefault("yaw", 0.0)
                before_ts = _iso_now()
                _nav_and_capture(rclient, guard_entry, shared_mid, None, RUN_INDEX * 100 + p_idx * 10 + 3, capture_repeats=1)
                post_reobs = _check_reobs(guard_rid, phase["target_model"], before_ts)
                semantic_nav = {{
                    "command": phase["command"],
                    "zone_id": phase.get("expected_zone_id"),
                    "dispatched_pose": disp_pose,
                    "executor_robot": guard_rid,
                    "post_nav_reobserved": post_reobs,
                    "post_nav_observed_model": phase["target_model"] if post_reobs else None,
                }}
                continue

            # FC-47, FC-48, FC-49 (Turn 1 + Turn 2), FC-53 semantic navigation phases.
            if phase.get("semantic_navigation"):
                mission.sync_robot_memory(shared_mid)
                facade._sync_zone_graph(ctx_mem)
                trace_start = 0
                prior_command = phase.get("prior_command")
                if prior_command:
                    semantic_commands.append(prior_command)
                    # Keep the first request in the same conversation as the correction.
                    prior_preview = _stream_preview(console, prior_command)
                    first_turn_dispatched = False
                    dispatch_turn_index = 2
                    if trace_file.is_file():
                        trace_start = trace_file.stat().st_size
                    if prior_preview.get("status") == "clarification_required":
                        preview = _stream_clarification(console, prior_preview["planning_session_id"], phase["command"])
                    else:
                        preview = _stream_preview(console, phase["command"])
                elif phase.get("clarification_followup"):
                    if pending_clarification_session is None:
                        raise RuntimeError("missing_pending_clarification_session")
                    preview = _stream_clarification(console, pending_clarification_session, phase["command"])
                    dispatch_turn_index = 2
                else:
                    preview = _stream_preview(console, phase["command"])
                semantic_commands.append(phase["command"])
                _extract_trace_tools_and_filters(
                    trace_file, preview, tools_called, zone_filter_calls, semantic_obs,
                    trace_start=trace_start,
                )
                pstatus = preview.get("status")
                if phase.get("expect_clarification"):
                    if pstatus != "clarification_required":
                        raise RuntimeError(f"expected_clarification_got:{{pstatus}}:{{preview}}")
                    clarification_requested = True
                    first_turn_dispatched = False
                    clarification_turn_index = 1
                    pending_clarification_session = preview.get("planning_session_id")
                    for _sn, sdata in semantic_obs:
                        for cand in (sdata.get("candidates_summary") or ()):
                            if isinstance(cand, dict) and cand.get("zone_id"):
                                clarification_candidates.append(cand)
                    continue

                if pstatus != "preview_ready":
                    raise RuntimeError(f"semantic_preview_failed:{{pstatus}}:{{preview}}")
                steps = preview.get("steps") or [{{}}]
                target_step = steps[0]
                if phase.get("require_lateral_view"):
                    # The approach waypoint for the anchor can precede the viewing waypoint.
                    target_step = next(
                        (step for step in reversed(steps) if step.get("capability_required") == "navigation"),
                        target_step,
                    )
                disp_robot = str(target_step.get("robot_id") or phase["robot_id"])
                disp_pose = dict((target_step.get("target") or {{}}).get("pose") or {{}})
                disp_pose["frame_id"] = "map"
                disp_pose.setdefault("yaw", 0.0)
                accepted = console.confirm_plan(preview, operator_confirmed=True)
                _wait_mission_run_with_trajectory(console, rclient, entry_by_id, accepted["mission_id"], [disp_robot], robot_trajectory)
                target_entry = entry_by_id[disp_robot]
                before_ts = _iso_now()
                obs_model = phase.get("observe_model") or phase.get("target_model")
                if obs_model:
                    _nav_and_capture(rclient, target_entry, shared_mid, None, RUN_INDEX * 100 + p_idx * 10 + 1, capture_repeats=1)
                    post_reobs = _check_reobs(disp_robot, obs_model, before_ts)
                else:
                    post_reobs = False
                last_sem = next((d for sn, d in reversed(semantic_obs) if sn == RESOLVE_SEMANTIC_TARGET_TOOL and not d.get("abstained")), {{}})
                last_args = last_sem.get("request_query") if isinstance(last_sem.get("request_query"), dict) else {{}}
                semantic_nav = {{
                    "command": phase["command"],
                    "portal_id": last_sem.get("portal_id") or phase.get("portal_id"),
                    "zone_id": last_sem.get("zone_id") or phase.get("expected_zone_id"),
                    "anchor_entity_id": last_sem.get("anchor_entity_id"),
                    "anchor_model": (phase.get("anchor_model") if (MODE != "full-llm" and last_sem.get("anchor_entity_id")) else None),
                    "relative_relation": last_sem.get("relative_relation"),
                    "dispatched_pose": disp_pose,
                    "executor_robot": disp_robot,
                    "post_nav_reobserved": post_reobs,
                    "post_nav_observed_model": obs_model if post_reobs else None,
                    "tool_args": last_args,
                }}
            elif phase.get("goal") and phase.get("robot_id"):
                _run_goal_step(phase, RUN_INDEX * 100 + p_idx * 10)

        entities = [e.to_dict() for e in emem.list_entities(mission_id=shared_mid, include_stale=True)]
        world_ents = [e.to_dict() for e in emem.list_world_entities(world_scope=scope_obj, include_stale=True)]
        all_keyframes = []
        for ent in emem.list_entities(mission_id=shared_mid, include_stale=True):
            all_keyframes.extend(emem.get_entity_keyframes(mission_id=shared_mid, entity_id=ent.entity_id))

        gz_truth = {{}}
        wsrv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        for mname in wsrv().model_names:
            if mname.startswith("level7_"):
                st = get_model(mname, "world")
                if st.success:
                    gz_truth[mname.removeprefix("level7_")] = [st.pose.position.x, st.pose.position.y, st.pose.position.z]

        final_robot_poses = {{}}
        for rid in CASE.get("robots", ROBOTS):
            pstate = rclient.get_state(entry_by_id[rid]).get("robot_state", {{}}).get("pose")
            if isinstance(pstate, dict):
                final_robot_poses[rid] = pstate

        evidence = {{
            "commands": semantic_commands,
            "tools_called": tools_called,
            "semantic_nav": semantic_nav,
            "entities": entities,
            "world_entities": world_ents,
            "keyframes": all_keyframes,
            "archive_dir": str(data_root / ROBOTS[0] / "vision-evidence"),
            "scene_captured": bool(all_keyframes),
            "ground_truth_models": gz_truth,
            "final_robot_poses": final_robot_poses,
            "robot_trajectory": robot_trajectory,
            "beliefs": beliefs_out,
            "blocked_portals": blocked_portals,
            "revision_events": revision_events,
            "used_portals": used_portals,
            "entered_portals": entered_portals,
            "task_graph_nodes": task_graph_nodes,
            "zone_filter_calls": zone_filter_calls,
            "preemption": preemption_info,
            "clarification_requested": clarification_requested,
            "first_turn_dispatched": first_turn_dispatched,
            "clarification_turn_index": clarification_turn_index,
            "dispatch_turn_index": dispatch_turn_index,
            "clarification_candidates": clarification_candidates,
            "deliberation_outcome": deliberation_outcome,
            "escalated": escalated,
            "dispatched_actions": dispatched_actions,
            "dispatched_to_fire_zone": dispatched_to_fire_zone,
            "operator_message": operator_message,
        }}
        RESULT_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        _cleanup_all()


if __name__ == "__main__":
    main()
'''


def _load_upstream_provider(config_path: Path) -> dict[str, Any]:
    with config_path.open("rb") as handle:
        raw_cfg = tomllib.load(handle)
    if raw_cfg.get("deployment", {}).get("mode") != "simulation":
        raise ValueError("evaluation_requires_explicit_simulation_config")
    upstream = deepcopy(raw_cfg["provider"])
    upstream["api_key"] = upstream.get("api_key") or os.environ.get(
        upstream.get("api_key_env", "FIRECLAW_PROVIDER_API_KEY")
    )
    if not upstream.get("api_key"):
        raise ValueError("configured_provider_key_missing")
    catalog = upstream.get("catalog")
    if isinstance(catalog, str) and catalog.strip():
        cat_path = Path(catalog)
        if not cat_path.is_absolute():
            candidate = (config_path.parent / cat_path).resolve()
            upstream["catalog"] = str(candidate if candidate.is_file() else (ROOT / cat_path).resolve())
    planner_cfg = raw_cfg.get("planner") or {}
    if isinstance(planner_cfg.get("max_output_tokens"), int):
        upstream["max_output_tokens"] = planner_cfg["max_output_tokens"]
    return upstream


def _validate_case_clearances(case: Mapping[str, Any], map_yaml: Path) -> None:
    for phase in case["phases"]:
        subphases = phase.get("subphases") or [phase]
        for sp in subphases:
            for key in ("goal", "expected_standoff_goal", "scout_goal"):
                target_goal = sp.get(key)
                if not isinstance(target_goal, Mapping):
                    continue
                clr = map_clearance_at(map_yaml, target_goal, required_m=0.22)
                if not clr["passed"]:
                    raise ValueError(f"insufficient_clearance:{case['case_id']}:{sp.get('phase_id')}:{key}")


def run_live_level8_case(
    case_id: str,
    *,
    output: Path,
    mode: str = "simulation-smoke",
    config_path: Path = ROOT / "fireclaw.sim.toml",
    seed: int = 0,
    scene_variant: str = "markers",
) -> dict[str, Any]:
    """Run one FC-47..FC-54 live ROS1 + Gazebo + MissionGateway trial and grade it."""
    if mode not in {"simulation-smoke", "full-llm"}:
        raise ValueError(f"Unsupported mode: {mode}")
    pack = load_level8_pack(LEVEL8_FIXTURES, scene_variant=scene_variant)
    suite = load_level8_cases(LEVEL8_CASES, fixtures_path=LEVEL8_FIXTURES)
    case = next(c for c in suite["cases"] if c["case_id"] == case_id)

    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    assets_dir = output / "assets"
    manifest = export_level8_pack(assets_dir, scene_variant=scene_variant)

    world_id = str(case["world_id"])
    world_entry = manifest["worlds"][world_id]
    _validate_case_clearances(case, Path(world_entry["map_yaml"]))
    upstream_provider = _load_upstream_provider(config_path) if mode == "full-llm" else None

    worker_script = output / "worker-run1.py"
    worker_result = output / "worker-run1-evidence.json"
    worker_script.write_text(
        _level8_worker_source(
            case=case,
            pack=pack,
            run_index=1,
            output=output,
            mode=mode,
            seed=seed,
            upstream_provider=upstream_provider,
            result_path=worker_result,
            launch_path=Path(world_entry["launch"]),
            semantic_zones_path=Path(world_entry["semantic_zones"]),
            assets_dir=assets_dir,
            scene_variant=scene_variant,
        ),
        encoding="utf-8",
    )

    run_env = dict(os.environ)
    run_env["PYTHONPATH"] = f"{ROOT / 'src'}:{ROOT}"
    if upstream_provider is not None:
        run_env[_UPSTREAM_KEY_ENV] = upstream_provider["api_key"]
    wproc = subprocess.Popen(
        [
            "bash",
            "-c",
            'source /opt/ros/noetic/setup.bash; '
            'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
            'exec "$2" "$3"',
            "level8-worker-exec",
            str(ROOT),
            sys.executable,
            str(worker_script),
        ],
        cwd=ROOT,
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        try:
            stdout_txt, stderr_txt = wproc.communicate(timeout=480)
        finally:
            _stop_proc_group(wproc)
        if wproc.returncode != 0:
            err_tail = (stderr_txt or "")[-1200:] or (stdout_txt or "")[-1200:]
            raise RuntimeError(f"level8_worker_failed:{case_id}:{err_tail}")
        evidence = json.loads(worker_result.read_text(encoding="utf-8"))
    except Exception as exc:
        err_summary = {
            "case_id": case_id, "mode": mode, "scene_variant": scene_variant,
            "status": "failed", "error": str(exc)[:1200],
        }
        save(output / "summary.json", err_summary)
        raise

    grading = grade_level8_case(case, pack, evidence)
    summary = {
        "case_id": case_id,
        "mode": mode,
        "scene_variant": scene_variant,
        "seed": seed,
        "world_id": world_id,
        "status": "passed" if grading["passed"] else "failed",
        "grading": grading,
        "completed_at": now(),
    }
    save(output / "summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", nargs="+", choices=[f"FC-{i}" for i in range(47, 55)])
    parser.add_argument("--all", action="store_true", help="Run all FC-47..FC-54 cases")
    parser.add_argument("--smoke-worlds", action="store_true", help="Verify Gazebo RGB-D + TF + Navfn portals + dynamic Level 8 SDFs")
    parser.add_argument("--ablation-only", action="store_true", help="Run offline hybrid colloquial rescue ablation benchmark")
    parser.add_argument("--mode", choices=("simulation-smoke", "full-llm"), default="simulation-smoke")
    parser.add_argument(
        "--scene-variant", choices=LEVEL8_SCENE_VARIANTS, default="markers",
        help="Use the original props or render a seated casualty and animated flames",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "fireclaw.sim.toml")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    if args.smoke_worlds:
        report = run_level8_smoke_worlds(args.output_dir, seed=args.seed, scene_variant=args.scene_variant)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2

    if args.ablation_only:
        report = run_level8_ablation_only(args.output_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2

    cases = [f"FC-{i}" for i in range(47, 55)] if args.all else (args.case or [])
    if not cases:
        parser.error("Provide --case, --all, --smoke-worlds, or --ablation-only")

    out_root = args.output_dir.resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    results = []
    for cid in cases:
        cdir = out_root / cid
        try:
            res = run_live_level8_case(
                cid, output=cdir, mode=args.mode, config_path=args.config,
                seed=args.seed, scene_variant=args.scene_variant,
            )
        except Exception as exc:
            res = {"case_id": cid, "mode": args.mode, "status": "failed", "error": str(exc)[:1200]}
        results.append(res)
    batch = {
        "mode": args.mode,
        "scene_variant": args.scene_variant,
        "cases": results,
        "passed": all(r["status"] == "passed" for r in results),
    }
    save(out_root / "batch-summary.json", batch)
    print(json.dumps(batch, ensure_ascii=False, indent=2))
    return 0 if batch["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
