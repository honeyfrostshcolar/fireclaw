"""One temporary station session for supervised single-robot Missions.

Only dedicated lab modes mount this handler. The normal observer cannot issue tasks.
The car operator approves a particular station session once. Each exploration
then needs a single-use proposal accepted at that station and fresh heartbeats.
"""
from __future__ import annotations

import hmac
import json
from pathlib import Path
import secrets
import select
import sys
import threading
import time
from typing import Any

from fireclaw_core.evaluation.field_curriculum import Case, catalogue
from fireclaw_core.infra import lab_exploration, vehicle_lab
from fireclaw_core.infra.pairing_setup import _exclusive_vehicle
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.infra.user_setup import _ensure_private_directory, _private_child_directory
from fireclaw_core.infra.vehicle_link import VehicleLink
from fireclaw_core.mission import lab_contract as contract
from fireclaw_core.ros import ros1_lab

SESSION_SECONDS = 900
HEARTBEAT_SECONDS = 1.2
PROPOSAL_SECONDS = 45


class RemoteTask:
    def __init__(self, vehicle, label, command, clock, *, case: Case | None = None,
                 route: contract.Route = (), local_only=False):
        self.vehicle, self.label, self.command = vehicle, label, command
        self.case, self.local_only = case, local_only
        self.route = tuple(case.offsets()) if case else route
        self.mission_id = "lab-" + secrets.token_hex(16)
        self.structured_task = None
        self.advance = threading.Event()
        self.leg = 1
        self.clock = clock
        self.ticket = secrets.token_hex(16)
        self.expires = clock() + PROPOSAL_SECONDS
        self.phase = "proposed"
        self.result: dict[str, Any] = {}
        self.task_id = ""
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.deadline = 0.0
        self.sequence = 0
        self.thread: threading.Thread | None = None

    def permitted(self) -> bool:
        with self.lock:
            if self.clock() >= self.deadline:
                self.cancelled.set()
            return self.sequence > 0 and not self.cancelled.is_set()

    def heartbeat(self, sequence: str) -> None:
        with self.lock:
            if self.clock() >= self.deadline:
                self.cancelled.set()
            if self.cancelled.is_set() or sequence != str(self.sequence + 1):
                return
            self.sequence += 1
            self.deadline = self.clock() + HEARTBEAT_SECONDS

    def authorize(self, vehicle, task_id: str) -> bool:
        if self.task_id or self.vehicle != vehicle or not self.permitted():
            return False
        self.task_id = task_id
        self.phase = "navigating" if self.route else "exploring"
        return True

    def next_leg(self, previous_id):
        if (not previous_id or previous_id != self.task_id or
                self.leg >= len(self.route) or not self.permitted()):
            raise ValueError("Invalid navigation checkpoint")
        # Called only after assess() verified the goal and a complete stop.
        # Heartbeats maintain the session but cannot authorize another leg.
        self.advance.clear()
        self.phase = "checkpoint"
        while not self.advance.wait(.03):
            if not self.permitted():
                return

    def dispatch(self, leg, signature):
        first = self.phase == "proposed"
        expected = 1 if first else self.leg + 1
        if (leg != str(expected) or self.cancelled.is_set() or
                not first and (self.phase != "checkpoint" or not self.permitted())):
            raise ValueError("Unexpected mission dispatch")
        task = contract.leg_task(self.vehicle.robot.robot_id, self.mission_id,
                                 self.route, expected, self.label)
        signature_expected = contract.dispatch_digest(task, self.route, self.case.digest if self.case else "")
        if not signature.isascii() or not hmac.compare_digest(signature_expected, signature):
            raise ValueError("Mission task mismatch")
        self.structured_task = task
        if first:
            self.start()
        else:
            self.leg = expected
            self.task_id = ""
            self.result = {}
            self.phase = "checking"
            self.advance.set()

    def record(self, data):
        # Never return arbitrary ROS output, local paths, maps, or raw sensor data.
        files, guard = data.get("map_files") or {}, data.get("guard") or {}
        self.result = dict(goals=data.get("goals_sent", 0), moved=guard.get("motion_observed") is True,
                           stopped=guard.get("stopped") is True, saved=bool(files),
                           area=(data.get("final_map") or {}).get("known_area_m2"),
                           map_id=Path(files["yaml"]).parent.name if files.get("yaml") else "")
        if guard.get("status") == "not_started" and guard.get("command_sent") is False:
            self.result.update(not_started=True, occupied=bool(data.get("obstruction")))
        if "不足" in guard.get("detail", ""):
            self.result["reason"] = "clearance"
        if guard.get("detail", "").startswith("时间戳异常"):
            self.result["reason"] = "sensor_clock"
        if guard.get("status") == "stop_unconfirmed":
            self.result["reason"] = "stop_unconfirmed"

    def start(self):
        if self.phase != "proposed" or self.clock() >= self.expires or self.cancelled.is_set():
            raise ValueError("Expired or consumed proposal")
        self.phase = "checking"
        self.deadline = self.clock() + HEARTBEAT_SECONDS
        self.thread = threading.Thread(target=self._run, name="lab-exploration")
        self.thread.start()

    def _run(self):
        status = "blocked"
        try:
            # No ROS action before a round trip acknowledging this start.
            while not self.permitted():
                if self.cancelled.wait(0.03):
                    status = "cancelled"
                    return
            if vehicle_lab.load_lab_vehicle(self.vehicle.path) != self.vehicle:
                raise ValueError("车端配置已更改，请重新开始本轮实验。")
            if self.route:
                from fireclaw_core.infra.lab_navigation import run_case
                result = run_case(self)
            else:
                result = lab_exploration.run_exploration(self.vehicle, remote=self)
            status = result["status"]
            print(status, result.get("detail", ""), flush=True)
        except Exception as exc:
            print("实验未完成，请检查车端日志和停车状态。", str(exc), file=sys.stderr, flush=True)
        finally:
            self.cancelled.set()
            self.result = {**self.result, "status": status}
            self.phase = "finished"

    def stop(self):
        self.cancelled.set()
        if self.phase == "proposed":
            self.result = {"status": "cancelled"}
            self.phase = "finished"

    def snapshot(self):
        phase = self.phase
        if phase != "finished" and self.cancelled.is_set():
            phase = "stopping"
        return dict(phase=phase, ticket=self.ticket, task_id=self.task_id, leg=self.leg,
                    mission_id=self.mission_id,
                    result=dict(self.result) if phase in ("checkpoint", "finished") else {})


