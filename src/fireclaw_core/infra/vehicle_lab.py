"""One operator, one local ROS1 test chassis, one non-reusable authorization.

This does not activate a Profile, issue production acceptance evidence or expose
a motion Tool. The ROS worker uses the system interpreter supplied by Noetic.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any, Iterator
from uuid import uuid4

from fireclaw_core.agent.robot_profile import RobotCapabilityProfile
from fireclaw_core.evaluation.artifacts import sha256_file
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.infra.runtime_state import (
    SqliteAuthoritativeRuntimeStore, SqliteEventLedger, SqliteResourceLeaseManager,
)
from fireclaw_core.infra.user_setup import _load_real_profile
from fireclaw_core.ros import ros1_lab
from fireclaw_core.ros.ros1_config import load_ros1_adapter_config


@dataclass(frozen=True)
class LabVehicle:
    robot: RobotCapabilityProfile
    path: Path
    digest: str
    inputs: dict[str, Any]

    @property
    def state_path(self) -> Path:
        memory = self.robot.memory_path
        return memory.with_name(f"{memory.stem}-runtime.sqlite3")


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def load_lab_vehicle(path: Path | None) -> LabVehicle:
    if path is None:
        candidates = list((resolve_fireclaw_runtime_root() / "real").glob("*/fireclaw.real.toml"))
        if len(candidates) != 1:
            raise ValueError("请用 --profile 指定唯一的小车配置文件。")
        path = candidates[0]
    path = path.expanduser()
    if path.is_symlink() or not path.is_file():
        raise ValueError("请选择普通的车端配置文件。")
    digest = sha256_file(path)
    path, robot, deployment = _load_real_profile(path)
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    if (raw["robot"].get("enabled", True) is not True or robot.adapter != "ros1" or not robot.ros1_config
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", robot.robot_id)
            or deployment.deployment_id != robot.robot_id
            or load_ros1_adapter_config(robot.ros1_config).robot_id != robot.robot_id):
        raise ValueError("车端、部署和 ROS1 配置必须指向同一辆启用的小车。")
    # Only locked scratch profiles are eligible. Never downgrade a field profile.
    gateway = raw["robot_gateway"]
    if (gateway.get("dry_run") is not True or gateway.get("runtime_state_path")
            or gateway.get("embodied_runtime_mode") != "real"
            or raw.get("mission", {}).get("embodied_runtime_mode") != "real"
            or raw.get("robot_agent", {}).get("enabled") is not False
            or raw.get("hardware_safety_acceptance", {}).get("profile_reviewed") is not False
            or any(cfg.get("real_exploration_enabled") or cfg.get("real_mutation_enabled")
                   or cfg.get("real_observation_enabled") or cfg.get("real_depth_grounding_enabled")
                   for cfg in deployment.plugin_configs.values())):
        raise ValueError("仅支持向导生成的未解锁小车草稿。工程车辆请使用 hardware-safety。")
    nav = raw["deployment"]["bindings"]["navigation"]
    topics = {key: nav[key] for key in ("scan_topic", "odom_topic", "cmd_vel_topic")}
    frames = {key: nav[key].lstrip("/") for key in ("scan_frame", "odom_frame", "base_frame")}
    if (len(set(topics.values())) != 3 or len(set(frames.values())) != 3
            or not all(re.fullmatch(r"/[a-zA-Z][a-zA-Z0-9_/]*", v) for v in topics.values())
            or not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_/]*", v) for v in frames.values())
            or topics["cmd_vel_topic"].split("/")[-1] != "cmd_vel"):
        raise ValueError("请检查激光、里程计、底盘速度话题及坐标系。")
    footprint = nav["footprint"]
    if (not isinstance(footprint, list) or len(footprint) < 3
            or any(not isinstance(p, list) or len(p) != 2 or
                   any(type(v) not in (int, float) or not math.isfinite(v) for v in p) for p in footprint)
            or any(not min(axis) < 0 < max(axis) for axis in zip(*footprint))):
        raise ValueError("请核对车体轮廓和底盘中心。")
    radius = max(math.hypot(*point) for point in footprint)
    if radius > ros1_lab.MAX_RADIUS or not _positive(nav["max_linear_velocity"]):
        raise ValueError("超出实验小车尺寸范围或线速度配置无效。")
    if sha256_file(path) != digest:
        raise ValueError("检查期间配置已变更，请重新检查。")
    return LabVehicle(robot, path, digest, {
        **topics, **frames, "radius": radius,
        "speed": min(ros1_lab.MAX_SPEED, nav["max_linear_velocity"]),
    })


def _check_admission(leases: SqliteResourceLeaseManager, robot_id: str) -> None:
    if leases.has_unrecovered_operator_stop() or leases.admission_state().get("closed") is not False:
        raise ValueError("该车存在未恢复的停止记录，不能启动实验。")
    if leases.active(robot_id=robot_id):
        raise ValueError("该车已有作业占用资源，不能启动实验。")


@contextmanager
def _worker(vehicle: LabVehicle, *, relay: socket.socket | None = None,
            turn: float = 0.0, course_origin=None, return_leg=False) -> Iterator[socket.socket]:
    # The only communication channel is inherited, never a network listener.
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    fds = (child.fileno(),) if relay is None else (child.fileno(), relay.fileno())
    with parent, child, subprocess.Popen(
        ["/usr/bin/python3", "-s", "-B", ros1_lab.__file__, *map(str, fds)],
        pass_fds=fds, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    ) as process:
        child.close()
        if relay is not None:
            relay.close()
        try:
            parent.settimeout(18.0)
            inputs = dict(vehicle.inputs, explore=relay is not None, turn=turn)
            if course_origin is not None:
                inputs.update(course_origin=course_origin, return_leg=return_leg)
            parent.sendall(json.dumps(inputs, allow_nan=False).encode())
            yield parent
        finally:
            parent.close()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()


def _confirm(vehicle: LabVehicle, driver: str, *, turn: float = 0.0) -> bool:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    code = f"{secrets.randbelow(10000):04d}"
    print(f"将真实驱动 {vehicle.robot.robot_id}  {driver}  {vehicle.inputs['cmd_vel_topic']}")
    if turn:
        print(f"Agent 自主探索一次，最长 {ros1_lab.EXPLORE_SECONDS} 秒。可前进和转弯，禁止倒车。")
        print(f"上限 {vehicle.inputs['speed']:.3f} m/s，{turn:.3f} rad/s。请留足停车距离。")
    else:
        print(f"只向前一次，最高 {vehicle.inputs['speed']:.3f} m/s，非零指令最多 {ros1_lab.JOG_SECONDS} 秒。")
    print("请确认这是轻型实验小车，外形与配置相符，场地平坦隔离，周围及下方无人、无台阶或坑洞。")
    print("现场人员须已验证遥控停车能覆盖持续指令、底盘断联能停车，并手持遥控器随时接管。")
    print("只授权本次操作。Ctrl+C 请求停止，异常时立即用独立遥控器停车。")
    print(f"全部确认后在 45 秒内输入 {code} 并回车，其他输入取消。", flush=True)
    if not select.select([sys.stdin], [], [], 45)[0]:
        return False
    return sys.stdin.readline().strip() == code


def _receive(link: socket.socket) -> dict[str, Any]:
    message = json.loads(link.recv(8192))
    if not isinstance(message, dict) or not isinstance(message.get("status"), str):
        raise ValueError("ROS 检查进程无响应。")
    return message


def _supervise(link: socket.socket, leases: SqliteResourceLeaseManager,
               robot_id: str, operation: str) -> dict[str, Any]:
    deadline = time.monotonic() + ros1_lab.JOG_SECONDS + 6.5
    link.settimeout(0.25)
    while time.monotonic() < deadline:
        held = {item.resource_name for item in leases.active(robot_id=robot_id)
                if item.operation_id == operation}
        if (leases.admission_state().get("closed") is not False
                or not sys.stdin.isatty() or not sys.stdout.isatty()
                or held != {"robot_motion", "local_navigation"}):
            link.sendall(b"stop")
            link.settimeout(4)
            return _receive(link)
        # Monotonic permit expires even if the parent locks up or the terminal dies.
        link.sendall(str(time.monotonic()).encode("ascii"))
        if select.select([link], [], [], 0.04)[0]:
            return _receive(link)
    raise TimeoutError("Lab worker did not confirm the stop.")


def _jog(vehicle: LabVehicle, link: socket.socket, driver: str) -> dict[str, Any]:
    robot = vehicle.robot
    if not _confirm(vehicle, driver):
        return {"status": "cancelled", "detail": "已取消，未授权运动。"}
    if load_lab_vehicle(vehicle.path) != vehicle:
        raise ValueError("车端配置已发生变化，需重新检查。")
    store = SqliteAuthoritativeRuntimeStore(vehicle.state_path, busy_timeout_seconds=0.1)
    leases = SqliteResourceLeaseManager(store)
    events = SqliteEventLedger(store, audit_path=robot.event_path)
    _check_admission(leases, robot.robot_id)
    operation = f"lab-{uuid4().hex}"
    owner = dict(robot_id=robot.robot_id, owner_id="lab-operator", operation_id=operation)
    leases.acquire(**owner, resource_names=("robot_motion", "local_navigation"), ttl_seconds=20)
    try:
        events.append(task_id=operation, session_id=operation, type="lab.jog.confirmed",
                      payload={"robot_id": robot.robot_id, "profile_sha256": vehicle.digest,
                               "driver": driver, "speed": vehicle.inputs["speed"],
                               "max_seconds": ros1_lab.JOG_SECONDS})
        stopped = False
        try:
            try:
                result = _supervise(link, leases, robot.robot_id, operation)
            except KeyboardInterrupt:
                link.sendall(b"stop")
                link.settimeout(4)
                result = _receive(link)
            stopped = result.get("stopped") is True or result.get("command_sent") is False
        finally:
            if not stopped:
                link.close()
                print("未确认停稳，请立即使用独立遥控器停车。已请求冻结运动。", file=sys.stderr)
                leases.close_admission(reason="lab_stop_unconfirmed", task_id=operation,
                                       closed_at=datetime.now(timezone.utc).isoformat())
        events.append(task_id=operation, session_id=operation, type="lab.jog.finished", payload=result)
        return result
    finally:
        leases.release(**owner)


def _run(vehicle: LabVehicle, *, offline: bool, jog: bool, explore: bool = False) -> dict[str, Any]:
    if (jog or explore) and (offline or not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ValueError("运动仅限现场交互终端，不能离线、重定向或自动确认。")
    if offline:
        return {"status": "lab_profile_checked", "detail": "仅检查配置。未连接 ROS，未授权运动。"}
    if vehicle.state_path.exists():
        _check_admission(SqliteResourceLeaseManager(
            SqliteAuthoritativeRuntimeStore(vehicle.state_path, busy_timeout_seconds=0.1),
        ), vehicle.robot.robot_id)
    if explore:
        from fireclaw_core.infra.lab_exploration import run_exploration
        return run_exploration(vehicle)
    with _worker(vehicle) as link:
        result = _receive(link)
        if result["status"] == "lab_inputs_ready" and jog:
            return _jog(vehicle, link, result["driver"])
        return result


def handle_lab(args: argparse.Namespace) -> int:
    if getattr(args, "suite", False):
        from fireclaw_core.evaluation.field_curriculum import inventory, summary
        print(json.dumps(inventory(), ensure_ascii=False) if args.json else "\n".join(summary()))
        return 0
    response = {"kind": "fireclaw.vehicle_lab", "engineering_accepted": False}
    jog = getattr(args, "jog", False)
    try:
        vehicle = load_lab_vehicle(args.profile)
        response["robot_id"] = vehicle.robot.robot_id
        if not args.json:
            print(f"实验小车  {vehicle.robot.robot_id}　仅本次，不更改工程验收或 Agent 权限。", flush=True)
        if getattr(args, "evidence", False):
            from fireclaw_core.evaluation.field_exploration import check_exploration
            with vehicle.path.open("rb") as handle:
                raw = tomllib.load(handle)
            output = raw["plugins"]["config"]["fireclaw.exploration.explore-lite"]["output_dir"]
            memory = raw["robot_gateway"]["embodied_memory_path"]
            response.update(check_exploration(vehicle.robot, memory=Path(memory).expanduser(),
                                              maps=Path(output).expanduser()))
        elif getattr(args, "remote", False) or getattr(args, "acceptance", False) or getattr(args, "mission", False):
            from fireclaw_core.infra.remote_lab import serve_remote_lab
            response.update(serve_remote_lab(vehicle, local_only=args.local_only, acceptance=args.acceptance,
                                             mission=getattr(args, "mission", False)))
        else:
            response.update(_run(vehicle, offline=args.offline, jog=jog, explore=getattr(args, "explore", False)))
    except (KeyboardInterrupt, EOFError):
        response.update(status="interrupted", detail="操作中断，请现场确认停车。")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
            sqlite3.Error, subprocess.SubprocessError) as exc:
        response.update(status="blocked", detail=str(exc) or type(exc).__name__)
    if args.json:
        print(json.dumps(response, ensure_ascii=False))
    else:
        print(response["status"], response.get("detail", ""))
    return 0 if response["status"] in {"lab_profile_checked", "lab_inputs_ready", "jog_stopped", "evidence_linked",
                                      "explore_completed", "lab_session_closed"} else 2
