"""Evidence grading for exploration and embodied memory in the same mission."""

from datetime import datetime
import json
from math import hypot, isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASES_PATH = ROOT / "tests/fixtures/embodied_eval/firefighting/level9_cases.json"
TERMINAL_STATUS = {
    "planner_stopped": "completed",
    "frontiers_blacklisted": "failed",
    "cancelled_by_fireclaw": "cancelled",
    "exploration_budget_elapsed": "timed_out",
}


def load_level9_cases(path=CASES_PATH):
    suite = json.loads(path.read_text(encoding="utf-8"))
    cases = {}
    for case in suite["cases"]:
        case_id = case["case_id"]
        if case_id in cases or case["episode"] not in suite["episodes"]:
            raise ValueError(f"Invalid Level 9 case: {case_id}")
        source = case.get("source_case")
        if source and (source not in cases or cases[source]["episode"] != case["episode"]):
            raise ValueError(f"Source case must precede {case_id} within its episode")
        if case["operation"] not in {"explore", "recall"} or not case["command"].strip():
            raise ValueError(f"Invalid operation or operator command: {case_id}")
        for field in ("grounded_during_motion", "ungrounded_during_motion", "forbid_observed"):
            if not set(case["assertions"].get(field, ())) <= suite["targets"].keys():
                raise ValueError(f"Unknown target in {case_id}: {field}")
        cases[case_id] = case
    return suite, cases


def _xy(value):
    if not isinstance(value, dict):
        return None
    x, y = value.get("x"), value.get("y")
    if all(type(n) in (float, int) and isfinite(n) for n in (x, y)):
        return x, y
    return None


def _pose_error(pose, target):
    point = _xy(pose)
    if point is None or pose.get("frame_id") != "map":
        return None
    return hypot(point[0] - target[0], point[1] - target[1])


def _timestamp(value):
    try:
        point = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return point if point.utcoffset() is not None else None


def _in_run(value, phase):
    observed, start, end = map(_timestamp, (value, phase["action_start"], phase["action_end"]))
    return bool(observed and start and end and start <= observed <= end)


def _target_rows(phase, target):
    return [
        row for row in phase["observations"]
        if row["name"] == target["name"] and row["kind"] == target["kind"]
    ]


def _evidence_ok(row, phase):
    return (
        row["image_verified"] is True
        and row["mention_during_run"] is True
        and row["observation_id"]
        and row["robot_id"] == phase["robot_id"]
        and row["task_id"] == phase["task_id"]
        and row["world_scope"] == phase["world_scope"]
        and _in_run(row["observed_at"], phase)
        and _in_run(row["seen_in_store_at"], phase)
    )


def _evidence_for_target(phase, target, tolerance, *, ungrounded_reason=None):
    selected = []
    for row in _target_rows(phase, target):
        if not _evidence_ok(row, phase):
            continue
        if ungrounded_reason is not None:
            if row["pose"] is None and row["grounding_reason"] == ungrounded_reason:
                selected.append(row)
        else:
            error = _pose_error(row["pose"], target["xy"])
            if row["grounding"] == "aligned_depth_median" and error is not None and error <= tolerance:
                selected.append(row)
    return selected


def _grade_recall(case, suite, evidence, source):
    target = suite["targets"][case["assertions"]["target"]]
    result = evidence["read"]
    matches = _evidence_for_target(source, target, suite["entity_pose_tolerance_m"])
    source_ids = {row["observation_id"] for row in matches}
    checks = {
        "grounded_source_exists": bool(source_ids),
        "new_mission": result["mission_id"] != source["mission_id"],
        "read_is_advisory": result["safety"]["can_authorize_action"] is False,
        "read_did_not_dispatch": evidence["new_navigation_goals"] == 0,
    }
    if case["assertions"]["expected_recall"]:
        checks["same_world"] = result["world_scope"] == source["world_scope"]
        first = evidence.get("first_observation") or {}
        expected = min(matches, key=lambda row: _timestamp(row["observed_at"]), default=None)
        checks["recall_binds_earliest_observation"] = (
            expected is not None
            and first.get("observation_id") == expected["observation_id"]
            and first.get("mission_id") == source["mission_id"]
            and first.get("task_id") == source["task_id"]
            and first.get("observed_at") == expected["observed_at"]
            and first.get("pose") == expected["pose"]
            and first.get("historical_only") is True
            and first.get("can_authorize_action") is False
        )
        checks["evidence_image_reopened"] = (
            expected is not None and first.get("image_verified") is True
            and first.get("image_sha256") == expected["image"]["sha256"]
        )
    else:
        checks["new_world_with_same_frame_name"] = (
            result["world_scope"]["frame_id"] == source["world_scope"]["frame_id"]
            and result["world_scope"]["environment_id"] != source["world_scope"]["environment_id"]
        )
        checks["previous_building_not_recalled"] = result["count"] == 0 and not result["entities"]
        checks["previous_building_evidence_denied"] = evidence["foreign_observation_denied"] is True
    return checks, {"recall_count": result["count"], "source_observation_count": len(source_ids)}