class LabSession:
    """One car-side grant. Server-side time, identity and action limits are authoritative."""

    def __init__(self, vehicle, *, clock=time.monotonic, acceptance=False, local_only=False, mission=False):
        settings = lab_exploration._settings(vehicle)
        self.vehicle, self.clock = vehicle, clock
        self.acceptance, self.local_only = acceptance, local_only
        self.mission = mission
        self.info = dict(robot_id=vehicle.robot.robot_id, seconds=ros1_lab.EXPLORE_SECONDS,
                         return_seconds=ros1_lab.RETURN_SECONDS,
                         speed=vehicle.inputs["speed"], turn=settings["turn"])
        self.lock = threading.Lock()
        self.secret = self.label = ""
        self.expires = 0.0
        self.approved = False
        self.closed = False
        self.task: RemoteTask | None = None

    def approve(self, label):
        with self.lock:
            if (not label or self.label != label or self.approved or self.closed
                    or self.clock() >= self.expires):
                return False
            self.approved = True
            self.expires = self.clock() + SESSION_SECONDS
            return True

    def close(self):
        with self.lock:
            self.closed = True
            if self.task:
                self.task.stop()

    def expired(self):
        return self.closed or (bool(self.secret) and self.clock() >= self.expires)

    def request(self, body: dict[str, str]) -> dict[str, Any]:
        with self.lock:
            if self.expired():
                raise ValueError("Closed lab session")
            if body == {"action": "join"} and not self.secret:
                self.secret = secrets.token_hex(32)
                self.label = secrets.token_hex(4).upper()
                self.expires = self.clock() + 90
                return dict(session=self.secret, label=self.label, acceptance=self.acceptance,
                            protocol=contract.PROTOCOL, mission=self.mission,
                            profile_revision="sha256:" + self.vehicle.digest,
                            local_only=self.local_only, **self.info)
            secret = body.get("session", "")
            if not self.secret or not secret.isascii() or not hmac.compare_digest(self.secret, secret):
                raise ValueError("Invalid session")
            action = body["action"]
            fields = set(body) - {"action", "session"}
            if action == "leave" and not fields:
                self.closed = True
                if self.task:
                    self.task.stop()
                return {"phase": "closed"}
            if action == "status" and not fields:
                if not self.approved:
                    return {"phase": "pending"}
                return self.task.snapshot() if self.task else {"phase": "ready"}
            if not self.approved:
                raise ValueError("Car approval pending")
            if action == "case" and self.acceptance and fields == {"case_id", "source"}:
                case = catalogue().get(body["case_id"])
                if (not case or case.kind != "navigation" or case.digest != body["source"]
                        or self.task and self.task.phase != "finished"):
                    raise ValueError("Field case unavailable")
                self.task = RemoteTask(self.vehicle, self.label, case.command, self.clock,
                                       case=case, local_only=self.local_only)
                return dict(**self.task.snapshot(), offsets=case.offsets(), case_id=case.number)
            if action == "route" and self.mission and fields == {"points"}:
                if self.task and self.task.phase != "finished":
                    raise ValueError("Already active")
                route = contract.bounded_route(json.loads(body["points"]))
                self.task = RemoteTask(self.vehicle, self.label, "短程导航", self.clock,
                                       route=route, local_only=self.local_only)
                return dict(**self.task.snapshot(), offsets=route)
            if action == "propose" and fields == {"command"}:
                command = body["command"]
                if not (command.strip() and command.isprintable() and len(command) <= 80):
                    raise ValueError("Invalid operator request")
                if self.task and self.task.phase != "finished":
                    raise ValueError("Already active")
                self.task = RemoteTask(self.vehicle, self.label, command, self.clock)
                return self.task.snapshot()
            task = self.task
            if not task or body.get("ticket") != task.ticket:
                raise ValueError("Task mismatch")
            if action == "heartbeat" and fields == {"ticket", "sequence"}:
                task.heartbeat(body["sequence"])
            elif action == "stop" and fields == {"ticket"}:
                task.stop()
            elif (action == "dispatch" and fields == {"ticket", "leg", "signature"} and
                  (task.phase != "proposed" or
                   self.expires - self.clock() > (145 * len(task.route) if task.route else 100))):
                task.dispatch(body["leg"], body["signature"])
            else:
                raise ValueError("Request unavailable")
            return task.snapshot()


