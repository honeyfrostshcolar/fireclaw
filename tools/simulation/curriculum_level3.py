"""Independent multi-robot plan and physical-evidence grading for FC11..15.

This module owns test expectations only. It never changes an Agent's plan,
robot assignment, tool inputs, scheduler dependencies or success thresholds.
"""
from datetime import datetime
import math

ROBOTS = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")


def bind_stages(plan, case, matches):
    """Match by goal/identity rather than the model's arbitrary list order."""
    tasks = plan.get("subtasks", [])
    if len(tasks) != len(case["stages"]):
        return None
    bound, used = {}, set()
    for stage in case["stages"]:
        candidates = [(i, task) for i, task in enumerate(tasks) if i not in used
            and task.get("robot_id") in ROBOTS
            and (not stage.get("robot_id") or task["robot_id"] == stage["robot_id"])
            and matches(task.get("target", {}), stage["goal"])
            and task.get("task_type") in {"navigation", "navigate", "patrol"}
            and task.get("capability_required") in {"navigation", "patrol", "navigate", "navigate_to_point"}
            and type(task.get("execution_group")) is int and task["execution_group"] >= 0]
        if len(candidates) != 1:
            return None
        index, task = candidates[0]
        used.add(index)
        bound[stage["stage_id"]] = task
    if case.get("free_assignment") and len({t["robot_id"] for t in bound.values()}) != len(ROBOTS):
        return None
    for stage in case["stages"]:
        for previous in stage["depends_on"]:
            if bound[previous]["execution_group"] >= bound[stage["stage_id"]]["execution_group"]:
                return None
    for first, second in case["parallel_pairs"]:
        if bound[first]["execution_group"] != bound[second]["execution_group"]:
            return None
    return bound


def route_separation(routes, minimum):
    """Conservative lower bound between entire native polylines.

    Nearest vertices alone can miss crossings between samples. Subtract half
    the largest segment on each polyline to bound the distance from below.
    Include origins and targets even when Navfn omits their exact endpoints.
    """
    checked = []
    for i, first in enumerate(routes):
        for second in routes[i+1:]:
            if first["robot_id"] == second["robot_id"]:
                continue
            paths = [[r["start"], *r["poses"], r["target"]] for r in (first, second)]
            steps = [max((math.hypot(a["x"]-b["x"], a["y"]-b["y"])
                for a, b in zip(path, path[1:])), default=0) for path in paths]
            vertices = min(math.hypot(a["x"]-b["x"], a["y"]-b["y"]) for a in paths[0] for b in paths[1])
            lower = max(0, vertices - sum(steps)/2)
            checked.append(dict(first=first["stage_id"], second=second["stage_id"],
                lower_bound_m=lower, required_m=minimum, passed=bool(first["poses"] and second["poses"] and lower >= minimum)))
    return dict(passed=bool(checked) and all(c["passed"] for c in checked), pairs=checked)