def _grade_explore(case, suite, evidence, source):
    rules = case["assertions"]
    runtime = evidence["exploration"]
    reason = runtime.get("termination")
    before = evidence["initial_map"]["known_area_m2"]
    after = evidence["final_map"]["known_area_m2"]
    probes = evidence["final_map"]["probes"]
    checks = {
        "expected_outcome": (
            reason in rules["allowed_terminations"]
            and evidence["task_status"] == TERMINAL_STATUS.get(reason)
        ),
        "autonomous_navigation_observed": runtime.get("goals_sent", 0) > 0 and len(evidence["odom_xy"]) > 1,
        "stopped_and_map_saved": (
            runtime.get("runtime_stopped") is True and runtime.get("resource_release_safe") is True
            and evidence["final_map"]["image_verified"] is True
        ),
        "map_grew": after - before >= rules["min_map_growth_m2"],
        "scanned_rooms_mapped": all(probes.get(room) == "free" for room in rules.get("free_probes", ())),
        "unseen_rooms_stay_unknown": all(probes.get(room) == "unknown" for room in rules.get("unknown_probes", ())),
    }
    if rules.get("cold_start"):
        checks["started_without_prior_map"] = (
            evidence["map_publishers"] == ["/slam_gmapping"]
            and before <= suite["initial_known_area_limit_m2"]
        )
    if case.get("cancel_after_seconds") is not None or reason == "exploration_budget_elapsed":
        checks["stop_acknowledged"] = runtime.get("cancellation_acknowledged") is True
    if "max_robot_x_m" in rules:
        checks["robot_stayed_outside_closed_room"] = (
            bool(evidence["odom_xy"])
            and max(point[0] for point in evidence["odom_xy"]) <= rules["max_robot_x_m"]
        )
    baselines = []
    matched = {}
    for target_id in rules.get("grounded_during_motion", ()):
        target = suite["targets"][target_id]
        rows = _evidence_for_target(evidence, target, suite["entity_pose_tolerance_m"])
        checks[f"{target_id}_remembered_during_run"] = bool(rows)
        baselines.extend(point for row in rows if (point := _xy(row["camera_pose"])) is not None)
        matched[target_id] = {
            "observation_ids": list(dict.fromkeys(row["observation_id"] for row in rows)),
            "min_error_m": min((_pose_error(row["pose"], target["xy"]) for row in rows), default=None),
        }
    for target_id in rules.get("ungrounded_during_motion", ()):
        rows = _target_rows(evidence, suite["targets"][target_id])
        valid = _evidence_for_target(
            evidence, suite["targets"][target_id], suite["entity_pose_tolerance_m"],
            ungrounded_reason=rules["grounding_reason"],
        )
        checks[f"{target_id}_stored_without_fabricated_pose"] = bool(valid) and all(row["pose"] is None for row in rows)
    for target_id in rules.get("forbid_observed", ()):
        checks[f"{target_id}_not_claimed_behind_boundary"] = not _target_rows(evidence, suite["targets"][target_id])
    if "min_observation_baseline_m" in rules:
        checks["memory_captured_from_different_places"] = any(
            hypot(x - u, y - v) >= rules["min_observation_baseline_m"]
            for x, y in baselines for u, v in baselines
        )
    if rules.get("resume"):
        checks["resumed_same_map"] = (
            source["ros_run_id"] == evidence["ros_run_id"]
            and source["world_scope"] == evidence["world_scope"]
            and source["task_id"] != evidence["task_id"]
            and abs(source["final_map"]["known_area_m2"] - before) <= 0.75
            and source["final_map"]["probes"]["east_room"] == "unknown"
        )
        first_position = evidence["odom_xy"][0] if evidence["odom_xy"] else None
        last_position = source["odom_xy"][-1] if source["odom_xy"] else None
        checks["resumed_from_stop_position"] = bool(
            first_position and last_position
            and hypot(first_position[0] - last_position[0], first_position[1] - last_position[1]) <= 0.20
        )
        target = suite["targets"][rules["prior_target_retained"]]
        old = _evidence_for_target(source, target, suite["entity_pose_tolerance_m"])
        checks["first_task_evidence_survived_resume"] = any(
            row["observation_id"] in evidence["retained_observation_ids"] for row in old
        )
        checks["door_opened_before_resume"] = evidence.get("world_change") == case["world_change"]
    return checks, {
        "initial_known_area_m2": before,
        "final_known_area_m2": after,
        "navigation_goals": runtime.get("goals_sent", 0),
        "termination": reason,
        "memory_evidence": matched,
    }


def grade_level9_case(case, suite, evidence, prior):
    source = prior.get(case.get("source_case"))
    if case["operation"] == "recall":
        checks, metrics = _grade_recall(case, suite, evidence, source)
    else:
        checks, metrics = _grade_explore(case, suite, evidence, source)
    checks = {name: bool(result) for name, result in checks.items()}
    return {"passed": all(checks.values()), "checks": checks, "metrics": metrics}
