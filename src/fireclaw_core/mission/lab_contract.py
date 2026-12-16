"""Closed, portable projection of a single paired vehicle's Mission capabilities.

The station and vehicle independently derive the same ordered tasks. The wire
format never accepts arbitrary Tool names, ROS commands, or planner text as code.
"""
from __future__ import annotations

from hashlib import sha256
import json
import math

from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
from fireclaw_core.ros.ros1_lab import EXPLORE_SECONDS
from fireclaw_core.task.task_contract import structured_task_from_mission_subtask

PROTOCOL = "fireclaw.lab.mission.v1"
EXPLORATION = "frontier_exploration"
CHAINS = {EXPLORATION: ("explore_unknown_area",), "navigation": ("navigate_to_point",)}
Point = tuple[float, float, float]
Route = tuple[Point, ...]


def digest(value) -> str:
    raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + sha256(raw.encode()).hexdigest()


def bounded_route(points) -> Route:
    if not isinstance(points, (list, tuple)) or not 1 <= len(points) <= 3:
        raise ValueError("Expected one to three waypoints")
    route = []
    previous = (0., 0.)
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != 3 or
                any(type(v) not in (int, float) or not math.isfinite(v) for v in point)):
            raise ValueError("Invalid waypoint")
        x, y, yaw = map(float, point)
        if (math.hypot(x, y) > 1 or math.dist(previous, (x, y)) > 1 or abs(yaw) > math.pi
                or (x, y) == previous):
            raise ValueError("Waypoint outside the supervised course")
        route.append((x, y, yaw))
        previous = (x, y)
    return tuple(route)


def mission_plan(robot_id: str, command: str, route: Route) -> MissionPlan:
    """The preview map is a course frame anchored once at the initial odometry."""
    if not route:
        step = MissionSubtask(
            robot_id, "自主探索建图", None, EXPLORATION, node_id="leg-1", task_type=EXPLORATION,
            target={"frame_id": "map", "parameters": {"duration_seconds": EXPLORE_SECONDS}})
        return MissionPlan(EXPLORATION, command, [step])
    return MissionPlan("navigation", command, [
        MissionSubtask(robot_id, f"前往第 {index+1} 个确认点", None, "navigation",
                       execution_group=index, node_id=f"leg-{index+1}", task_type="navigation",
                       target={"frame_id": "map", "pose": dict(x=x, y=y, yaw=yaw)})
        for index, (x, y, yaw) in enumerate(route)
    ])


def leg_task(robot_id: str, mission_id: str, route: Route, leg: int, label: str):
    """Reconstruct only the leased step. The car alone can bind its live map pose."""
    plan = mission_plan(robot_id, "", route)
    if not 1 <= leg <= len(plan.subtasks):
        raise ValueError("Invalid mission leg")
    return structured_task_from_mission_subtask(
        mission_id=mission_id, subtask=plan.subtasks[leg-1],
        operator_id="lab-station-" + label, capability_skill_chains=CHAINS)


def dispatch_digest(task, route: Route, source: str) -> str:
    return digest([PROTOCOL, source, route, task.mission_id, task.robot_id, task.operator_id,
                   task.task_id, task.task_type, task.required_skills, task.constraints, task.target])