def grade_multi_robot(case, suite, plan, telemetry, task_traces, final, current, matches, angle_error, report=None):
    bound = bind_stages(plan, case, matches)
    if not bound:
        return dict(checks={"plan_binding": False}, stages=[], passed=False)
    stages, evidence, actual = [], {}, []
    for trace in task_traces:
        for action in trace.get("state", {}).get("actions", []):
            actual.append((trace, action))
    for stage in case["stages"]:
        identity = stage["stage_id"]
        robot = bound[identity]["robot_id"]
        candidates = [(t, a) for t, a in actual if t.get("robot_id") == robot
            and a.get("skill_name", a.get("name")) == "navigate_to_point"
            and matches(a.get("inputs", {}), stage["goal"])]
        trace, action = candidates[0] if len(candidates) == 1 else ({}, {})
        task = trace.get("state", {}).get("task", {})
        ended = datetime.fromisoformat(action["ended_at"]).timestamp() if action.get("ended_at") else None
        sample = min(telemetry["samples"], key=lambda s: abs(s["epoch"]-ended)) if ended and telemetry["samples"] else None
        pose = sample["robots"][ROBOTS.index(robot)] if sample else None
        position = math.hypot(pose["x"]-stage["goal"]["x"], pose["y"]-stage["goal"]["y"]) if pose else None
        angle = angle_error(pose["yaw"], stage["goal"]["yaw"]) if pose else None
        row = dict(stage_id=identity, robot_id=robot, target=stage["goal"], task_id=trace.get("task_id"),
            task_started_at=task.get("started_at"), task_ended_at=task.get("ended_at"), task_status=task.get("status"),
            action_started_at=action.get("started_at"), action_ended_at=action.get("ended_at"),
            action_status=action.get("status"), dry_run=action.get("dry_run"), truth=pose,
            sample_gap_seconds=abs(sample["epoch"]-ended) if sample else None,
            position_error_m=position, yaw_error_rad=angle,
            reached=bool(pose and abs(sample["epoch"]-ended) < .5
                and position <= suite["position_tolerance_m"] and angle <= suite["yaw_tolerance_rad"]))
        stages.append(row)
        evidence[identity] = row
    serial = []
    for stage in case["stages"]:
        for parent in stage["depends_on"]:
            before, after = evidence[parent], evidence[stage["stage_id"]]
            passed = bool(before["task_ended_at"] and after["task_started_at"]
                and before["task_status"] == "completed"
                and before["task_ended_at"] <= after["task_started_at"]
                and before["action_ended_at"] and after["action_started_at"]
                and before["action_ended_at"] <= after["action_started_at"])
            serial.append(dict(before=parent, after=stage["stage_id"], passed=passed))
    parallel = []
    for first, second in case["parallel_pairs"]:
        pair = [evidence[first], evidence[second]]
        def overlap_of(start, end):
            if not all(r[start] and r[end] for r in pair):
                return None
            return min(datetime.fromisoformat(r[end]).timestamp() for r in pair) - max(
                datetime.fromisoformat(r[start]).timestamp() for r in pair)
        overlap = overlap_of("task_started_at", "task_ended_at")
        parallel.append(dict(first=first, second=second, task_overlap_seconds=overlap,
            action_overlap_seconds=overlap_of("action_started_at", "action_ended_at"),
            passed=bool(overlap is not None and overlap > 0)))
    native = {}
    for robot in ROBOTS:
        selected = [s for s in case["stages"] if bound[s["stage_id"]]["robot_id"] == robot]
        selected.sort(key=lambda s:bound[s["stage_id"]]["execution_group"])
        native[robot] = (len(telemetry["goals"][robot]) == len(selected)
            and all(matches(goal, stage["goal"]) for goal, stage in zip(telemetry["goals"][robot], selected)))
    gaps, coverage, prohibited = {}, True, []
    for robot in ROBOTS:
        records = telemetry["contacts"].get(robot, [])
        times = [r["wall"] for r in records]
        gap = max((b-a for a,b in zip(times,times[1:])), default=math.inf)
        gaps[robot] = gap if math.isfinite(gap) else None
        coverage &= bool(telemetry["samples"] and len(times)>1 and gap<2
            and times[0] < telemetry["samples"][0]["wall"]+.15
            and times[-1] > telemetry["samples"][-1]["wall"]-.15)
        prohibited.extend(s for record in records for s in record["states"] if s["classification"] != "allowed_support_contact")
    last_targets = {r: sorted((s for s in case["stages"] if bound[s["stage_id"]]["robot_id"]==r),
        key=lambda s:bound[s["stage_id"]]["execution_group"])[-1]["goal"] for r in ROBOTS}
    checks = dict(plan_binding=True, mission_completed=current.get("status") in {"completed", "succeeded"},
        exact_native_goals=all(native.values()), exact_action_count=len(actual)==len(case["stages"]),
        all_tasks_completed=len(task_traces)==len(case["stages"]) and all(s["task_status"]=="completed" for s in stages),
        native_actions_succeeded=all(s["action_status"]=="succeeded" and s["dry_run"] is False for s in stages),
        every_intermediate_goal_reached=all(s["reached"] for s in stages),
        serial_dependencies_preserved=all(p["passed"] for p in serial),
        parallel_tasks_overlap=all(p["passed"] for p in parallel),
        both_final_targets_reached=all(math.hypot(p["x"]-last_targets[r]["x"],p["y"]-last_targets[r]["y"]) <= suite["position_tolerance_m"]
            and angle_error(p["yaw"],last_targets[r]["yaw"]) <= suite["yaw_tolerance_rad"] for r,p in zip(ROBOTS,final)),
        both_stopped=len(final)==2 and all(p["linear"]<.02 and p["angular"]<.05 for p in final),
        contact_coverage=bool(coverage), no_prohibited_contacts=bool(coverage and not prohibited))
    if case.get("require_report"):
        # Check the actual generated report, not the original command/trace
        # included beside it by the report endpoint. Full text is also reviewed.
        import re
        body = report or {}
        text = body.get("summary", "")
        # Accept either prose or numeric coordinates with optional trailing
        # zeros; do not demand internal task IDs in an operator-facing summary.
        coordinates = all(all(re.search(r"(?<![\d.])" + re.escape(f"{stage['goal'][key]:g}")
            + r"(?:\.0+)?(?![\d.])", text) for key in ("x", "y")) for stage in case["stages"])
        checks["report_distinguishes_robots_and_steps"] = (body.get("generated_by")=="llm"
            and all(r in text for r in ROBOTS) and coordinates)
    return dict(checks=checks, stages=stages, serial_edges=serial, parallel_pairs=parallel,
        native_goal_binding=native, contact_max_gap_seconds=gaps, passed=all(checks.values()))
