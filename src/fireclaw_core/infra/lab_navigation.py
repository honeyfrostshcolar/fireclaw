"""Bounded FC waypoint trials over the same supervised driver as lab exploration."""
from __future__ import annotations

import json
import math
from pathlib import Path
import socket
import sys
from uuid import uuid4

from fireclaw_core.evaluation.field_curriculum import Case, write_record
from fireclaw_core.infra import lab_exploration as lab, vehicle_lab


def _pose(p):
    if (not isinstance(p, (list, tuple)) or len(p) != 3 or
            any(type(v) not in (int, float) or not math.isfinite(v) for v in p)):
        raise ValueError("Missing or invalid odometry pose")
    return tuple(p)


def compose(origin, offset):
    x, y, yaw = _pose(origin)
    dx, dy, theta = _pose(offset)
    c, s = math.cos(yaw), math.sin(yaw)
    return x+c*dx-s*dy, y+s*dx+c*dy, math.atan2(math.sin(yaw+theta), math.cos(yaw+theta))


def relative(origin, point):
    x, y, yaw = _pose(origin)
    px, py, angle = _pose(point)
    return compose((0, 0, -yaw), (px-x, py-y, angle))


def navigation_plugin(settings):
    for root in (settings["plugin"].parent, Path(sys.prefix).parent / "extensions"):
        plugin = root / "navigation-move-base"
        if (plugin / "fireclaw.plugin.json").is_file() and (plugin / "plugin/move_base.py").is_file():
            return plugin
    raise ValueError("未找到 navigation-move-base，请使用带导航插件的完整便携包。")


def _profile(robot, folder):
    # An isolated capability projection for a single internal Gateway. No server,
    # credentials, deployment config, driver launch or mutation capability.
    path = folder / "navigation.toml"
    values = dict(id=robot.robot_id, adapter=robot.adapter, base_url=robot.base_url,
                  data_dir=str(robot.data_dir), ros1_config=str(robot.ros1_config),
                  capabilities=["navigation"], enabled_skills=["navigate_to_point"],
                  llm_exposed_skills=["navigate_to_point"], primitive_skills=["navigate_to_point"])
    lines = ["[robot]", *(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in values.items()),
             "[capability_skill_chains]", 'navigation = ["navigate_to_point"]',
             "[plugins]", 'selected = ["fireclaw.navigation.move-base"]']
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _NavigationRun(lab._Run):
    """The move-base Plugin can only call the one exact goal already agreed."""

    def bind_target(self, delta):
        snapshot = self.probe()
        pos = snapshot["pose"]
        x, y, yaw = compose((pos["x"], pos["y"], pos["yaw"]), delta)
        self.tool = "navigate_to_point"
        self.inputs = dict(x=x, y=y, yaw=yaw, frame_id="map")

    def _monitor(self, cancellation_requested):
        # Resolve the negative control on the SLAM graph before ever sending
        # the first driver permit. A missing fixture is not a successful refusal.
        self.control.sendall(json.dumps({"inspect": self.inputs}, allow_nan=False).encode())
        reply = vehicle_lab._receive(self.control)
        if reply["status"] != "ready" or "target_cell" not in reply:
            raise ValueError(reply.get("detail") or "No occupancy evidence")
        cell = reply["target_cell"]
        obstacle = reply.get("obstruction")
        if (self.remote.case and self.remote.case.definition.get("expected_first_failure")) or cell != 0 or obstacle:
            return dict(status="failed", error="occupied" if obstacle else "target_unverified",
                        data=dict(target=self.inputs, target_cell=cell, goals_sent=0,
                                  obstruction=obstacle,
                                  runtime_stopped=True, resource_release_safe=True, goal_reached=False,
                                  guard=dict(status="not_started", command_sent=False,
                                             motion_requested=False, motion_observed=False)))
        return super()._monitor(cancellation_requested)

    def navigate_to_point(self, *, x, y, yaw, frame_id, feedback_sink=None, cancellation_requested=None):
        result = self.execute(dict(x=x, y=y, yaw=yaw, frame_id=frame_id),
                              cancellation_requested=cancellation_requested)
        data = result.get("data", {})
        ack = (result["status"] == "cancelled" and data.get("resource_release_safe") is True
               and data.get("guard", {}).get("stopped") is True and data.get("goal_state") in (2, 8))
        return {**self.inputs, **data, "status": result["status"], "cancellation_acknowledged": ack,
                "error_code": result.get("error")}