def _console(session):
    print("上位机请进入 FireClaw，输入 /lab。车端随时输入 Q 或按 Ctrl+C 停止并关闭。", flush=True)
    shown = ""
    while not session.expired():
        if session.label and not shown:
            shown = session.label
            print(f"已配对上位机申请实验，核对两端标识 {shown}。", flush=True)
            kind = (f"自主探索和 FC 近距离导航验收，每条路线最多 3 段，折返段最多 {ros1_lab.RETURN_SECONDS} 秒，其他段"
                    if session.acceptance else "自主探索，每次")
            if session.mission:
                kind = ("自主探索和上位机规划的近距离导航，每条路线最多 3 段，各点距起点及上一点最多 1 米，"
                        f"折返段最多 {ros1_lab.RETURN_SECONDS} 秒，其他段")
            print(f"本轮仅限 {session.vehicle.robot.robot_id} 号车{kind}最多 {session.info['seconds']} 秒，"
                  f"上限 {session.info['speed']:.2f} m/s、{session.info['turn']:.2f} rad/s。", flush=True)
            print("请确认电量、外廓及平坦隔离场地。须已验证遥控停车能覆盖持续指令、底盘失联能停车，"
                  "全程手持遥控器监护。核对无误输入 Y 授权本轮 15 分钟，其他输入退出。", flush=True)
        if select.select([sys.stdin], [], [], 0.15)[0]:
            key = sys.stdin.readline().strip().lower()
            if key == "y" and session.approve(shown):
                print("上位机已接入，每次任务只在上位机确认。输入 Q 或按 Ctrl+C 停止并退出。", flush=True)
            else:
                return


def serve_remote_lab(vehicle, *, local_only=False, acceptance=False, mission=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("请在实验车交互终端启动，保持窗口打开。")
    if acceptance or mission:
        from fireclaw_core.infra.lab_navigation import navigation_plugin
        navigation_plugin(lab_exploration._settings(vehicle))
        if acceptance:
            catalogue()
    session = LabSession(vehicle, acceptance=acceptance, local_only=local_only, mission=mission)
    root = resolve_fireclaw_runtime_root()
    _ensure_private_directory(root)
    home = _private_child_directory(root, "vehicle-link")
    with _exclusive_vehicle(home):
        link = VehicleLink(home, {}, bind="127.0.0.1" if local_only else "", lab_session=session.request)
        ready = vehicle_lab._run(vehicle, offline=False, jog=False)
        if ready["status"] != "lab_inputs_ready":
            return ready
        print(ready["detail"])
        with link.serving():
            print(f"车端实验窗口  {link.identity.name}  ·  车辆 {vehicle.robot.robot_id}", flush=True)
            if not link.window.paired:
                print(f"首次配对请在上位机输入 /devices，配对码 {link.window.renew()}，5 分钟有效。", flush=True)
            try:
                _console(session)
            except KeyboardInterrupt:
                pass
            finally:
                session.close()
                if session.task and session.task.thread:
                    session.task.thread.join()
    return dict(status="lab_session_closed", detail="本轮上位机实验权限已关闭。")
