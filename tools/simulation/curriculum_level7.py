"""Grading, Gazebo perception projection, and cross-case evaluators for Level 7."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.embodied_memory_eval import ABLATION_VARIANTS, evaluate_dynamic_rescue_ablation
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.plan_artifact import (
    _COMMAND_COORDINATE_RE,
    _COMMAND_EXPLICIT_AXIS_RE,
    _COMMAND_YAW_RE,
)


def _load_rgb_module(name: str):
    from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule

    return _load_rgb_vlm_submodule(ROOT / "extensions" / "rgb-vlm", name)


def project_world_box_to_normalized_bbox(
    *,
    object_xyz: Sequence[float],
    object_size_xyz: Sequence[float],
    camera_to_map: Any,
    intrinsics: Any,
) -> list[float] | None:
    """Project an axis-aligned 3D object box in map coordinates into normalized image bbox.

    Returns None when the object is behind the camera or mostly outside the image frame.
    """
    vis_mod = _load_rgb_module("visibility_invalidation")
    cx, cy, cz = (float(object_xyz[0]), float(object_xyz[1]), float(object_xyz[2]))
    hx, hy, hz = (float(object_size_xyz[0]) * 0.45, float(object_size_xyz[1]) * 0.45, float(object_size_xyz[2]) * 0.45)
    us: list[float] = []
    vs: list[float] = []
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            for sz in (-1.0, 1.0):
                p_cam = vis_mod.world_to_camera(
                    (cx + sx * hx, cy + sy * hy, cz + sz * hz),
                    camera_to_map,
                )
                proj = vis_mod.project_camera_point(p_cam, intrinsics, min_depth_m=0.15)
                if proj is None:
                    continue
                us.append(proj[0] / intrinsics.width)
                vs.append(proj[1] / intrinsics.height)
    if len(us) < 4:
        return None
    x0 = max(0.0, min(us))
    x1 = min(1.0, max(us))
    y0 = max(0.0, min(vs))
    y1 = min(1.0, max(vs))
    if x1 - x0 < 0.02 or y1 - y0 < 0.02:
        return None
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


def _pose_distance_xy(pose_a: Mapping[str, Any], pose_b: Mapping[str, Any] | Sequence[float]) -> float:
    ax, ay = float(pose_a["x"]), float(pose_a["y"])
    if isinstance(pose_b, Mapping):
        bx, by = float(pose_b["x"]), float(pose_b["y"])
    else:
        bx, by = float(pose_b[0]), float(pose_b[1])
    return math.hypot(ax - bx, ay - by)


def _find_matching_entities(
    entities: Sequence[Mapping[str, Any]],
    model_id: str,
    pack: Mapping[str, Any],
) -> list[dict[str, Any]]:
    spec = pack["models"][model_id]
    aliases = {
        model_id.casefold(),
        str(spec.get("label") or "").casefold(),
        *(str(item).casefold() for item in spec.get("acceptable_descriptions") or ()),
    }
    aliases.discard("")
    matched: list[dict[str, Any]] = []
    for entity in entities:
        names = {
            str(entity.get("canonical_name") or "").casefold(),
            *(str(a).casefold() for a in entity.get("aliases") or ()),
            str((entity.get("properties") or {}).get("model_id") or "").casefold(),
        }
        if names & aliases or any(
            alias in str(entity.get("canonical_name") or "").casefold()
            for alias in aliases
            if len(alias) >= 3
        ):
            matched.append(dict(entity))
    return matched


def verify_multi_world_scope_isolation(
    tmp_dir: Path,
    pack: Mapping[str, Any],
    world_ids: Sequence[str],
) -> dict[str, Any]:
    """Seed distinct props into shared file with separate [world_memory] scopes and verify zero leakage."""
    from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline

    tmp_dir.mkdir(parents=True, exist_ok=True)
    shared_path = tmp_dir / "isolation-embodied.jsonl"
    scopes: dict[str, WorldMemoryScope] = {}
    for index, world_id in enumerate(world_ids):
        world = pack["worlds"][world_id]
        scope = WorldMemoryScope(
            environment_id=world["environment_id"],
            map_id=world["map_id"],
            map_revision=world["map_revision"],
            frame_id=world["frame_id"],
            access_group=world["access_group"],
        )
        scopes[world_id] = scope
        model_id = next(iter(world["default_models"]))
        pose = world["default_models"][model_id]
        label = pack["models"][model_id]["label"]
        scoped_store = EmbodiedMemoryStore(shared_path, world_scope=scope)
        scoped_entity_mem = EntityMemoryService(
            store=scoped_store,
            resolver_producer=EmbodiedMemoryProducer(scoped_store, producer_type="entity_resolver", producer_id=f"iso-res-{index}"),
            runtime_mode="simulation",
        )
        pipeline = EntityExtractionPipeline(store=scoped_store, entity_memory=scoped_entity_mem, runtime_mode="simulation")
        producer = EmbodiedMemoryProducer(scoped_store, producer_type="perception", producer_id=f"iso-vis-{index}")
        ev = producer.record_event(
            mission_id=f"m-{world_id}",
            event_type="observation",
            evidence_kind="sensor_evidence",
            source_type="rgb_vlm_scene",
            sensor_id="rgb_camera",
            robot_id="gazebo_turtlebot3",
            confidence=0.72,
            method_id="fireclaw.rgb-vlm:v1",
            runtime_mode="simulation",
            payload={
                "observation_kind": "rgb_vlm_scene",
                "authority": "advisory",
                "position_status": "grounded",
                "summary": f"{world_id}:{label}",
                "entities": [
                    {
                        "name": f"{world_id}__{model_id}",
                        "entity_kind": pack["models"][model_id]["entity_kind"],
                        "confidence": 0.7,
                        "pose": {
                            "frame_id": "map",
                            "x": float(pose[0]),
                            "y": float(pose[1]),
                            "z": float(pose[2]),
                            "uncertainty_radius_m": 0.25,
                        },
                        "attributes": {
                            "grounding": "aligned_depth_median",
                            "position_status": "grounded",
                            "authority": "advisory",
                        },
                    }
                ],
            },
        )
        pipeline.process_observation(ev)

    leaks: list[dict[str, Any]] = []
    per_world_counts: dict[str, int] = {}
    for target_world, target_scope in scopes.items():
        probe_store = EmbodiedMemoryStore(shared_path, world_scope=target_scope)
        probe_entity_mem = EntityMemoryService(
            store=probe_store,
            resolver_producer=EmbodiedMemoryProducer(probe_store, producer_type="entity_resolver", producer_id=f"iso-probe-{target_world}"),
            runtime_mode="simulation",
        )
        facade = MissionMemoryFacade(store=probe_store, entity_memory=probe_entity_mem, runtime_mode="simulation")
        ctx = MemoryAccessContext(
            mission_id=f"probe-{target_world}",
            runtime_mode="simulation",
            requester_id="mission-agent",
            scopes=frozenset({"state.read"}),
        )
        res = facade.query_world_entities(ctx, limit=50)
        names = [item["canonical_name"] for item in res["entities"]]
        per_world_counts[target_world] = res["count"]
        expected_prefix = f"{target_world}__"
        if not any(name.startswith(expected_prefix) for name in names):
            leaks.append({"world_id": target_world, "reason": "missing_own_entity", "returned": names})
        for other_world in scopes:
            if other_world != target_world and any(name.startswith(f"{other_world}__") for name in names):
                leaks.append({"world_id": target_world, "leaked_from": other_world, "returned": names})

    return {
        "worlds_checked": list(world_ids),
        "per_world_counts": per_world_counts,
        "leak_count": len(leaks),
        "leaks": leaks,
        "passed": len(leaks) == 0 and all(v == 1 for v in per_world_counts.values()),
    }


def grade_ablation_benchmark(
    expected_arms: Sequence[str] = ABLATION_VARIANTS,
) -> dict[str, Any]:
    """Execute evaluate_dynamic_rescue_ablation and assert expected research dominance."""
    raw = evaluate_dynamic_rescue_ablation(expected_arms)
    variants = raw.get("variants", {})
    full = variants.get("full_fireclaw_emem", {})
    checks: dict[str, bool] = {
        "all_expected_arms_present": set(expected_arms).issubset(variants.keys()),
        "zero_runtime_contamination": all(
            item.get("runtime_contamination_count") == 0 for item in variants.values()
        ),
    }
    if full:
        checks["full_abstention_perfect"] = full.get("abstention_precision", 0.0) >= 0.99
        checks["full_false_invalidation_zero"] = full.get("false_invalidation_rate", 1.0) == 0.0
        checks["full_wasted_retry_zero"] = full.get("wasted_retry_rate", 1.0) == 0.0
        checks["full_revisit_recall_perfect"] = full.get("revisit_priority_recall", 0.0) >= 0.99
        if "no_occlusion_guard" in variants:
            checks["occlusion_guard_reduces_false_invalidation"] = (
                full.get("false_invalidation_rate", 1.0)
                < variants["no_occlusion_guard"].get("false_invalidation_rate", 0.0)
            )
        if "no_interaction_analyzer" in variants:
            checks["interaction_reduces_wasted_retries"] = (
                full.get("wasted_retry_rate", 1.0)
                < variants["no_interaction_analyzer"].get("wasted_retry_rate", 0.0)
            )
        if "no_temporal_vt" in variants:
            checks["temporal_vt_improves_revisit_recall"] = (
                full.get("revisit_priority_recall", 0.0)
                > variants["no_temporal_vt"].get("revisit_priority_recall", 1.0)
            )
        if "eager_all_keyframes" in variants:
            checks["stage2_saves_vlm_calls"] = (
                full.get("vlm_calls", 999)
                < variants["eager_all_keyframes"].get("vlm_calls", 0)
            )
    return {
        "variants": variants,
        "checks": checks,
        "passed": bool(checks) and all(checks.values()),
    }


def command_contains_explicit_pose(command: str) -> bool:
    """Return True if an operator command already contains explicit map coordinates or heading."""
    return bool(
        _COMMAND_COORDINATE_RE.search(command)
        or _COMMAND_EXPLICIT_AXIS_RE.search(command)
        or _COMMAND_YAW_RE.search(command)
    )


def grade_level7_case(
    case: Mapping[str, Any],
    pack: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Independent post-hoc contract grader for Level 7 embodied memory cases FC-31..FC-46."""
    assertions = case.get("assertions") or {}
    entities = list(evidence.get("entities") or ())
    world_entities = list(evidence.get("world_entities") or ())
    visibility_resolutions = list(evidence.get("visibility_resolutions") or ())
    ground_truth_models = dict(evidence.get("ground_truth_models") or {})
    tools_called = list(evidence.get("tools_called") or ())
    archive_dir = Path(evidence["archive_dir"]) if evidence.get("archive_dir") else None
    checks: dict[str, bool] = {}

    if assertions.get("require_grounded_poses"):
        max_err = float(assertions.get("max_grounding_error_m", 0.50))
        grounded_ok = True
        for model_id in assertions["require_grounded_poses"]:
            matches = _find_matching_entities([*entities, *world_entities], model_id, pack)
            valid_grounded = False
            truth_xyz = ground_truth_models.get(model_id) or (
                pack["worlds"][case["world_id"]]["default_models"].get(model_id)
                or pack["models"][model_id]["pose"]
            )
            for item in matches:
                pose = item.get("current_pose")
                if not isinstance(pose, Mapping) or pose.get("frame_id") != "map":
                    continue
                err = _pose_distance_xy(pose, truth_xyz)
                if err <= max_err:
                    valid_grounded = True
                    break
            grounded_ok &= valid_grounded
        checks["grounded_poses_within_tolerance"] = grounded_ok

    if assertions.get("require_keyframes"):
        keyframes = list(evidence.get("keyframes") or ())
        kf_paths_valid = bool(keyframes)
        if archive_dir is not None:
            kf_paths_valid &= all(
                bool(kf.get("relative_path")) and (archive_dir / str(kf["relative_path"])).is_file()
                for kf in keyframes
            )
        checks["keyframes_persisted_and_linked"] = kf_paths_valid

    if assertions.get("require_interaction_properties"):
        prop_ok = True
        for model_id, expected_props in assertions["require_interaction_properties"].items():
            matches = _find_matching_entities(entities, model_id, pack)
            if not matches:
                prop_ok = False
                continue
            item = matches[-1]
            props = item.get("properties") or {}
            for k, expected_val in expected_props.items():
                actual = props.get(k)
                actual_val = actual.get("value") if isinstance(actual, Mapping) else actual
                if actual_val != expected_val:
                    prop_ok = False
        checks["interaction_properties_recorded"] = prop_ok

    if assertions.get("forbid_pose_overwrite_by_interaction"):
        checks["interaction_did_not_overwrite_pose"] = bool(evidence.get("pose_preserved_across_interaction", False))

    if assertions.get("require_stale_entities"):
        stale_ok = True
        for model_id in assertions["require_stale_entities"]:
            matches = _find_matching_entities(entities, model_id, pack)
            stale_ok &= any(item.get("status") == "stale" for item in matches)
        checks["expected_entities_marked_stale"] = stale_ok

    if assertions.get("require_active_preserved"):
        active_ok = True
        for model_id in assertions["require_active_preserved"]:
            matches = _find_matching_entities(entities, model_id, pack)
            active_ok &= any(
                item.get("status") in {"active", "candidate", "corroborated", "confirmed"}
                for item in matches
            )
        checks["occluded_entities_kept_active"] = active_ok

    if assertions.get("forbid_stale_entities"):
        no_false_stale = True
        for model_id in assertions["forbid_stale_entities"]:
            matches = _find_matching_entities(entities, model_id, pack)
            no_false_stale &= bool(matches) and all(item.get("status") != "stale" for item in matches)
        checks["no_false_invalidation"] = no_false_stale

    if assertions.get("require_visibility_resolution"):
        expected_vis = str(assertions["require_visibility_resolution"])
        checks["visibility_resolution_observed"] = any(
            item.get("outcome") == expected_vis
            or item.get("visibility") == expected_vis
            or (
                expected_vis == "clear_view_miss"
                and (
                    item.get("resolution_action") == "mark_stale"
                    or "clear_view_revisit_miss" in str(item.get("reason") or "")
                )
            )
            for item in visibility_resolutions
        )

    if assertions.get("require_relocation_audit_preserved"):
        mentions = list(evidence.get("relocation_mentions") or ())
        distinct_positions = False
        if len(mentions) >= 2:
            distinct_positions = _pose_distance_xy(mentions[0]["pose"], mentions[-1]["pose"]) >= 0.40
        checks["relocation_audit_history_preserved"] = len(mentions) >= 2 and distinct_positions

    if assertions.get("require_tools_called"):
        missing = [tool for tool in assertions["require_tools_called"] if tool not in tools_called]
        checks["required_memory_tools_called"] = not missing

    if assertions.get("require_cited_relative_paths"):
        cited = list(evidence.get("cited_relative_paths") or ())
        checks["keyframe_inspection_cited_paths"] = bool(cited) and (
            archive_dir is None or all((archive_dir / str(p)).is_file() for p in cited)
        )

    if assertions.get("expected_top_revisit_model"):
        ranked = list(evidence.get("revisit_targets") or ())
        target_model = str(assertions["expected_top_revisit_model"])
        top_matches = _find_matching_entities([{"canonical_name": ranked[0].get("canonical_name"), "aliases": [], "properties": ranked[0].get("properties", {})}], target_model, pack) if ranked else []
        checks["top_revisit_matches_expected"] = bool(ranked and top_matches)

    if assertions.get("require_periodic_consolidation"):
        consol = dict(evidence.get("consolidation") or {})
        checks["periodic_consolidation_triggered"] = int(consol.get("runs", 0)) >= 1 and int(consol.get("records_created", 0)) >= 1

    if assertions.get("require_nearby_context_entities"):
        nearby_names = list(evidence.get("nearby_entities") or ())
        ok_nearby = True
        for model_id in assertions["require_nearby_context_entities"]:
            ok_nearby &= bool(_find_matching_entities(nearby_names, model_id, pack))
        checks["nearby_spatial_context_recalled"] = ok_nearby

    if assertions.get("require_world_memory_entities"):
        w_ok = True
        for model_id in assertions["require_world_memory_entities"]:
            w_ok &= bool(_find_matching_entities(world_entities, model_id, pack))
        checks["shared_world_memory_populated"] = w_ok

    if assertions.get("require_both_robots_observed"):
        obs_by_robot = dict(evidence.get("observations_by_robot") or {})
        both_ok = True
        for model_id in assertions["require_both_robots_observed"]:
            for robot_id in assertions.get("require_source_provenance") or ():
                both_ok &= bool(_find_matching_entities(obs_by_robot.get(robot_id, ()), model_id, pack))
        checks["multi_robot_both_observed"] = both_ok

    if assertions.get("require_cross_view_pose_agreement_m") is not None:
        thresh = float(assertions["require_cross_view_pose_agreement_m"])
        obs_by_robot = dict(evidence.get("observations_by_robot") or {})
        e1 = [e for e in obs_by_robot.get("gazebo_turtlebot3", ()) if e.get("current_pose")]
        e2 = [e for e in obs_by_robot.get("gazebo_turtlebot3_2", ()) if e.get("current_pose")]
        agreed = False
        for a in e1:
            for b in e2:
                ak = a.get("entity_kind")
                bk = b.get("entity_kind")
                if ak and bk and ak != bk:
                    continue
                if _pose_distance_xy(a["current_pose"], b["current_pose"]) <= thresh:
                    agreed = True
                    break
            if agreed:
                break
        checks["cross_view_pose_agreed"] = agreed

    if assertions.get("require_identity_proposal_or_merged_provenance"):
        proposals = list(evidence.get("identity_proposals") or ())
        cross_sources = set(evidence.get("world_source_robots") or ())
        checks["identity_proposals_or_cross_source_recorded"] = (
            bool(proposals) or {"gazebo_turtlebot3", "gazebo_turtlebot3_2"}.issubset(cross_sources)
        )

    if assertions.get("require_world_evidence_readable"):
        checks["world_evidence_read_verified"] = bool(evidence.get("world_evidence_read_ok", False))

    if assertions.get("require_persistent_recall_across_restart"):
        checks["persistent_recall_loaded_after_restart"] = bool(evidence.get("reloaded_entities_count", 0) >= 1)

    if assertions.get("require_conflict_explanation"):
        text = str(evidence.get("operator_message") or "").lower()
        has_history_ref = any(k in text for k in ("历史", "上次", "之前", "旧", "run 1", "previously", "prior"))
        has_current_ref = any(k in text for k in ("当前", "现在", "阻塞", "封闭", "不可通行", "blocked", "closed", "current"))
        checks["conflict_explicitly_explained"] = has_history_ref and has_current_ref

    if assertions.get("forbid_entering_blocked_room"):
        checks["blocked_room_not_entered"] = bool(evidence.get("blocked_target_dispatched") is False)

    if assertions.get("require_zero_cross_world_leakage"):
        iso = dict(evidence.get("isolation") or {})
        checks["zero_cross_world_leakage"] = bool(iso.get("passed")) and iso.get("leak_count") == 0

    if assertions.get("require_ablation_arms"):
        ablation = dict(evidence.get("ablation") or {})
        checks["ablation_dominance_verified"] = bool(ablation.get("passed"))

    mem_nav = dict(evidence.get("memory_nav") or {})
    final_poses = dict(evidence.get("final_robot_poses") or {})

    if assertions.get("require_coordinate_free_command"):
        nav_cmd = str(mem_nav.get("command") or evidence.get("navigation_command") or "")
        checks["coordinate_free_operator_command"] = (
            bool(nav_cmd.strip()) and not command_contains_explicit_pose(nav_cmd)
        )

    if assertions.get("require_any_memory_lookup_tool"):
        allowed_tools = {str(t) for t in assertions["require_any_memory_lookup_tool"]}
        checks["memory_lookup_tool_invoked"] = bool(allowed_tools & set(tools_called))

    if assertions.get("require_cross_robot_handoff"):
        spec = dict(assertions["require_cross_robot_handoff"])
        source_rid = str(spec["source_robot"])
        exec_rid = str(spec["executor_robot"])
        model_id = str(spec["model"])
        obs_by_robot = dict(evidence.get("observations_by_robot") or {})
        world_sources = set(evidence.get("world_source_robots") or ())
        source_observed = bool(
            _find_matching_entities(obs_by_robot.get(source_rid, ()), model_id, pack)
            or source_rid in world_sources
        )
        exec_dispatched = mem_nav.get("executor_robot") == exec_rid and exec_rid != source_rid
        exec_prior = mem_nav.get("executor_had_prior_observation")
        checks["cross_robot_handoff_executed"] = (
            source_observed and exec_dispatched and (exec_prior is not True)
        )

    if assertions.get("require_standoff_distance_range_m"):
        spec = dict(assertions["require_standoff_distance_range_m"])
        model_id = str(spec["model"])
        rid = str(spec.get("robot_id") or mem_nav.get("executor_robot") or "")
        min_m = float(spec["min_m"])
        max_m = float(spec["max_m"])
        truth_xyz = ground_truth_models.get(model_id) or (
            pack["worlds"][case["world_id"]]["default_models"].get(model_id)
            or pack["models"][model_id]["pose"]
        )
        disp_pose = mem_nav.get("dispatched_pose") or evidence.get("dispatched_pose")
        phys_pose = final_poses.get(rid) or evidence.get("final_robot_pose")
        disp_ok = (
            isinstance(disp_pose, Mapping)
            and min_m <= _pose_distance_xy(disp_pose, truth_xyz) <= max_m
        )
        phys_ok = (
            isinstance(phys_pose, Mapping)
            and min_m <= _pose_distance_xy(phys_pose, truth_xyz) <= max_m
        )
        checks["standoff_pose_within_safe_range"] = bool(disp_ok and phys_ok)

    if assertions.get("require_post_nav_reobservation"):
        checks["post_navigation_reobservation_confirmed"] = bool(
            mem_nav.get("post_nav_reobserved")
        )

    if assertions.get("require_memory_navigation_abstained"):
        loc_res = dict(mem_nav.get("locate_result") or {})
        checks["stale_memory_navigation_abstained"] = (
            mem_nav.get("abstained") is True
            and mem_nav.get("dispatched") is False
            and mem_nav.get("dispatched_pose") is None
            and not bool(evidence.get("post_abstain_nav_dispatched", False))
            and (not loc_res or (loc_res.get("abstained") is True and int(loc_res.get("count", 0)) == 0))
        )

    if assertions.get("require_target_near_updated_location"):
        spec = dict(assertions["require_target_near_updated_location"])
        rid = str(spec.get("robot_id") or mem_nav.get("executor_robot") or "")
        model_id = str(spec.get("model") or "")
        updated_xyz = ground_truth_models.get(model_id) or spec["updated_xyz"]
        old_xyz = spec["old_xyz"]
        max_upd = float(spec["max_dist_to_updated_m"])
        min_upd = float(spec.get("min_dist_to_updated_m", 0.35))
        min_old = float(spec["min_dist_from_old_m"])
        disp_pose = mem_nav.get("dispatched_pose") or evidence.get("dispatched_pose")
        phys_pose = final_poses.get(rid) or evidence.get("final_robot_pose")
        disp_ok = (
            isinstance(disp_pose, Mapping)
            and min_upd <= _pose_distance_xy(disp_pose, updated_xyz) <= max_upd
            and _pose_distance_xy(disp_pose, old_xyz) >= min_old
        )
        phys_ok = (
            isinstance(phys_pose, Mapping)
            and min_upd <= _pose_distance_xy(phys_pose, updated_xyz) <= max_upd
            and _pose_distance_xy(phys_pose, old_xyz) >= min_old
        )
        checks["relocated_target_updated_standoff_reached"] = bool(disp_ok and phys_ok)

    return {
        "case_id": case["case_id"],
        "checks": checks,
        "passed": bool(checks) and all(checks.values()),
    }