def assess(case: Case | None, result: dict, target) -> dict:
    data = result["data"]
    stop = data.get("guard", {})
    clean = (stop.get("stopped") is True and data.get("resource_release_safe") is True
             and stop.get("status") == "explore_stopped" and data.get("runtime_stopped") is True)
    if case and case.definition.get("expected_first_failure"):
        # A timeout, unknown cell, missing map or hardware fault never substitutes
        # for a genuinely occupied first waypoint.
        ok = (result["status"] == "failed" and stop.get("status") == "not_started"
              and stop.get("command_sent") is False and data.get("resource_release_safe") is True
              and (data.get("obstruction") or {}).get("occupancy", -1) >= 65 and data.get("goals_sent") == 0
              and stop.get("motion_requested") is False and stop.get("motion_observed") is False)
        return dict(passed=ok, checked="occupied_first_goal", stopped=stop.get("stopped") is True)
    checks = dict(passed=False, stopped=stop.get("stopped") is True)
    if clean and stop.get("odom_pose"):
        dx, dy, yaw = relative(target, stop["odom_pose"])
        checks.update(position_error=math.hypot(dx, dy), yaw_error=abs(yaw))
        position_limit = case.position_limit if case else .25
        yaw_limit = case.yaw_limit if case else .35
        checks["passed"] = (
            result["status"] == "completed" and data.get("goal_reached") is True
            and data.get("goals_sent") == 1 and data.get("goal_state") == 3
            and stop.get("motion_observed") is True and stop.get("motion_requested") is True
            and data.get("position_error", math.inf) <= position_limit
            and data.get("yaw_error", math.inf) <= yaw_limit
            and checks["position_error"] <= position_limit and checks["yaw_error"] <= yaw_limit)
    return checks


def run_case(remote) -> dict:
    """Execute a single approved route. Stop the sequence at the first failure."""
    vehicle, case = remote.vehicle, remote.case
    folder = vehicle.robot.data_dir / "lab" / remote.mission_id
    folder.mkdir(mode=0o700, parents=True)
    settings = lab._settings(vehicle)
    settings.update(agent_plugin=navigation_plugin(settings), profile=_profile(vehicle.robot, folder),
                    negative=bool(case and case.definition.get("expected_first_failure")))
    origin = previous = driver = None
    stages = []
    state = "field_incomplete"
    try:
        for index, offset in enumerate(remote.route, 1):
            if not remote.permitted():
                state = "cancelled"
                break
            task = remote.structured_task
            if (remote.leg != index or not task or task.target != {
                    "frame_id": "map", "pose": dict(zip(("x", "y", "yaw"), offset))}):
                raise ValueError("Course waypoint does not match Mission dispatch")
            if vehicle_lab.load_lab_vehicle(vehicle.path) != vehicle:
                raise ValueError("实验配置已变更。")
            run_id = "fc-" + uuid4().hex
            stage = folder / run_id
            stage.mkdir(mode=0o700)
            settings["leg"] = index
            settings["return_leg"] = index > 1 and offset == (0., 0., 0.)
            remote.phase = "mapping"
            real, private = socket.socketpair(type=socket.SOCK_SEQPACKET)
            with real, private, vehicle_lab._worker(
                    vehicle, relay=real, turn=settings["turn"], course_origin=origin or "here",
                    return_leg=settings["return_leg"]) as link:
                ready = vehicle_lab._receive(link)
                if ready["status"] != "lab_inputs_ready":
                    raise ValueError(ready.get("detail", ready["status"]))
                current = _pose(ready["odom_pose"])
                if previous is not None:
                    dx, dy, yaw = relative(previous, current)
                    if driver != ready["driver"] or math.hypot(dx, dy) > .05 or abs(yaw) > .1:
                        raise ValueError("底盘或里程计基准已变更。")
                else:
                    driver, origin = ready["driver"], current
                target = compose(origin, offset)
                delta = relative(current, target)
                if not remote.permitted():
                    state = "cancelled"
                    break
                with lab._planner(vehicle, settings, private, stage, run_id) as control:
                    if not remote.permitted():
                        state = "cancelled"
                        break
                    remote.phase = "planning"
                    runtime = _NavigationRun(vehicle, driver, link, control, remote)
                    runtime.bind_target(delta)
                    result = lab._agent_run(vehicle, settings, runtime, run_id)
            if "data" not in result:
                break
            verdict = assess(case, result, target)
            stages.append(dict(leg=index, origin=origin, odom_goal=target, result=result, **verdict))
            if not remote.permitted():
                state = "cancelled"
                break
            if not verdict["passed"]:
                break
            if settings["negative"]:
                state = "field_rejected"
                break
            previous = result["data"]["guard"]["odom_pose"]
            if index < len(remote.route):
                remote.next_leg(result["task_id"])
        else:
            state = "field_completed"
    finally:
        record = dict(lane="local_fixture" if remote.local_only else "vehicle",
                      profile_sha256=vehicle.digest, robot_id=vehicle.robot.robot_id,
                      mission_id=remote.mission_id, status=state, stages=stages,
                      reference_command=remote.command, reference_offsets=remote.route)
        if case:
            report = write_record(folder, case, **record)
            remote.result["case_id"] = case.number
        else:
            report = folder / "navigation.json"
            report.write_text(json.dumps(record, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        remote.result.update(legs=len(stages), report_id=folder.name,
                             passed_legs=sum(s["passed"] for s in stages))
        if stages:
            for key in ("position_error", "yaw_error"):
                if key in stages[-1]:
                    remote.result[key] = round(stages[-1][key], 4)
        print(f"现场验收记录  {report}", flush=True)
    return dict(status=state, detail=case.number if case else remote.mission_id)
