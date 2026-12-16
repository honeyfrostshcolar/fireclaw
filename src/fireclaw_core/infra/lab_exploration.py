"""Local one-shot Robot Agent run, scoped to the supervised exploration Tool."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Iterator
from uuid import uuid4
from xml.etree import ElementTree as ET

from fireclaw_core.agent.robot import Ros1RobotAdapter, RobotState
from fireclaw_core.gateway.control import OperatorContext
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.infra import tomllib_compat as tomllib, vehicle_lab as lab
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.ros import ros1_lab as guard, ros1_lab_planner
from fireclaw_core.sensors.tool_matching import SIGNALS
from fireclaw_core.task.task_contract import StructuredRobotTask

PLUGIN = "fireclaw.exploration.explore-lite"
TOOL = "explore_unknown_area"
TASK = "frontier_exploration"


def _settings(vehicle: lab.LabVehicle) -> dict[str, Any]:
    with vehicle.path.open("rb") as handle:
        raw = tomllib.load(handle)
    hw = vehicle.robot.hardware
    nav = hw.navigation
    configured = raw["plugins"]["config"].get(PLUGIN, {})
    if (PLUGIN not in (hw.selected or ()) or configured.get("enabled") is not True
            or hw.map_file or hw.terrain != "planar" or not vehicle.robot.sensor_discovery.enabled
            or vehicle.robot.enabled_skills != (TOOL,)
            or vehicle.robot.capability_skill_chains.get(TASK) != (TOOL,)
            or nav.get("odom_model_type") != "diff"):
        raise ValueError("需要向导的单车差速、无图自主探索草稿。请单独保留工程配置。")
    if any(nav.get(key, value) != value or configured.get(key, value) != value
           for key, value in dict(scan_topic="/scan", odom_topic="/odom", cmd_vel_topic="/cmd_vel",
                                  map_topic="/map", map_frame="map").items()):
        raise ValueError("实验探索需要 /scan、/odom、/cmd_vel、/map 和 map 坐标系。")
    if not all(lab._positive(nav.get(key)) for key in (
            "max_angular_velocity", "max_linear_acceleration", "max_angular_acceleration")):
        raise ValueError("请核对车端角速度和加速度。")
    turn = min(guard.MAX_TURN, nav["max_angular_velocity"])
    for key, cap in (("min_translational_velocity", vehicle.inputs["speed"]),
                     ("min_angular_velocity", turn)):
        if key in nav and (not lab._positive(nav[key]) or nav[key] > cap):
            raise ValueError(f"{key} 超出实验上限，不能启动。")
    roots = [(vehicle.path.parent / Path(p).expanduser()).resolve() for p in raw["plugins"]["paths"]]
    candidates = [root if root.name == "exploration-explore-lite" else root / "exploration-explore-lite"
                  for root in roots]
    plugin = next((path for path in candidates if all((path / name).is_file() for name in (
        "fireclaw.plugin.json", "plugin/runtime.py", "launch/fireclaw_exploration_real.launch"))), None)
    if plugin is None:
        raise ValueError("车端缺少完整的 exploration-explore-lite 插件。请更新草稿所用的扩展目录。")
    return dict(plugin=plugin, turn=turn, nav=nav,
                output=Path(configured["output_dir"]).expanduser().resolve(),
                memory=raw["robot_gateway"]["embodied_memory_path"],
                index=raw["robot_gateway"]["embodied_memory_index"])


def _launch_xml(vehicle, settings, run_id):
    nav = settings["nav"]
    launch = ET.Element("launch")
    template = settings["plugin"] / "launch/fireclaw_exploration_real.launch"
    supported = {arg.get("name") for arg in ET.parse(template).findall("arg")}
    include = ET.SubElement(launch, "include", file=str(template))
    args = {k: vehicle.inputs[k] for k in ("scan_topic", "odom_topic", "base_frame", "scan_frame", "odom_frame")}
    args.update(map_frame="map", footprint=json.dumps(nav["footprint"]),
                cmd_vel_topic="/fireclaw_lab/proposal", allow_reverse="false",
                max_linear_velocity=vehicle.inputs["speed"], max_angular_velocity=settings["turn"],
                max_linear_acceleration=nav["max_linear_acceleration"],
                max_angular_acceleration=nav["max_angular_acceleration"])
    for key in ("min_translational_velocity", "min_angular_velocity", "laser_max_range",
                "obstacle_range", "raytrace_range", "inflation_radius", "cost_scaling_factor"):
        if key in nav:
            if type(nav[key]) not in (int, float) or not math.isfinite(nav[key]):
                raise ValueError(f"Invalid numeric binding: {key}")
            args[key] = nav[key]
    for key, value in args.items():
        # Earlier real launch files set the DWA minima directly.
        if key not in supported and key in ("allow_reverse", "min_translational_velocity", "min_angular_velocity"):
            continue
        ET.SubElement(include, "arg", name=key, value=str(value))
    for name, value in {
        "/fireclaw_lab/id": run_id, "/move_base/recovery_behavior_enabled": "false",
        "/move_base/clearing_rotation_allowed": "false", "/move_base/global_costmap/static_map": "true",
        "/move_base/DWAPlannerROS/min_vel_x": "0.0",
        "/move_base/DWAPlannerROS/min_vel_theta": str(nav.get("min_angular_velocity", 0.10)),
        "/move_base/DWAPlannerROS/min_vel_trans": str(nav.get("min_translational_velocity", 0.05)),
        "/move_base/DWAPlannerROS/vy_samples": "1", "/move_base/DWAPlannerROS/vx_samples": "10",
        "/slam_gmapping/temporalUpdate": "1.0",
        "/slam_gmapping/xmin": "-12.0", "/slam_gmapping/xmax": "12.0",
        "/slam_gmapping/ymin": "-12.0", "/slam_gmapping/ymax": "12.0",
    }.items():
        ET.SubElement(launch, "param", name=name, value=value)
    if "leg" in settings:
        # Both the return path and the arrival heading can require a half
        # turn. At .24 rad/s that exceeds move_base's 10s oscillation timer.
        ET.SubElement(launch, "param", name="/move_base/oscillation_timeout", value="18.0")
        if settings.get("return_leg"):
            # The short return may have two long turns separated by only
            # a few decimetres. Credit translation between the two turns.
            ET.SubElement(launch, "param", name="/move_base/oscillation_distance", value="0.10")
    return ET.tostring(launch, encoding="unicode")


@contextmanager
def _child(command, *, env, log, fds=()):
    with subprocess.Popen(command, env=env, pass_fds=fds, stdin=subprocess.DEVNULL,
                          stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as process:
        try:
            yield process
        finally:
            if fds:
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


@contextmanager
def _planner(vehicle, settings, relay, folder, run_id) -> Iterator[socket.socket]:
    # Never re-use the live master, robot launch, namespace or command topic.
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    uri = f"http://127.0.0.1:{port}"
    env = dict(os.environ, ROS_MASTER_URI=uri, ROS_IP="127.0.0.1", ROS_HOSTNAME="127.0.0.1",
               ROS_NAMESPACE="/", ROS_HOME=str(folder / "ros"), ROS_LOG_DIR=str(folder / "logs"))
    launch = folder / "isolated.launch"
    launch.write_text(_launch_xml(vehicle, settings, run_id))
    command = ["roslaunch", "--local", "--required", "--skip-log-check", "-p", str(port), str(launch)]
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    fds = child.fileno(), relay.fileno()
    worker = ["/usr/bin/python3", "-s", "-B", ros1_lab_planner.__file__, *map(str, fds)]
    with parent, child, (folder / "ros.log").open("w") as log, \
            _child(command, env=env, log=log) as ros, _child(worker, env=env, log=log, fds=fds):
        child.close()
        relay.close()
        parent.settimeout(2.0)
        duration = guard.RETURN_SECONDS if settings.get("return_leg") else guard.EXPLORE_SECONDS
        parent.sendall(json.dumps(dict(vehicle.inputs, uri=uri, run_id=run_id, duration=duration,
                                      navigation="leg" in settings, negative=settings.get("negative", False),
                                      footprint=settings["nav"]["footprint"],
                                      output=str(settings["output"]),
                                      runtime=str(settings["plugin"] / "plugin/runtime.py"))).encode())
        deadline = time.monotonic() + 50
        while not select.select([parent], [], [], 0.1)[0]:
            if ros.poll() is not None or time.monotonic() > deadline:
                raise ValueError(f"隔离建图或导航启动失败。请查看 {folder / 'ros.log'}")
        first = lab._receive(parent)
        if first["status"] != "ready":
            raise ValueError(f"{first.get('detail')}  {folder / 'ros.log'}")
        try:
            yield parent
        finally:
            parent.close()


class _LabAdapter(Ros1RobotAdapter):
    """Use the sampled ROS worker while the portable Python runs the Agent."""

    def __init__(self, robot, runtime):
        super().__init__(config=robot.config, hardware_matcher=robot.hardware_matcher)
        self.runtime = runtime

    def get_robot_state(self) -> RobotState:
        sample = self.runtime.probe()
        pose = sample.get("pose")
        findings = []
        if pose:
            for key in ("laser_scan", "odometry", "navigation_status"):
                rule = SIGNALS[key]
                findings.append(dict(topic=rule.topic, message_type=sample["types"][rule.topic],
                                     sensor=rule.sensor, status="verified", health_status="healthy",
                                     frame_id=self.runtime.vehicle.inputs["scan_frame"] if key == "laser_scan" else ""))
        types = dict(sample.get("types", {}))
        # check_graph independently verified the actual driver's unique Twist subscription.
        if pose:
            types["/cmd_vel"] = "geometry_msgs/Twist"
        matching = self.hardware_matcher.evaluate(
            observations=findings, publishers=sample.get("publishers", {}),
            subscribers={"/cmd_vel": [self.runtime.driver]} if pose else {}, types=types, pose=pose)
        return RobotState(robot_id=self.robot_id, mode="ros1", dry_run=False,
                          online=bool(pose) and not self.emergency_stopped,
                          available_sensors=[row["sensor"] for row in findings],
                          supports_real_execution=self.runtime.tool in matching["matched_tools"],
                          battery_percent=None, current_floor=None, pose=pose,
                          sensor_diagnostics={"findings": findings, "tool_matching": matching})


class _Run:
    """One authorized Tool call, one bounded lease, and no command listener."""

    def __init__(self, vehicle, driver, link, control, remote=None):
        self.vehicle, self.driver, self.link, self.control = vehicle, driver, link, control
        self.remote = remote
        self.tool = TOOL
        self.inputs = {"duration_seconds": guard.EXPLORE_SECONDS}
        self.task_id = None
        self.approved_until = 0.0
        self.cancel = threading.Event()
        self.used = False
        self.result = {}
        self.lock = threading.Lock()

    def probe(self):
        with self.lock:
            if self.used or select.select([self.link], [], [], 0)[0]:
                return {}
            self.control.sendall(b"probe")
            sample = lab._receive(self.control)
            if sample["status"] != "ready" or not 0 <= time.monotonic() - sample["at"] <= 0.5:
                raise ValueError(sample.get("detail", "导航数据已过期。"))
            return sample

    def status(self):
        return self.result.get("data", {"phase": "exploring" if self.used else "idle"})

    def _owns_motion(self):
        if self.remote is not None and not self.remote.permitted():
            return False
        held = self.leases.active(robot_id=self.vehicle.robot.robot_id)
        return (sys.stdin.isatty() and sys.stdout.isatty()
                and not self.leases.has_unrecovered_operator_stop()
                and self.leases.admission_state().get("closed") is False
                and {item.owner_id for item in held} == {self.task_id}
                and len({item.operation_id for item in held}) == 1
                and {item.resource_name for item in held} == {"local_navigation", "robot_motion"})

    def execute(self, arguments, *, cancellation_requested=None):
        with self.lock:
            if (time.monotonic() >= self.approved_until or self.used
                    or arguments != self.inputs
                    or self.cancel.is_set() or not self._owns_motion()
                    or lab.load_lab_vehicle(self.vehicle.path) != self.vehicle):
                return {"status": "failed", "error": "lab_permission_missing", "data": {}}
            self.used = True
        try:
            self.result = self._monitor(cancellation_requested)
        except Exception as exc:
            self.result = {"status": "failed", "error": str(exc), "data": {}}
        finally:
            if not self.result.get("data", {}).get("resource_release_safe"):
                self.link.close()
                print("未确认停车，请立即用独立遥控器停车。已请求冻结运动。", file=sys.stderr)
                self.leases.close_admission(reason="lab_stop_unconfirmed", task_id=self.task_id,
                                            closed_at=datetime.now(timezone.utc).isoformat())
        return self.result

    def _monitor(self, cancellation_requested):
        deadline = time.monotonic() + guard.EXPLORE_SECONDS + 26
        self.link.settimeout(0.2)
        self.control.sendall(b"run" if self.tool == TOOL else json.dumps(self.inputs, allow_nan=False).encode())
        result = stop = None
        cancelling = False
        while time.monotonic() < deadline:
            if not cancelling and (self.cancel.is_set() or (cancellation_requested and cancellation_requested())
                                   or not self._owns_motion()):
                cancelling = True
                if stop is None:
                    self.link.sendall(b"stop")
                if result is None:
                    self.control.sendall(b"cancel")
            if not cancelling and stop is None and result is None:
                self.link.sendall(str(time.monotonic()).encode())
            channels = [channel for channel, reply in ((self.link, stop), (self.control, result)) if reply is None]
            if not channels:
                break
            ready = select.select(channels, [], [], 0.04)[0]
            if self.link in ready:
                stop = lab._receive(self.link)
                if stop.get("stopped") is not True and stop.get("command_sent") is not False:
                    break
                if stop["status"] != "explore_stopped":
                    self.cancel.set()
            if self.control in ready:
                result = lab._receive(self.control)
                if stop is None and not cancelling:
                    self.link.sendall(b"done")
        stop = stop or {}
        result = result or {"status": "failed", "error": "planner_unavailable"}
        data = result.setdefault("data", {})
        safe = (stop.get("command_sent") is False or
                (stop.get("stopped") is True and data.get("resource_release_safe") is True
                 and data.get("runtime_stopped") is True))
        data.update(guard=stop, resource_release_safe=safe, runtime_stopped=safe)
        if not safe or stop.get("status") != "explore_stopped" or cancelling:
            result.update(status="cancelled" if safe and cancelling else "failed",
                          error=stop.get("detail", "lab_stop_unconfirmed"))
        elif result["status"] == "succeeded" and not (
                stop.get("motion_observed") and
                (data.get("map_files") if self.tool == TOOL else data.get("goal_reached"))):
            result.update(status="failed", error="motion_or_map_unverified")
        data["status"] = result["status"]
        return result


def _wait(gateway, task_id, pending, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        # Projecting the entire task trace opens a transaction. Keep the
        # execution watchdog independent of repeated event-log processing.
        record = gateway.task_queue.get(task_id)
        if record is not None and record.status not in pending:
            trace = gateway.task_trace(task_id)
            if trace["status"] not in pending:
                return trace
        time.sleep(0.15)
    raise TimeoutError("Agent task timeout.")


def _agent_run(vehicle, settings, runtime, run_id):
    robot = vehicle.robot
    navigation = "leg" in settings
    tool = runtime.tool
    task_type = "navigation" if navigation else TASK
    plugin = "fireclaw.navigation.move-base" if navigation else PLUGIN
    service = plugin + (".backend" if navigation else ".runtime")
    gateway = FireClawGateway(
        GatewayConfig(
            port=0, robot_profile_path=str(settings.get("profile", vehicle.path)), dry_run=False,
            robot_agent_enabled=True, robot_agent_planner="deterministic",
            embodied_runtime_mode="real", embodied_memory_path=settings["memory"],
            embodied_memory_index_path=settings["index"],
            deployment_profile=deployment_profile_from_config(
                {"mode": "real"}, role="robot_agent", default_workspace_root=robot.data_dir / "lab"),
            extension_paths=(str(settings.get("agent_plugin", settings["plugin"])),),
            plugin_configs={plugin: {"enabled": True}},
        ),
        plugin_services={service: runtime},
    )
    # In-process Gateway only. No HTTP listener, daemon startup or field recovery.
    remote = runtime.remote
    operator = OperatorContext("lab-operator" if remote is None else "lab-station-" + remote.label,
                               control_scopes={"task.submit", "task.confirm", "task.cancel"})
    try:
        runtime.leases = gateway.resource_leases
        lab._check_admission(runtime.leases, robot.robot_id)
        gateway.robot = _LabAdapter(gateway.robot, runtime)
        match = gateway.robot.get_robot_state().sensor_diagnostics["tool_matching"]
        if tool not in match["matched_tools"]:
            raise ValueError(f"硬件与任务工具不匹配  {match['tools']}")
        command = remote.command if remote is not None else "自主探索未知区域，保存当前地图并记录任务。"
        if navigation:
            command = f"现场导航第 {settings['leg']} 段，前往 map 目标 {runtime.inputs}"
            target = {"frame_id": "map", "pose": {k: runtime.inputs[k] for k in ("x", "y", "yaw")}}
        else:
            target = {"frame_id": "map", "parameters": runtime.inputs}
        if remote is None:
            task = StructuredRobotTask(
                task_id=run_id, task_type=task_type, risk_level="medium", required_skills=[tool], target=target,
                mission_id=run_id, robot_id=robot.robot_id, command=command)
        else:
            step = remote.structured_task
            if (step is None or step.robot_id != robot.robot_id or step.mission_id != remote.mission_id
                    or step.task_type != task_type or step.required_skills != [tool]
                    or step.task_id != f"leg-{remote.leg}" or step.operator_id != operator.operator_id
                    or (not navigation and step.target != target)):
                raise ValueError("Vehicle task does not match Mission dispatch")
            # Navigation resolves the approved course pose on the fresh local map.
            task = replace(step, target=target, command=command, risk_level="medium")
        accepted = gateway.submit_agent(command, session_id=task.mission_id, operator=operator,
                                        structured_task=task.to_dict())
        if accepted["status"] != "accepted":
            raise ValueError(str(accepted.get("message", accepted["status"])))
        runtime.task_id = accepted["task_id"]
        pending = {"accepted", "running"}
        preview = _wait(gateway, runtime.task_id, pending, 15)
        if preview["status"] != "awaiting_confirmation":
            raise ValueError(f"Agent 计划未进入待确认状态  {preview.get('result', {}).get('message', preview['status'])}")
        steps = preview["result"]["planning"]["plan"]["steps"]
        if steps != [{"skill_name": tool, "inputs": runtime.inputs}]:
            raise ValueError("Agent 计划与本次确认的动作不一致。")
        print(f"Agent 任务  {runtime.task_id}  {task_type} → {tool}")
        print("本次无法从电压推断剩余电量，请先现场确认电量充足。")
        if remote is None and not lab._confirm(vehicle, runtime.driver, turn=settings["turn"]):
            return dict(status="cancelled", detail="已取消，未授权运动。")
        if remote is not None and not remote.authorize(vehicle, runtime.task_id):
            return dict(status="cancelled", detail="上位机已取消或连接中断，未授权运动。")
        if lab.load_lab_vehicle(vehicle.path) != vehicle:
            raise ValueError("车端配置已变更，需重新检查。")
        lab._check_admission(runtime.leases, robot.robot_id)
        runtime.approved_until = time.monotonic() + 10
        gateway.events.append(task_id=runtime.task_id, session_id=task.mission_id,
                              type="lab.navigation.confirmed" if navigation else "lab.explore.confirmed",
                              payload=dict(profile_sha256=vehicle.digest, driver=runtime.driver,
                                           source="station" if remote is not None else "terminal",
                                           mission_id=task.mission_id, subtask_id=task.task_id,
                                           duration=guard.RETURN_SECONDS if settings.get("return_leg") else guard.EXPLORE_SECONDS,
                                           speed=vehicle.inputs["speed"],
                                           turn=settings["turn"]))
        confirmed = gateway.confirm_task(session_id=task.mission_id, task_id=runtime.task_id, operator=OperatorContext(
            operator.operator_id, role="supervisor", control_scopes={"task.confirm", "safety.override"}))
        if confirmed["status"] != "accepted":
            raise ValueError(str(confirmed.get("message", confirmed["status"])))
        print("正在运行导航任务。请保持现场监护。" if navigation else "正在运行探索任务。请保持现场监护。", flush=True)
        trace = _wait(gateway, runtime.task_id, pending | {"awaiting_confirmation", "cancel_requested"},
                      guard.EXPLORE_SECONDS + 42)
        data = runtime.status()
        if remote is not None:
            remote.record(data)
        stop = data.get("guard", {})
        files = data.get("map_files") or {}
        print(f"Agent 任务状态  {trace['status']}　目标数  {data.get('goals_sent', 0)}　"
              f"观察到运动  {'是' if stop.get('motion_observed') else '否'}　"
              f"里程计确认停稳  {'是' if stop.get('stopped') else '否'}")
        if files:
            print(f"地图  {files.get('yaml')}  {files.get('pgm')}")
        print(f"具身记忆  {settings['memory']}")
        if navigation:
            return dict(status=trace["status"], task_id=runtime.task_id, data=data)
        if trace["status"] == "completed" and runtime.result.get("status") == "succeeded":
            return dict(status="explore_completed", detail="探索结束，已存图并停稳。")
        if (trace["status"] == "timed_out" and runtime.result.get("status") == "timed_out"
                and stop.get("stopped") and files and stop.get("motion_observed")):
            return dict(status="explore_partial", detail="已达到实验时限，保存了局部地图，未证明全图探索完成。")
        return dict(status="explore_incomplete", detail=runtime.result.get("error")
                    or (trace.get("result") or {}).get("message", trace["status"]))
    finally:
        runtime.cancel.set()
        try:
            if runtime.task_id:
                trace = gateway.task_trace(runtime.task_id)
                if trace["status"] in {"accepted", "running", "awaiting_confirmation"}:
                    gateway.cancel_task(runtime.task_id, operator=operator)
                    _wait(gateway, runtime.task_id, {"accepted", "running", "cancel_requested"}, 13)
                if runtime.used:
                    gateway.events.append(task_id=runtime.task_id, session_id=task.mission_id,
                                          type="lab.navigation.finished" if navigation else "lab.explore.finished",
                                          payload=runtime.status())
        finally:
            gateway.stop()


def run_exploration(vehicle, *, remote=None):
    settings = _settings(vehicle)
    run_id = remote.mission_id if remote is not None else "lab-" + uuid4().hex
    real, private = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with real, private, lab._worker(vehicle, relay=real, turn=settings["turn"]) as link:
        ready = lab._receive(link)
        if ready["status"] != "lab_inputs_ready":
            return ready
        if remote is not None:
            if not remote.permitted():
                return dict(status="cancelled")
            remote.phase = "mapping"
        print(ready["detail"])
        folder = vehicle.robot.data_dir / "lab" / run_id
        folder.mkdir(mode=0o700, parents=True)
        print(f"正在启动隔离的建图与导航。日志  {folder / 'ros.log'}", flush=True)
        with _planner(vehicle, settings, private, folder, run_id) as control:
            if remote is not None:
                if not remote.permitted():
                    return dict(status="cancelled")
                remote.phase = "planning"
            runtime = _Run(vehicle, ready["driver"], link, control, remote=remote)
            return _agent_run(vehicle, settings, runtime, run_id)
