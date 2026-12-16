"""Mission Agent planning and execution through a paired, supervised lab link."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from uuid import uuid4

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.control import ControlPolicy, OperatorContext
from fireclaw_core.infra import ai_setup
from fireclaw_core.infra.user_setup import _private_child_directory
from fireclaw_core.mission import lab_contract as contract
from fireclaw_core.mission.completion_contract import TaskTypeDefinition
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_plan_validator import MissionPlanValidator
from fireclaw_core.mission.mission_planner import MissionPlanner
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.mission_scheduler import MissionSchedulerConfig
from fireclaw_core.mission.plan_artifact import (
    PlanArtifactError, PlanArtifactStore, assess_plan_risk, validate_plan_2d, validate_plan_target_binding,
)
from fireclaw_core.task.task_contract import StructuredRobotTask


def _registry(robot_id, navigation):
    capabilities = (contract.EXPLORATION,) + (("navigation",) if navigation else ())
    return RobotRegistry([RobotRegistryEntry(robot_id, "https://paired.invalid", capabilities)])


def _exploration():
    seconds = contract.EXPLORE_SECONDS
    return TaskTypeDefinition(
        task_type=contract.EXPLORATION, allowed_capabilities=(contract.EXPLORATION,),
        success_skills=contract.CHAINS[contract.EXPLORATION], default_timeout_seconds=seconds + 42,
        recovery_policy="abort", risk_level="medium", parameters_only=True,
        description=(f"自主探索并保存地图。仅使用一个节点，target 只包含 frame_id=map 和 "
                     f"parameters.duration_seconds={seconds}。不指定目标坐标。"),
        parameters_schema={"type": "object", "properties": {
            "duration_seconds": {"type": "integer", "minimum": seconds, "maximum": seconds}},
            "required": ["duration_seconds"], "additionalProperties": False})


def _presence(online):
    return dict(online=online, last_seen_at=datetime.now(timezone.utc).isoformat())


def plan_request(text, settings, info, client, notice) -> contract.Route | None:
    """Run normal deliberation without giving the provider a vehicle endpoint or credentials."""
    navigation = info.get("mission") is True
    if client.call("status")["phase"] not in ("ready", "finished"):
        raise ValueError("Vehicle not ready to plan")
    alias = "lab_robot"
    planner = ai_setup.build_planner(
        planner_type="llm", provider_base_url=settings.base_url,
        provider_api_key=settings.api_key, model=settings.model)
    try:
        planner.task_type_registry.register(_exploration())
        agent = MissionAgent(registry=_registry(alias, navigation), planner=planner,
                             embodied_runtime_mode="real")
        result = agent.deliberate_preview(
            text, mission_id="preview-" + uuid4().hex, presence={alias: _presence(True)},
            available_robot_ids={alias})
        if result.status != "proposed" or not result.planning_result or not result.planning_result.plan:
            if result.status in ("answered", "clarification_required"):
                notice(ai_setup.display(result.message, settings.api_key))
            else:
                notice("没有得到可执行的单车计划，请核对任务、坐标和模型工具调用能力。")
            return None
        plan = result.planning_result.plan
        if (plan.command != text or not plan.subtasks or
                validate_plan_target_binding(plan, task_type_registry=agent.task_type_registry)):
            raise ValueError("Unbound lab plan")
        points = []
        previous = -1
        for step in plan.subtasks:
            group = step.execution_group
            if (step.robot_id != alias or step.floor is not None or step.belief_requirements
                    or type(group) is not int or group <= previous):
                raise ValueError("Expected ordered tasks on one vehicle")
            previous = group
            if step.task_type == step.capability_required == contract.EXPLORATION:
                expected = contract.mission_plan(alias, text, ()).subtasks[0].target
                if len(plan.subtasks) != 1 or step.target != expected or re.search(r"[0-9]", text):
                    raise ValueError("Invalid exploration plan")
                return ()
            target = step.target
            if (not navigation or step.task_type != "navigation" or step.capability_required != "navigation"
                    or set(target) != {"frame_id", "pose"} or target["frame_id"] != "map"):
                raise ValueError("Unsupported lab task")
            pose = target["pose"]
            if set(pose) - {"x", "y", "yaw", "frame_id"} or pose.get("frame_id", "map") != "map":
                raise ValueError("Unsupported waypoint")
            points.append((pose["x"], pose["y"], pose.get("yaw", 0.)))
        route = contract.bounded_route(points)
        # Generic target binding proves each coordinate occurs in the request.
        # The single-car course also requires exact point order and cardinality.
        if not _ordered_points(text, route):
            raise ValueError("Waypoints changed or omitted")
        return route
    finally:
        planner.plugin_host.dispose()


def _ordered_points(text, route):
    number = r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))"
    matches = list(re.finditer(r"[（(]\s*" + number + r"\s*[,，]\s*" + number + r"\s*[)）]", text))
    if len(matches) != len(route):
        return False
    for index, (match, (x, y, yaw)) in enumerate(zip(matches, route)):
        end = matches[index+1].start() if index+1 < len(matches) else len(text)
        headings = re.findall(r"(?:yaw|朝向)\s*[为=:：]?\s*" + number, text[match.end():end], re.I)
        if (tuple(map(float, match.groups())) != (x, y) or len(headings) > 1
                or (float(headings[0]) if headings else 0.) != yaw):
            return False
    return True


class LabSubagentClient:
    """Expose one signed-in car ticket to MissionScheduler, one dispatch per stopped leg."""

    def __init__(self, client, info, proposal, route, case, stop, progress):
        self.client, self.info, self.route = client, info, route
        self.ticket = proposal["ticket"]
        self.mission_id = proposal["mission_id"]
        self.source = case.digest if case else ""
        self.stop, self.progress = stop, progress
        self.sequence = self.leg = 0
        self.phase = "proposed"
        self.traces = {}
        self.result = None
        self.error = None

    def check_presence(self, entry):
        reply = self.client.call("status")
        return _presence(entry.robot_id == self.info["robot_id"] and self._matches(reply)
                         and reply["phase"] in ("proposed", "checkpoint") and not self.stop.is_set())

    def _matches(self, reply):
        return reply.get("ticket") == self.ticket and reply.get("mission_id") == self.mission_id

    def submit_task(self, entry, *, structured_task, **kwargs):
        task = StructuredRobotTask.from_dict(structured_task)
        leg = self.leg + 1
        expected = contract.leg_task(self.info["robot_id"], self.mission_id, self.route, leg, self.info["label"])
        if (self.stop.is_set() or entry.robot_id != expected.robot_id
                or self.phase != ("proposed" if leg == 1 else "checkpoint")
                or contract.dispatch_digest(task, self.route, self.source)
                != contract.dispatch_digest(expected, self.route, self.source)):
            raise ValueError("Mission dispatch rejected")
        reply = self.client.call("dispatch", ticket=self.ticket, leg=str(leg),
                                 signature=contract.dispatch_digest(task, self.route, self.source))
        if not self._matches(reply) or reply["leg"] != leg or reply["phase"] not in {
                "checking", "mapping", "planning", "navigating", "exploring", "stopping", "finished"}:
            raise ValueError("Dispatch acknowledgement mismatch")
        self.leg, self.phase = leg, "checking"
        return dict(status="accepted", task_id=task.task_id)

    def get_task_trace(self, entry, task_id):
        if entry.robot_id != self.info["robot_id"]:
            raise ValueError("Wrong robot")
        if task_id in self.traces:
            return self.traces[task_id]
        if self.error or task_id != f"leg-{self.leg}" or self.result is not None:
            raise ValueError("Unexpected task trace")
        try:
            if self.stop.is_set():
                reply = self.client.call("stop", ticket=self.ticket)
            else:
                self.sequence += 1
                reply = self.client.call("heartbeat", ticket=self.ticket, sequence=str(self.sequence))
            if not self._matches(reply) or reply["leg"] != self.leg:
                raise ValueError("Trace mismatch")
            phase = reply["phase"]
            if phase != self.phase:
                self.progress(phase, self.leg)
                self.phase = phase
            if phase not in ("finished", "checkpoint"):
                return dict(status="running", task_id=task_id)
            data = reply["result"]
            if phase == "checkpoint":
                if self.leg >= len(self.route) or not reply["task_id"] or data.get("stopped") is not True:
                    raise ValueError("Invalid waypoint feedback")
                status = "completed"
            else:
                self.result = data
                status = {"cancelled": "cancelled", "explore_partial": "timed_out",
                          "blocked": "blocked"}.get(data["status"], "failed")
                if (data.get("stopped") is True and reply["task_id"] and
                        ((not self.route and data["status"] == "explore_completed" and data.get("saved"))
                         or (self.route and data["status"] == "field_completed" and
                             data.get("passed_legs") == self.leg == len(self.route)))):
                    status = "completed"
            trace = dict(task_id=task_id, status=status,
                         result=dict(status=status, gateway_task_id=reply["task_id"], feedback=data))
            self.traces[task_id] = trace
            return trace
        except Exception as exc:
            # The scheduler can translate a failed trace read into a lost task.
            # Latch it here as well so no later poll can resume the heartbeat.
            self.error = exc
            self.stop.set()
            raise

    def cancel_task(self, entry, task_id, *, operator=None):
        if entry.robot_id != self.info["robot_id"] or task_id != f"leg-{self.leg}":
            raise ValueError("Unexpected cancellation")
        self.stop.set()
        return self.client.call("stop", ticket=self.ticket)

    def confirm_task(self, *args, **kwargs):
        raise ValueError("Only the vehicle may confirm the bound Robot Agent plan")

    def get_events(self, entry, task_id=None, limit=100):
        return []


class LabMission:
    """A one-use, operator-confirmed plan. No server or industrial deployment is started."""

    def __init__(self, root: Path, link: LabSubagentClient, command: str, *, clock=None):
        self.link = link
        info = link.info
        robot_id = info["robot_id"]
        if not re.fullmatch(r"lab-[0-9a-f]{32}", link.mission_id):
            raise ValueError("Invalid lab mission identifier")
        self.path = _private_child_directory(_private_child_directory(root, "lab-missions"), link.mission_id)
        self.operator = OperatorContext("lab-station-" + info["label"],
                                        control_scopes={"mission.plan", "mission.submit", "mission.read", "mission.cancel"})
        self.agent = MissionAgent(
            registry=_registry(robot_id, bool(info.get("mission") or info.get("acceptance"))),
            operator=self.operator, control_policy=ControlPolicy(), subagent_client=link, planner=MissionPlanner(),
            mission_registry=JsonlMissionRegistry(self.path / "mission.jsonl"),
            mission_scheduler_config=MissionSchedulerConfig(poll_interval_seconds=.2, group_timeout_seconds=145),
            profile_skill_chains_by_robot={robot_id: contract.CHAINS}, embodied_runtime_mode="real")
        plan = contract.mission_plan(robot_id, command, link.route)
        registry = self.agent.task_type_registry
        registry.register(_exploration())
        if validate_plan_2d(plan, task_type_registry=registry) or MissionPlanValidator().validate(plan, self.agent.registry):
            raise ValueError("Invalid vehicle mission")
        self.store = PlanArtifactStore(self.path / "plan.jsonl", clock=clock)
        self.bindings = dict(operator_id=self.operator.operator_id, session_id=link.mission_id,
                             robot_ids=[robot_id], runtime_epoch=info["label"])
        self.issued = self.store.issue(
            plan, **self.bindings, runtime_mode="real", profile_revision=info["profile_revision"],
            readiness_revision=contract.digest([info, link.mission_id, link.source, link.route]),
            risk_level=assess_plan_risk(plan, runtime_mode="real"), ttl_seconds=45,
            required_approvals=[{"kind": "lab_vehicle_session", "status": "approved", "scope": "paired_station"},
                                {"kind": "operator_plan_confirmation", "status": "required", "scope": "plan_once"},
                                {"kind": "runtime_safety_gate", "status": "required_at_dispatch",
                                 "scope": "each_physical_tool"}])

    def cancel_preview(self):
        self.store.invalidate_pending(self.issued.record.artifact_id, reason="operator_cancelled")
        self.link.client.call("stop", ticket=self.link.ticket)

    def execute_confirmed(self):
        record = self.issued.record
        consumed = self.store.consume(
            self.issued.token, artifact_id=record.artifact_id, plan_digest=record.plan_digest,
            status_version=record.status_version, **self.bindings, mission_id=self.link.mission_id)
        status = "blocked"
        try:
            result = self.agent.execute_sealed_plan(
                consumed.plan(), session_id=self.link.mission_id, operator=self.operator.to_dict(),
                artifact_id=record.artifact_id, plan_digest=record.plan_digest)
            if self.link.error:
                raise self.link.error
            status = result["status"]
            return result
        finally:
            self.store.record_execution(record.artifact_id, execution_status=status,
                                        failed=status not in ("completed", "succeeded"))

