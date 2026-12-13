"""Pure-Python 3D frustum projection & depth-occlusion check for P1.3 visibility invalidation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import statistics
from typing import Any

from .depth_grounding import CameraIntrinsics, DepthFrame, RigidTransform3D

VISIBILITY_OUTCOMES: frozenset[str] = frozenset({
    "present",
    "clear_view_miss",
    "occluded",
    "out_of_view",
    "uncertain_depth",
})


@dataclass(frozen=True, slots=True)
class EntityVisibilityAssessment:
    entity_id: str
    outcome: str
    reason: str
    u: float | None = None
    v: float | None = None
    expected_depth_m: float | None = None
    observed_depth_m: float | None = None
    matched_observation_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "u": self.u,
            "v": self.v,
            "expected_depth_m": self.expected_depth_m,
            "observed_depth_m": self.observed_depth_m,
            "matched_observation_name": self.matched_observation_name,
        }


def _rotate_vector_xyzw(vec: tuple[float, float, float], qxyzw: tuple[float, float, float, float]) -> tuple[float, float, float]:
    qx, qy, qz, qw = qxyzw
    vx, vy, vz = vec
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + qw * tx + (qy * tz - qz * ty),
        vy + qw * ty + (qz * tx - qx * tz),
        vz + qw * tz + (qx * ty - qy * tx),
    )


def world_to_camera(
    point_map: tuple[float, float, float],
    map_from_camera: RigidTransform3D,
) -> tuple[float, float, float]:
    """Invert ``p_map = R(q) * p_cam + t`` into ``camera_optical_frame``."""
    tx, ty, tz = map_from_camera.translation
    shifted = (
        float(point_map[0]) - float(tx),
        float(point_map[1]) - float(ty),
        float(point_map[2]) - float(tz),
    )
    qx, qy, qz, qw = map_from_camera.normalized_rotation()
    return _rotate_vector_xyzw(shifted, (-qx, -qy, -qz, qw))


def project_camera_point(
    point_cam: tuple[float, float, float],
    intrinsics: CameraIntrinsics,
    *,
    min_depth_m: float = 0.05,
) -> tuple[float, float, float] | None:
    """Project a 3D point in ``camera_optical_frame`` into pixel ``(u, v, z_c)``."""
    xc, yc, zc = float(point_cam[0]), float(point_cam[1]), float(point_cam[2])
    if not (math.isfinite(xc) and math.isfinite(yc) and math.isfinite(zc)) or zc <= min_depth_m:
        return None
    if intrinsics.fx <= 0 or intrinsics.fy <= 0:
        return None
    u = float(intrinsics.cx) + float(intrinsics.fx) * (xc / zc)
    v = float(intrinsics.cy) + float(intrinsics.fy) * (yc / zc)
    if not (math.isfinite(u) and math.isfinite(v)):
        return None
    return (u, v, zc)


def _sample_window_median_depth(depth_frame: DepthFrame, u: float, v: float, *, radius_px: int = 1) -> float | None:
    u0 = int(round(u))
    v0 = int(round(v))
    samples: list[float] = []
    for dv in range(-radius_px, radius_px + 1):
        py = v0 + dv
        if py < 0 or py >= depth_frame.height:
            continue
        for du in range(-radius_px, radius_px + 1):
            px = u0 + du
            if px < 0 or px >= depth_frame.width:
                continue
            val = float(depth_frame.at(px, py))
            if math.isfinite(val) and val > 0.0:
                samples.append(val)
    if not samples:
        return None
    return float(statistics.median(samples))


def _pose_mapping(entity: Mapping[str, Any]) -> Mapping[str, Any] | None:
    pose = entity.get("pose")
    if isinstance(pose, Mapping):
        return pose
    pose = entity.get("current_pose")
    if isinstance(pose, Mapping):
        return pose
    return None


def _entity_names(entity: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("canonical_name", "name"):
        val = entity.get(key)
        if isinstance(val, str) and val.strip():
            names.add(val.strip().casefold())
    aliases = entity.get("aliases")
    if isinstance(aliases, Sequence) and not isinstance(aliases, (str, bytes)):
        for item in aliases:
            if isinstance(item, str) and item.strip():
                names.add(item.strip().casefold())
    return names


def _pose_distance_m(pose_a: Mapping[str, Any], pose_b: Mapping[str, Any]) -> float | None:
    fa = str(pose_a.get("frame_id") or "").strip().lstrip("/")
    fb = str(pose_b.get("frame_id") or "").strip().lstrip("/")
    if not fa or not fb or fa != fb:
        return None
    ax, ay = pose_a.get("x"), pose_a.get("y")
    bx, by = pose_b.get("x"), pose_b.get("y")
    if not (isinstance(ax, (int, float)) and isinstance(ay, (int, float))
            and isinstance(bx, (int, float)) and isinstance(by, (int, float))):
        return None
    dx = float(bx) - float(ax)
    dy = float(by) - float(ay)
    az, bz = pose_a.get("z"), pose_b.get("z")
    if isinstance(az, (int, float)) and isinstance(bz, (int, float)):
        dz = float(bz) - float(az)
        return math.sqrt(dx * dx + dy * dy + dz * dz)
    return math.hypot(dx, dy)


def _match_detected_entity(
    known: Mapping[str, Any],
    detected_entities: Sequence[Mapping[str, Any]],
    *,
    spatial_match_radius_m: float,
) -> Mapping[str, Any] | None:
    known_track = str(known.get("tracking_id") or "").strip()
    if not known_track:
        tracks = known.get("tracking_ids")
        known_tracks = {str(t).strip() for t in tracks} if isinstance(tracks, Sequence) and not isinstance(tracks, (str, bytes)) else set()
    else:
        known_tracks = {known_track}
    known_tracks.discard("")

    known_names = _entity_names(known)
    known_pose = _pose_mapping(known)
    best_det: Mapping[str, Any] | None = None
    best_dist = float("inf")

    for det in detected_entities:
        if not isinstance(det, Mapping):
            continue
        det_track = str(det.get("tracking_id") or "").strip()
        if det_track and det_track in known_tracks:
            return det
        det_names = _entity_names(det)
        if not (known_names and (known_names & det_names)):
            continue
        det_pose = _pose_mapping(det)
        if known_pose is not None and det_pose is not None:
            dist = _pose_distance_m(known_pose, det_pose)
            if dist is None:
                continue
            if dist <= spatial_match_radius_m and dist < best_dist:
                best_dist = dist
                best_det = det
        elif best_det is None:
            best_det = det
    return best_det


def evaluate_entity_visibility(
    *,
    entities: Sequence[Mapping[str, Any]],
    detected_entities: Sequence[Mapping[str, Any]],
    depth_frame: DepthFrame,
    intrinsics: CameraIntrinsics,
    map_from_camera: RigidTransform3D,
    edge_margin_ratio: float = 0.08,
    occlusion_margin_m: float = 0.25,
    spatial_match_radius_m: float = 0.75,
    min_range_m: float = 0.25,
    max_range_m: float = 6.0,
) -> list[EntityVisibilityAssessment]:
    """Assess whether known 3D entities are present, occluded, out of view, or clear-view misses.

    Requires 3D coordinates (``x``, ``y``, ``z``) in ``map_from_camera.target_frame``; 2D-only
    entities return ``uncertain_depth`` rather than risking false invalidation from unknown elevation.
    """
    target_frame = map_from_camera.target_frame.strip().lstrip("/")
    width = float(min(intrinsics.width, depth_frame.width))
    height = float(min(intrinsics.height, depth_frame.height))
    margin_x = max(0.0, float(edge_margin_ratio)) * width
    margin_y = max(0.0, float(edge_margin_ratio)) * height

    assessments: list[EntityVisibilityAssessment] = []
    for entity in entities:
        entity_id = str(entity.get("entity_id") or "")
        if not entity_id:
            continue
        matched = _match_detected_entity(
            entity,
            detected_entities,
            spatial_match_radius_m=spatial_match_radius_m,
        )
        if matched is not None:
            matched_name = str(matched.get("canonical_name") or matched.get("name") or "") or None
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id,
                outcome="present",
                reason="matched_in_current_observation",
                matched_observation_name=matched_name,
            ))
            continue

        pose = _pose_mapping(entity)
        if pose is None:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="uncertain_depth", reason="entity_missing_pose"
            ))
            continue
        pose_frame = str(pose.get("frame_id") or "").strip().lstrip("/")
        if pose_frame != target_frame:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="out_of_view", reason="frame_mismatch"
            ))
            continue
        px, py, pz = pose.get("x"), pose.get("y"), pose.get("z")
        if (isinstance(px, bool) or isinstance(py, bool) or isinstance(pz, bool)
                or not isinstance(px, (int, float))
                or not isinstance(py, (int, float))
                or not isinstance(pz, (int, float))):
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="uncertain_depth", reason="entity_missing_3d_z"
            ))
            continue

        p_cam = world_to_camera((float(px), float(py), float(pz)), map_from_camera)
        uvz = project_camera_point(p_cam, intrinsics, min_depth_m=min_range_m)
        if uvz is None:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="out_of_view", reason="behind_camera_or_too_close"
            ))
            continue
        u, v, zc = uvz
        if zc > max_range_m:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="out_of_view", reason="beyond_max_revisit_range",
                u=u, v=v, expected_depth_m=zc,
            ))
            continue
        if u < margin_x or u >= width - margin_x or v < margin_y or v >= height - margin_y:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="out_of_view", reason="outside_frustum_edge_margin",
                u=u, v=v, expected_depth_m=zc,
            ))
            continue

        observed_depth = _sample_window_median_depth(depth_frame, u, v, radius_px=1)
        if observed_depth is None:
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="uncertain_depth", reason="invalid_depth_window",
                u=u, v=v, expected_depth_m=zc,
            ))
            continue

        if observed_depth < zc - float(occlusion_margin_m):
            assessments.append(EntityVisibilityAssessment(
                entity_id=entity_id, outcome="occluded", reason="foreground_occlusion_detected",
                u=u, v=v, expected_depth_m=zc, observed_depth_m=observed_depth,
            ))
            continue

        assessments.append(EntityVisibilityAssessment(
            entity_id=entity_id, outcome="clear_view_miss", reason="absent_in_unoccluded_view",
            u=u, v=v, expected_depth_m=zc, observed_depth_m=observed_depth,
        ))
    return assessments
