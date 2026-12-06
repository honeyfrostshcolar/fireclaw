from __future__ import annotations

import hashlib
import json
import re
from urllib import request
from urllib.error import HTTPError

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision,
)
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlanningResult,
    MissionSubtask,
)
from fireclaw_core.mission.plan_artifact import PlanArtifactError, PlanArtifactStore
from fireclaw_core.mission.runtime_identity import GatewayRuntimeIdentity
from fireclaw_core.mission.conversation import ConversationHistory
from fireclaw_core.mission.mission_memory import MissionMemoryStore


class _Planner:
    def __init__(self) -> None:
        self.calls = 0

    def plan(self, command, *, context):
        self.calls += 1
        robot = context.available_robots[0]
        return MissionPlanningResult(
            status="planned",
            message="Plan created by canonical planner.",
            intent="search",
            plan=MissionPlan(
                intent="search",
                command=command,
                subtasks=[
                    MissionSubtask(
                        robot_id=robot.robot_id,
                        command="在当前地图坐标 (2.0, 1.5) 搜索受困人员",
                        floor=None,
                        capability_required="victim_search",
                        target={
                            "frame_id": "map",
                            "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
                        },
                    )
                ],
            ),
        )


class _RelativePosePlanner:
    def __init__(self) -> None:
        self.calls = 0

    def plan(self, command, *, context):
        self.calls += 1
        robot = context.available_robots[0]
        live_pose = context.state_snapshot["robots"][0].get("pose")
        if live_pose is None:
            live_pose = {"x": 0.0, "y": 0.0, "yaw": 0.0}
        pose = {axis: live_pose[axis] for axis in ("x", "y", "yaw")}
        return MissionPlanningResult(
            status="planned",
            message="已绑定当前实时位姿。",
            intent="navigation",
            plan=MissionPlan(
                intent="navigation",
                command=command,
                subtasks=[
                    MissionSubtask(
                        robot_id=robot.robot_id,
                        command="返回现在的位置",
                        floor=None,
                        capability_required="navigation",
                        target={"frame_id": "map", "pose": pose},
                    )
                ],
            ),
        )


class _RelativeDefaultYawPlanner:
    def __init__(self) -> None:
        self.calls = 0

    def plan(self, command, *, context):
        self.calls += 1
        robot = context.available_robots[0]
        live_pose = context.state_snapshot["robots"][0]["pose"]
        return MissionPlanningResult(
            status="planned",
            message="已生成未指定朝向的相对目标。",
            intent="navigation",
            plan=MissionPlan(
                intent="navigation",
                command=command,
                subtasks=[
                    MissionSubtask(
                        robot_id=robot.robot_id,
                        command="返回现在的位置",
                        floor=None,
                        capability_required="navigation",
                        target={
                            "frame_id": "map",
                            # Simulate the planner/schema default. The host
                            # must replace this with live yaw before sealing.
                            "pose": {
                                "x": live_pose["x"],
                                "y": live_pose["y"],
                                "yaw": 0.0,
                            },
                        },
                    )
                ],
            ),
        )


class _ClarifyingPlanner:
    supports_mission_deliberation = True

    def __init__(self) -> None:
        self.requests = []

    def decide(self, request):
        self.requests.append(request)
        clarifications = request.planner_context.operator_clarifications
        if not clarifications:
            return MissionDeliberationDecision.clarify(
                "我没有地图候选点证据。请提供 map 坐标 (x, y) 和期望 yaw。",
                reason_code="navigation_target_required",
            )
        answer = clarifications[-1]["answer"]
        match = re.search(
            r"[（(]\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*"
            r"(-?\d+(?:\.\d+)?)\s*[)）].*?yaw\s*=\s*"
            r"(-?\d+(?:\.\d+)?)",
            answer,
        )
        if match is None:
            return MissionDeliberationDecision.clarify(
                "仍缺少可解析的 map 坐标和 yaw，请按 (x, y), yaw=value 提供。",
                reason_code="navigation_target_format_invalid",
            )
        x, y, yaw = (float(value) for value in match.groups())
        robot = request.planner_context.available_robots[0]
        return MissionDeliberationDecision.propose(MissionPlanningResult(
            status="planned",
            message="已根据操作员澄清生成导航计划。",
            intent="navigation",
            plan=MissionPlan(
                intent="navigation",
                command=request.command,
                subtasks=[MissionSubtask(
                    robot_id=robot.robot_id,
                    command=f"前往 map 坐标 ({x}, {y})",
                    floor=None,
                    capability_required="navigation",
                    target={
                        "frame_id": "map",
                        "pose": {"x": x, "y": y, "yaw": yaw},
                    },
                )],
            ),
        ))


class _Client:
    def check_presence(self, entry):
        return {"robot_id": entry.robot_id, "online": True, "state": {}}


class _RunManager:
    def __init__(self) -> None:
        self.calls = []

    def submit_preplanned(self, plan, **kwargs):
        self.calls.append((plan, kwargs))
        return {
            "status": "accepted",
            "mission_id": kwargs["mission_id"],
            "run_id": kwargs["mission_id"],
            "run_status": "queued",
            "plan_artifact_id": kwargs["artifact_id"],
            "plan_digest": kwargs["plan_digest"],
            "plan_source": "sealed_plan_artifact",
        }

    def shutdown(self, *, wait=False):
        return None


def _readiness(state: dict[str, object]):
    def evidence(value, source="test-readiness", freshness="fresh"):
        return {
            "value": value,
            "source": source,
            "freshness": freshness,
            "observed_at": "2026-08-20T00:00:00+00:00",
            "evidence_id": "sha256:test",
        }

    robot_value = {
        "status": state.get("robot_status", "online"),
        "last_seen_at": state.get("last_seen_at", "first"),
        "declared_capabilities": ["victim_search", "navigation"],
    }
    robot_state = state.get("robot_state")
    if isinstance(robot_state, dict):
        robot_value["state"] = {"robot_state": dict(robot_state)}
    return {
        "observations": {
            "admission_phase": evidence(state.get("phase", "ready")),
            "admission_safe_state": evidence(state.get("safe_state", "operational")),
            "reason_code": evidence(state.get("reason_code", "ready")),
        },
        "robot_readiness": [
            {
                "robot_id": "robot-1",
                "readiness": evidence(
                    robot_value,
                    source=state.get("robot_source", "robot_gateway_state_probe"),
                    freshness=state.get("freshness", "fresh"),
                ),
            }
        ],
    }


def _gateway(
    tmp_path,
    *,
    mode="simulation",
    state=None,
    store=None,
    planner=None,
):
    profile = tmp_path / "active-profile.toml"
    profile.write_text("[robot]\nrobot_id = 'robot-1'\n", encoding="utf-8")
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    identity = GatewayRuntimeIdentity.create(
        runtime_mode=mode,
        active_profile_path=profile,
        profile_sha256=digest,
        robot_id="robot-1",
    )
    registry = RobotRegistry(
        [
            RobotRegistryEntry(
                robot_id="robot-1",
                base_url="http://robot-1.local:8765",
                capabilities=("victim_search", "navigation"),
            )
        ]
    )
    planner = planner or _Planner()
    client = _Client()
    agent = MissionAgent(
        registry=registry,
        planner=planner,
        subagent_client=client,
    )
    run_manager = _RunManager()
    mutable_state = state if state is not None else {}
    gateway = MissionGateway(
        MissionGatewayConfig(port=0),
        mission_agent=agent,
        registry=registry,
        subagent_client=client,
        runtime_identity=identity,
        plan_artifact_store=store,
        plan_readiness_provider=lambda: _readiness(mutable_state),
        mission_run_manager=run_manager,
        runtime_epoch="test-runtime-epoch",
    )
    return gateway, planner, run_manager, profile, mutable_state


def _confirmation(preview):
    return {
        "artifact_id": preview["artifact_id"],
        "plan_token": preview["plan_token"],
        "plan_digest": preview["plan_digest"],
        "status_version": preview["status_version"],
        "session_id": preview["session_id"],
        "robot_ids": preview["robot_ids"],
        "operator_confirmed": True,
    }


def _json_request(base_url, path, payload):
    req = request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_preview_uses_canonical_planner_and_confirm_executes_same_plan(tmp_path):
    gateway, planner, manager, _, _ = _gateway(tmp_path)

    preview = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    confirmed = gateway.confirm_plan(
        _confirmation(preview),
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert preview["status"] == "preview_ready"
    assert preview["steps"] == [
        {
            "index": 1,
            "node_id": "task-1",
            "robot_id": "robot-1",
            "command": "在当前地图坐标 (2.0, 1.5) 搜索受困人员",
            "capability_required": "victim_search",
            "execution_group": 0,
            "target": {
                "frame_id": "map",
                "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
            },
            "risk_level": "medium",
        }
    ]
    assert planner.calls == 1
    assert len(manager.calls) == 1
    queued_plan, queued_bindings = manager.calls[0]
    assert queued_plan.to_dict() == preview["plan"]
    assert queued_bindings["plan_digest"] == preview["plan_digest"]
    assert confirmed["plan_source"] == "sealed_plan_artifact"
    assert confirmed["artifact_status"] == "consumed"


def test_preview_runtime_rejects_invented_pose_without_creating_artifact(tmp_path):
    gateway, planner, manager, _, _ = _gateway(tmp_path)

    result = gateway.plan_mission(
        "随便往前走到一个没有障碍物的地方",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert result["status"] == "blocked"
    assert result["preview_created"] is False
    assert result["reason_code"] == "invalid_plan_proposal"
    assert planner.calls == 1
    assert manager.calls == []


def test_confirmation_receipt_precedes_readiness_recheck_and_consumption(tmp_path, monkeypatch):
    import time
    gateway, _, _, _, _ = _gateway(tmp_path)
    preview = gateway.plan_mission('前往坐标 (2.0, 1.5) 搜索受困人员', operator=DEFAULT_LOCAL_OPERATOR)
    original = gateway._current_plan_readiness

    def slow_readiness():
        time.sleep(.03)
        return original()

    monkeypatch.setattr(gateway, '_current_plan_readiness', slow_readiness)
    result = gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)
    timing = result['confirmation_timing']
    assert timing['server_received_at'] < timing['artifact_consumed_at'] <= timing['completed_at']
    assert timing['stages_ms']['readiness_recheck'] >= 25
    assert timing['total_ms'] >= sum(timing['stages_ms'].values()) - .01
    link = gateway.conversation_history._messages[-1].content['content']
    assert link['confirmation_received_at'] == timing['server_received_at']


def test_planning_worker_completion_wakes_sse_writer_without_heartbeat_wait(tmp_path):
    import io
    import time
    from types import SimpleNamespace
    gateway, _, _, _, _ = _gateway(tmp_path)
    handler = SimpleNamespace(client_address=('127.0.0.1', 1), wfile=io.BytesIO(),
        send_response=lambda status: None, send_header=lambda *args: None, end_headers=lambda: None)
    started = time.monotonic()
    gateway._stream_planning_events(handler, run_planning=lambda sink: {'status': 'preview_ready'})
    assert time.monotonic() - started < .8
    assert b'planning.result' in handler.wfile.getvalue()


def test_relative_pose_preview_freezes_live_pose_across_confirmation(tmp_path):
    pose = {"x": -1.95, "y": -0.50, "yaw": 0.0, "frame_id": "map"}
    gateway, planner, manager, _, state = _gateway(
        tmp_path,
        planner=_RelativePosePlanner(),
        state={"robot_state": {"pose": pose}},
    )

    preview = gateway.plan_mission(
        "返回现在的位置",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert preview["status"] == "preview_ready"
    assert preview["plan"]["subtasks"][0]["target"]["pose"] == {
        "x": pose["x"],
        "y": pose["y"],
        "yaw": pose["yaw"],
    }
    timing = preview["planning_timing"]
    assert "stages" in timing
    assert "by_stage_ms" in timing
    assert any(item["stage"] == "readiness" for item in timing["stages"])
    assert any(
        item["stage"] == "plan_artifact_seal"
        for item in timing["stages"]
    )
    assert planner.calls == 1

    gateway.confirm_plan(
        _confirmation(preview),
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert len(manager.calls) == 1

    # “现在的位置” means the pose observed while interpreting the command. The
    # sealed preview must retain that operator-approved coordinate even if
    # localization changes while the operator is reading the preview.
    second = gateway.plan_mission(
        "返回现在的位置",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    frozen_target = second["plan"]["subtasks"][0]["target"]
    state["robot_state"] = {
        "pose": {"x": -1.0, "y": -0.5, "yaw": 0.0, "frame_id": "map"}
    }
    gateway.confirm_plan(
        _confirmation(second),
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert len(manager.calls) == 2
    assert manager.calls[1][0].subtasks[0].target == frozen_target
    assert manager.calls[1][0].subtasks[0].target["pose"]["x"] == pose["x"]


def test_relative_pose_preview_binds_default_yaw_before_sealing(tmp_path):
    pose = {"x": -1.95, "y": -0.50, "yaw": 0.4, "frame_id": "map"}
    planner = _RelativeDefaultYawPlanner()
    gateway, _, manager, _, _ = _gateway(
        tmp_path,
        planner=planner,
        state={"robot_state": {"pose": pose}},
    )

    preview = gateway.plan_mission(
        "返回现在的位置",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert preview["status"] == "preview_ready"
    assert preview["plan"]["subtasks"][0]["target"]["pose"]["yaw"] == 0.4
    assert any(
        item["stage"] == "relative_target_binding"
        and item.get("bound_target_count") == 1
        for item in preview["planning_timing"]["stages"]
    )

    gateway.confirm_plan(
        _confirmation(preview),
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert len(manager.calls) == 1
    assert manager.calls[0][0].subtasks[0].target["pose"]["yaw"] == 0.4


def test_relative_pose_preview_without_map_pose_fails_closed(tmp_path):
    gateway, planner, manager, _, _ = _gateway(
        tmp_path,
        planner=_RelativePosePlanner(),
    )

    result = gateway.plan_mission(
        "返回现在的位置",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert result["status"] == "blocked"
    assert result["preview_created"] is False
    assert any(
        "not bound to an explicit coordinate" in error
        for error in result["validation_errors"]
    )
    assert planner.calls == 1
    assert manager.calls == []


def test_llm_clarification_answer_resumes_same_safe_preview_dialogue(tmp_path):
    planner = _ClarifyingPlanner()
    gateway, _, manager, _, _ = _gateway(tmp_path, planner=planner)

    question = gateway.plan_mission(
        "随便往前走到一个没有障碍物的地方",
        target_robot="robot-1",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert question["status"] == "clarification_required"
    assert question["preview_created"] is False
    assert question["reason_code"] == "navigation_target_required"
    assert "地图候选点证据" in question["question"]
    assert manager.calls == []

    preview = gateway.continue_plan_mission(
        question["planning_session_id"],
        "使用 map 坐标 (1.8, -0.1)，yaw=-2.34。",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    assert preview["status"] == "preview_ready"
    assert preview["clarification_rounds"] == 1
    assert preview["plan"]["subtasks"][0]["target"] == {
        "frame_id": "map",
        "pose": {"x": 1.8, "y": -0.1, "yaw": -2.34},
    }
    # Only operator-authored text is sealed; the Agent's sample coordinate in
    # its question cannot accidentally authorize a physical target.
    assert "地图候选点证据" not in preview["plan"]["command"]
    assert "使用 map 坐标 (1.8, -0.1)" in preview["plan"]["command"]
    assert planner.requests[1].planner_context.operator_clarifications[0][
        "answer_source"
    ] == "authenticated_operator"
    assert manager.calls == []

    gateway.confirm_plan(
        _confirmation(preview),
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert len(manager.calls) == 1


def test_confirmation_rejects_replay_and_token_tamper(tmp_path):
    gateway, _, manager, _, _ = _gateway(tmp_path)
    preview = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    payload = _confirmation(preview)
    tampered = dict(payload)
    replacement = "A" if payload["plan_token"][-1] != "A" else "B"
    tampered["plan_token"] = payload["plan_token"][:-1] + replacement

    with pytest.raises(PlanArtifactError) as invalid:
        gateway.confirm_plan(tampered, operator=DEFAULT_LOCAL_OPERATOR)
    assert invalid.value.code == "plan_token_invalid"

    gateway.confirm_plan(payload, operator=DEFAULT_LOCAL_OPERATOR)
    with pytest.raises(PlanArtifactError) as replay:
        gateway.confirm_plan(payload, operator=DEFAULT_LOCAL_OPERATOR)
    assert replay.value.code == "plan_token_replayed"
    assert len(manager.calls) == 1


def test_confirmation_rejects_profile_and_readiness_drift(tmp_path):
    gateway, _, manager, profile, state = _gateway(tmp_path)
    first = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    profile.write_text("[robot]\nrobot_id = 'changed'\n", encoding="utf-8")
    with pytest.raises(PlanArtifactError) as profile_drift:
        gateway.confirm_plan(_confirmation(first), operator=DEFAULT_LOCAL_OPERATOR)
    assert profile_drift.value.code == "plan_profile_drift"

    profile.write_text("[robot]\nrobot_id = 'robot-1'\n", encoding="utf-8")
    second = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    state["robot_status"] = "offline"
    with pytest.raises(PlanArtifactError) as readiness_drift:
        gateway.confirm_plan(_confirmation(second), operator=DEFAULT_LOCAL_OPERATOR)
    assert readiness_drift.value.code == "robot_not_ready"
    assert manager.calls == []


def test_confirmation_forbids_client_plan_or_command_override(tmp_path):
    gateway, _, manager, _, _ = _gateway(tmp_path)
    preview = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    payload = {
        **_confirmation(preview),
        "command": "改成去灭火",
        "plan": {"subtasks": []},
    }

    with pytest.raises(PlanArtifactError) as caught:
        gateway.confirm_plan(payload, operator=DEFAULT_LOCAL_OPERATOR)

    assert caught.value.code == "plan_confirmation_payload_invalid"
    assert manager.calls == []


def test_real_mode_preview_is_visible_but_confirmation_never_dispatches(tmp_path):
    gateway, planner, manager, _, _ = _gateway(tmp_path, mode="real")
    preview = gateway.plan_mission(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        operator=DEFAULT_LOCAL_OPERATOR,
    )

    with pytest.raises(PlanArtifactError) as caught:
        gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)

    assert caught.value.code == "real_dispatch_not_authorized"
    assert planner.calls == 1
    assert manager.calls == []
    assert gateway.plan_artifact_store.get(preview["artifact_id"]).status == "invalidated"


def test_http_contract_requires_preview_then_one_time_confirm(tmp_path):
    gateway, planner, manager, _, _ = _gateway(tmp_path)
    gateway.start()
    try:
        preview_status, preview = _json_request(
            gateway.base_url,
            "/plan-mission",
            {
                "task_description": "前往坐标 (2.0, 1.5) 搜索受困人员",
                "target_robot": "robot-1",
            },
        )
        confirm_status, confirmed = _json_request(
            gateway.base_url,
            "/plan-mission/confirm",
            _confirmation(preview),
        )
        replay_status, replay = _json_request(
            gateway.base_url,
            "/plan-mission/confirm",
            _confirmation(preview),
        )
        direct_status, direct = _json_request(
            gateway.base_url,
            "/tasks",
            {"command": "前往坐标 (9.0, 9.0) 搜索受困人员"},
        )
    finally:
        gateway.stop()

    assert preview_status == 200
    assert confirm_status == 202
    assert confirmed["plan_source"] == "sealed_plan_artifact"
    assert replay_status == 409
    assert replay["error_code"] == "plan_token_replayed"
    assert direct_status == 428
    assert direct["error_code"] == "plan_confirmation_required"
    assert planner.calls == 1
    assert len(manager.calls) == 1


def test_http_streams_live_planning_events_before_final_preview(tmp_path):
    gateway, planner, manager, _, _ = _gateway(tmp_path)
    gateway.start()
    try:
        client = MissionGatewayClient(gateway.base_url)
        events = list(client.stream_preview_mission(
            "前往坐标 (2.0, 1.5) 搜索受困人员",
            target_robot="robot-1",
        ))
    finally:
        gateway.stop()

    event_types = [event["event_type"] for event in events]
    assert event_types[0] == "planning.started"
    assert "mission_agent.turn.started" in event_types
    assert "mission_agent.operation.started" in event_types
    assert "mission_agent.attempt.completed" in event_types
    assert event_types[-1] == "planning.result"
    assert [event["sequence"] for event in events] == sorted(
        event["sequence"] for event in events
    )
    assert events[-1]["payload"]["status"] == "preview_ready"
    assert events[-1]["payload"]["dropped_progress_events"] == 0
    assert planner.calls == 1
    assert manager.calls == []


def test_http_contract_continues_gateway_owned_clarification_session(tmp_path):
    planner = _ClarifyingPlanner()
    gateway, _, manager, _, _ = _gateway(tmp_path, planner=planner)
    gateway.start()
    try:
        question_status, question = _json_request(
            gateway.base_url,
            "/plan-mission",
            {
                "command": "随便往前走到一个没有障碍物的地方",
                "target_robot": "robot-1",
            },
        )
        assert manager.calls == []
        preview_status, preview = _json_request(
            gateway.base_url,
            "/plan-mission/clarification",
            {
                "planning_session_id": question["planning_session_id"],
                "answer": "使用 map 坐标 (1.8, -0.1)，yaw=-2.34。",
            },
        )
    finally:
        gateway.stop()

    assert question_status == 200
    assert question["status"] == "clarification_required"
    assert preview_status == 200
    assert preview["status"] == "preview_ready"
    assert preview["session_id"] == question["planning_session_id"]
    assert preview["clarification_rounds"] == 1
    assert manager.calls == []


class _HistoryPlanner:
    supports_mission_deliberation = True

    def __init__(self):
        self.requests = []

    def decide(self, request):
        self.requests.append(request)
        if request.command.startswith("执行任务"):
            return MissionDeliberationDecision.escalate(
                "目标绑定校验失败；未下发导航动作。", reason_code="target_binding_failed",
            )
        historical = json.dumps({
            "conversation": request.planner_context.conversation_history,
            "execution": request.planner_context.historical_execution,
        }, ensure_ascii=False)
        if "read-details" in request.command and request.iteration == 1:
            ids = request.planner_context.history_reader(None)["tasks"]
            target = next(item["mission_id"] for item in ids if item["mission_id"].startswith("mission-"))
            return MissionDeliberationDecision.history(target)
        return MissionDeliberationDecision.answer("根据记录回答：" + historical[:6000])


def test_conversation_carries_planning_failure_into_followup_without_new_plan(tmp_path):
    planner = _HistoryPlanner()
    gateway, _, manager, _, _ = _gateway(tmp_path, planner=planner)
    gateway.conversation_history = ConversationHistory(tmp_path / "conversation.jsonl")
    failed = gateway.plan_mission("执行任务：去 (-0.58, 0.54) 再返回起点", operator=DEFAULT_LOCAL_OPERATOR)
    first_preview = planner.requests[0].mission_id
    reply = gateway.plan_mission("刚才要求什么？为什么失败？", operator=DEFAULT_LOCAL_OPERATOR)
    assert failed["status"] == "escalated"
    assert reply["status"] == "answered"
    assert reply["preview_created"] is False
    assert "返回起点" in reply["message"]
    assert "target_binding_failed" in reply["message"]
    assert first_preview in reply["message"]
    assert "plan_token" not in reply
    assert manager.calls == []
    # A new task has its own empty task-state, but retains historical context.
    assert planner.requests[-1].mission_id != first_preview
    assert planner.requests[-1].state_snapshot.tasks == ()


def test_conversation_joins_robot_events_not_just_assistant_reports(tmp_path):
    gateway, _, manager, _, _ = _gateway(tmp_path)
    gateway.conversation_history = ConversationHistory(tmp_path / "conversation.jsonl")
    gateway.mission_agent.mission_memory = MissionMemoryStore(tmp_path / "memory.jsonl")
    preview = gateway.plan_mission("前往 (2.0, 1.5) 搜索", operator=DEFAULT_LOCAL_OPERATOR)
    submitted = gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)
    mission_id = submitted["mission_id"]
    for record_type, content in [
        ("skill_invocation", {"tool": "navigate_to_point", "attempt": 1, "status": "failed", "error": "navigation_timeout"}),
        ("skill_invocation", {"tool": "navigate_to_point", "attempt": 2, "status": "succeeded"}),
        ("outcome", {"status": "succeeded", "retries": 1}),
    ]:
        gateway.mission_agent.mission_memory.ingest_transcript(
            mission_id=mission_id, entry_type=record_type, content=content, robot_id="robot-1",
        )
    gateway._publish_run_event("mission.completed", mission_id, {"status": "completed"})
    history_planner = _HistoryPlanner()
    gateway.mission_agent.mission_deliberation_runtime.policy = history_planner
    reply = gateway.plan_mission("刚才实际执行了什么？有没有重试？", operator=DEFAULT_LOCAL_OPERATOR)
    evidence = json.dumps(history_planner.requests[-1].planner_context.historical_execution)
    assert "navigation_timeout" in evidence
    assert '"retries": 1' in evidence
    assert mission_id in evidence
    assert reply["status"] == "answered"
    assert len(manager.calls) == 1
    # Tokens used to authorize physical execution never enter conversation replay.
    assert preview["plan_token"] not in json.dumps(gateway.conversation_history.records(DEFAULT_LOCAL_OPERATOR.operator_id, "default"), default=str)


def test_history_reads_are_scoped_paginated_and_not_live_robot_queries(tmp_path):
    gateway, _, manager, _, _ = _gateway(tmp_path)
    gateway.mission_agent.mission_memory = MissionMemoryStore(tmp_path / "memory.jsonl")
    preview = gateway.plan_mission("前往 (2.0, 1.5) 搜索", operator=DEFAULT_LOCAL_OPERATOR)
    submitted = gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)
    mission_id = submitted["mission_id"]
    for index in range(25):
        gateway.mission_agent.mission_memory.ingest_transcript(
            mission_id=mission_id, entry_type="skill_invocation", content={"index": index},
        )
    read = lambda **kwargs: gateway._read_conversation_task_history(
        DEFAULT_LOCAL_OPERATOR.operator_id, "default", **kwargs,
    )
    page = read(mission_id=mission_id)
    assert page["next_offset"] is not None
    assert page["evidence_complete"] is False
    assert len(read(mission_id=mission_id, offset=page["next_offset"])["records"]) > 0
    with pytest.raises(ValueError, match="not linked"):
        gateway._read_conversation_task_history("other-operator", "default", mission_id=mission_id)
    with pytest.raises(ValueError, match="not linked"):
        gateway._read_conversation_task_history(DEFAULT_LOCAL_OPERATOR.operator_id, "other", mission_id=mission_id)
    history_planner = _HistoryPlanner()
    gateway.mission_agent.mission_deliberation_runtime.policy = history_planner
    reply = gateway.plan_mission("read-details：复盘之前任务", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered"
    observations = history_planner.requests[-1].observations
    assert observations[0].kind == "task_history"
    assert observations[0].authoritative is False
    assert len(manager.calls) == 1


def test_conversation_can_answer_with_robot_offline_but_cannot_authorize_old_targets(tmp_path):
    planner = _HistoryPlanner()
    gateway, _, manager, _, state = _gateway(tmp_path, planner=planner)
    gateway.plan_mission("执行任务：去 (2.0, 1.5)", operator=DEFAULT_LOCAL_OPERATOR)
    state["robot_status"] = "offline"
    reply = gateway.plan_mission("为什么失败？", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered"
    assert planner.requests[-1].planner_context.available_robots == []
    assert manager.calls == []


def test_conversation_context_restores_after_gateway_reconstruction(tmp_path):
    path = tmp_path / "conversation.jsonl"
    planner = _HistoryPlanner()
    gateway, _, _, _, _ = _gateway(tmp_path, planner=planner)
    gateway.conversation_history = ConversationHistory(path)
    gateway.plan_mission("执行任务：去检查点", operator=DEFAULT_LOCAL_OPERATOR)
    restarted, _, manager, _, _ = _gateway(tmp_path, planner=planner)
    restarted.conversation_history = ConversationHistory(path)
    reply = restarted.plan_mission("上一任务为什么失败？", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered"
    assert "target_binding_failed" in reply["message"]
    assert manager.calls == []


def test_legacy_task_references_require_proven_operator_ownership(tmp_path):
    planner = _HistoryPlanner()
    gateway, _, manager, _, _ = _gateway(tmp_path, planner=planner)
    memory = MissionMemoryStore(tmp_path / "memory.jsonl")
    gateway.mission_agent.mission_memory = memory
    for mission_id, operator_id, command in [
        ("preview-owned", DEFAULT_LOCAL_OPERATOR.operator_id, "先去 (-0.58, 0.54) 再返回起点"),
        ("preview-private", "another-operator", "private-other-command"),
    ]:
        memory.ingest_transcript(mission_id=mission_id, entry_type="command", content={
            "command": command, "_embodied": {"source_type": "operator", "provenance": {"source_id": operator_id}},
        })
    memory.ingest_transcript(mission_id="preview-owned", entry_type="plan", content={
        "deliberation": {"status": "blocked", "reason_code": "old_target_binding_failure", "validation_errors": ["not bound"]},
    })
    reply = gateway.plan_mission("刚才任务为什么失败？", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered"
    history = json.dumps(planner.requests[-1].planner_context.historical_execution, ensure_ascii=False)
    assert "old_target_binding_failure" in history
    assert "preview-owned" in history
    assert "private-other-command" not in history
    assert "preview-private" not in history
    assert manager.calls == []


def test_history_omits_restricted_records_and_reports_incompleteness(tmp_path):
    gateway, _, _, _, _ = _gateway(tmp_path)
    gateway.mission_agent.mission_memory = MissionMemoryStore(tmp_path / "memory.jsonl")
    preview = gateway.plan_mission("前往 (2.0, 1.5) 搜索", operator=DEFAULT_LOCAL_OPERATOR)
    submitted = gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)
    mission_id = submitted["mission_id"]
    gateway.mission_agent.mission_memory.ingest_transcript(mission_id=mission_id, entry_type="observation", content={
        "secret": "restricted-site-details", "_embodied": {"sensitivity": "restricted"},
    })
    read = gateway._read_conversation_task_history(DEFAULT_LOCAL_OPERATOR.operator_id, "default", mission_id=mission_id)
    assert read["restricted_records_omitted"] == 1
    assert read["evidence_complete"] is False
    assert "restricted-site-details" not in json.dumps(read)


def _signed_history_fixture(tmp_path, monkeypatch, *, mission_ids=("mission-old",), populate=True):
    """Real signing/export/client/reconciler, with an in-process transport."""
    import io
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlparse
    from fireclaw_core.gateway.gateway import FireClawGateway
    from fireclaw_core.memory.embodied_memory import EmbodiedMemoryStore, EmbodiedMemoryEvent, MemoryEventProvenance
    from fireclaw_core.memory.reconciliation import EmbodiedMemoryReplicationExporter, EmbodiedMemoryReconciler
    from fireclaw_core.memory.replication_config import load_replication_security
    from fireclaw_core.memory.replication_security import REPLICATION_AUTH_HEADER, ReplicationRequestScope, decode_auth_header
    from fireclaw_core.subagent.subagent_client import RobotSubagentClient

    gateway, _, manager, _, _ = _gateway(tmp_path)
    source = EmbodiedMemoryStore(tmp_path / "robot-memory.jsonl")
    destination = EmbodiedMemoryStore(tmp_path / "mission-memory.jsonl")
    gateway.mission_agent.mission_memory = destination.evidence_store
    gateway.mission_agent.embodied_runtime_mode = "simulation"
    for mission_id in mission_ids:
        gateway.conversation_history.append(
            operator_id=DEFAULT_LOCAL_OPERATOR.operator_id, conversation_id="default", role="context",
            mission_id=mission_id, content={"kind": "mission_link", "command": "前往检查点并观察"},
        )
        destination.evidence_store.ingest_transcript(
            mission_id=mission_id, entry_type="plan",
            content={"plan": {"subtasks": [{"robot_id": "robot-1"}]}},
        )
    config = {"mission_peer_id": "mission-gateway", "peers": [
        {"peer_id": "mission-gateway", "key_id": "mission-v1", "key_env": "FIRECLAW_TEST_HISTORY_MISSION"},
        {"peer_id": "robot-1", "key_id": "robot-v1", "key_env": "FIRECLAW_TEST_HISTORY_ROBOT"},
    ]}
    monkeypatch.setenv("FIRECLAW_TEST_HISTORY_MISSION", "test-only-mission-key-" + "x" * 32)
    monkeypatch.setenv("FIRECLAW_TEST_HISTORY_ROBOT", "test-only-robot-key-" + "y" * 32)
    mission_security = load_replication_security(config, role="mission", runtime_mode="simulation")
    robot_security = load_replication_security(config, role="robot", robot_id="robot-1", runtime_mode="simulation")
    robot = SimpleNamespace(
        replication_security=robot_security,
        memory_replication_exporter=EmbodiedMemoryReplicationExporter(
            store=source, source_store_id="robot:robot-1", source_robot_id="robot-1",
        ),
    )
    client = RobotSubagentClient(replication_identity=mission_security.identity,
                                 replication_key_provider=mission_security.key_provider)
    requests = []

    def open_request(value, *, timeout):
        assert value.get_method() == "GET"
        parsed = urlparse(value.full_url)
        assert parsed.path == "/memory/replication"
        parameters = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        assert parameters["mission_id"] in mission_ids
        assert parameters["runtime_mode"] == "simulation"
        assert 0 < timeout <= 5.0
        scope = ReplicationRequestScope(
            mission_id=parameters["mission_id"], runtime_mode=parameters["runtime_mode"],
            cursor=int(parameters["cursor"]), limit=int(parameters["limit"]),
        )
        requests.append(scope)
        auth = decode_auth_header(value.get_header(REPLICATION_AUTH_HEADER.capitalize()))
        result = FireClawGateway.export_memory_replication(robot, scope=scope, request_auth=auth)
        response = io.BytesIO(json.dumps(result).encode())
        response.headers = {}
        return response

    monkeypatch.setattr(client._transport, "open", open_request)
    gateway.subagent_client = client
    gateway.replication_security = mission_security
    gateway.memory_reconciler = EmbodiedMemoryReconciler(
        destination=destination, state_path=tmp_path / "replication-state.jsonl", runtime_mode="simulation",
    )

    def add(event_id, payload, *, sensitivity="standard", runtime_mode="simulation", mission_id=mission_ids[0],
            observed_at="2026-10-20T06:27:49+00:00"):
        interpreted = payload.get("status") is not None and isinstance(payload.get("image"), dict)
        source.append_event(EmbodiedMemoryEvent(
            event_id=event_id, mission_id=mission_id, event_type="observation", payload=payload,
            runtime_mode=runtime_mode, source_type=payload.get("observation_kind", "test_observation"), observed_at=observed_at,
            robot_id="robot-1", sensitivity=sensitivity,
            derived_from=("raw-" + event_id.rsplit("-", 1)[-1],) if interpreted else (),
            provenance=MemoryEventProvenance(
                producer_type="perception" if interpreted else "robot_adapter", producer_id="robot-1:vlm",
                evidence_kind="cognitive_artifact" if interpreted else "runtime_evidence",
                method_id="test:vlm:v1" if interpreted else None,
            ),
        ))

    if not populate:
        return gateway, manager, source, destination, requests, add
    for index in range(76):
        add(f"noise-{index}", {"observation_kind": "sensor_discovery", "sensors": ["camera"]})
    for index in range(4):
        add(f"raw-{index}", {"observation_kind": "rgb_frame", "image": {"sha256": str(index) * 64}})
        add(f"visual-{index}", {
            "observation_kind": "rgb_vlm_scene", "status": "observed", "position_status": "unknown",
            "summary": f"frame {index}: gray floor and a cylinder; object position unknown.",
            "image": {"sha256": str(index) * 64, "relative_path": f"frame-{index}.jpg", "width": 640, "height": 480},
            "entities": [{"label": "cylinder", "confidence": 0.6}],
        })
    add("environment", {"observation_kind": "environment_state", "hazards": []})
    return gateway, manager, source, destination, requests, add


def test_history_tool_fetches_signed_robot_observations_before_projecting(tmp_path, monkeypatch):
    gateway, manager, source, destination, requests, add = _signed_history_fixture(tmp_path, monkeypatch)
    assert not destination.evidence_store.list_records(record_type="observation")
    reader = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")
    page = reader("mission-old", view="visual")
    assert len(requests) == 1
    assert page["robot_memory_sync"]["status"] == "synced"
    assert page["observation_counts"] == {"observations": 85, "visual": 8}
    assert page["visual_counts"] == {
        "analyses": 4, "successful_analyses": 4, "failed_analyses": 0,
        "captures": 4, "folded_captures": 4, "unanalysed_captures": 0,
    }
    assert page["total_records"] == 4 and page["next_offset"] is None
    analyses = [row for row in page["records"] if row["content"].get("status") == "observed"]
    assert len(analyses) == 4
    for index, row in enumerate(analyses):
        assert row["record_id"] == f"visual-{index}"
        assert row["mission_id"] == "mission-old" and row["robot_id"] == "robot-1"
        assert row["observed_at"] == "2026-10-20T06:27:49+00:00"
        assert row["provenance"]["evidence_kind"] == "cognitive_artifact"
        assert row["content"]["image"]["sha256"] == str(index) * 64
        assert row["content"]["position_status"] == "unknown"
        assert row["derived_from"] == [f"raw-{index}"]
        assert row["can_authorize_action"] is False
    # Pagination and retries do not repeat network work in one deliberation.
    reader("mission-old", offset=1, view="visual")
    reader("mission-old", view="visual")
    assert len(requests) == 1
    assert manager.calls == []


def test_visual_history_retains_failed_analysis_and_unanalysed_captures(tmp_path, monkeypatch):
    gateway, manager, _, _, _, add = _signed_history_fixture(tmp_path, monkeypatch)
    add("raw-failed", {"observation_kind": "rgb_frame", "image": {"sha256": "failed-frame"}})
    add("visual-failed", {"observation_kind": "rgb_vlm_scene", "status": "failed", "reason": "provider_error",
                          "image": {"sha256": "failed-frame", "relative_path": "failed.jpg"}})
    add("raw-unanalysed", {"observation_kind": "rgb_frame", "image": {"sha256": "unanalysed-frame"}})
    reader = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")
    page = reader("mission-old", view="visual")
    counts = page["visual_counts"]
    assert counts["successful_analyses"] == 4 and counts["failed_analyses"] == 1
    assert counts["unanalysed_captures"] == 1 and counts["folded_captures"] == 5
    rows = list(page["records"])
    while page["next_offset"] is not None:
        page = reader("mission-old", offset=page["next_offset"], view="visual")
        rows.extend(page["records"])
    assert len(rows) == 6
    assert any(row["record_id"] == "visual-failed" and row["content"]["reason"] == "provider_error" for row in rows)
    assert any(row["record_id"] == "raw-unanalysed" for row in rows)
    assert not any(row["record_id"] == "raw-failed" for row in rows)
    assert manager.calls == []


def test_visual_followup_answers_after_robot_sync_without_creating_a_mission(tmp_path, monkeypatch):
    gateway, manager, _, _, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)

    class Policy:
        supports_mission_deliberation = True

        def decide(self, request):
            if request.iteration == 1:
                return MissionDeliberationDecision.history("mission-old", view="visual")
            evidence = request.observations[-1]
            assert evidence.kind == "task_history" and evidence.authoritative is False
            assert sum(row["content"].get("status") == "observed" for row in evidence.data["records"]) == 4
            return MissionDeliberationDecision.answer("根据视觉记录：" + json.dumps(evidence.data["records"], ensure_ascii=False))

    gateway.mission_agent.mission_deliberation_runtime.policy = Policy()
    reply = gateway.plan_mission("刚才相机看到了什么？注明任务、时间和图片。不要移动机器人。", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered"
    assert reply["preview_created"] is False and "plan_token" not in reply
    assert "mission-old" in reply["message"] and "frame-3.jpg" in reply["message"]
    assert len(requests) == 1 and manager.calls == []


def test_two_mission_visual_summary_can_page_then_answer_without_a_new_mission(tmp_path, monkeypatch):
    mids = ("mission-first", "mission-second")
    gateway, manager, _, _, requests, add = _signed_history_fixture(
        tmp_path, monkeypatch, mission_ids=mids, populate=False,
    )
    for mission_id, count in zip(mids, (3, 5)):
        for index in range(count):
            image = {"sha256": f"{mission_id}-{index}", "relative_path": f"{mission_id}/frame-{index}.jpg"}
            at = f"2026-10-20T07:{55 if mission_id == mids[0] else 59}:{index:02d}+00:00"
            add(f"raw-{mission_id}-{index}", {"image": image}, mission_id=mission_id, observed_at=at)
            add(f"visual-{mission_id}-{index}", {
                "observation_kind": "rgb_vlm_scene", "status": "observed", "image": image,
                "summary": f"frame {index}: " + "gray floor; object position unknown. " * 25,
            }, mission_id=mission_id, observed_at=at)

    class Policy:
        def __init__(self):
            self.requests = []

        def decide(self, request):
            self.requests.append(request)
            if not request.observations:
                return MissionDeliberationDecision.history()
            for mission_id in mids:
                pages = [item.data for item in request.observations if item.subject_id == mission_id]
                if not pages:
                    return MissionDeliberationDecision.history(mission_id, view="visual")
                if pages[-1]["next_offset"] is not None:
                    return MissionDeliberationDecision.history(mission_id, pages[-1]["next_offset"], view="visual")
            rows = [row for item in request.observations for row in item.data.get("records", [])]
            assert [sum(row["mission_id"] == mid for row in rows) for mid in mids] == [3, 5]
            assert all(row["content"]["status"] == "observed" for row in rows)
            return MissionDeliberationDecision.answer("分别查到 3 条和 5 条已保存视觉分析：\n" + "\n".join(
                f"{row['mission_id']} {row['observed_at']} {row['robot_id']} {row['content']['image']['relative_path']}"
                for row in rows
            ) + "\n是否同一物体无法确认。")

    policy = Policy()
    gateway.mission_agent.mission_deliberation_runtime.policy = policy
    reply = gateway.plan_mission("分别总结前两次导航的视觉记录，不移动或重新拍照。", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] == "answered" and reply["preview_created"] is False
    assert "plan_token" not in reply and manager.calls == []
    assert len(policy.requests) > 4
    assert len(requests) == 2  # Once per Mission, not per page.
    assert "mission-first/frame-2.jpg" in reply["message"]
    assert "mission-second/frame-4.jpg" in reply["message"]
    assert "是否同一物体无法确认" in reply["message"]


@pytest.mark.parametrize("scope", ["other_operator", "other_conversation", "unlinked", "no_permission"])
def test_history_fetch_checks_access_before_any_robot_io(tmp_path, monkeypatch, scope):
    from dataclasses import replace
    gateway, _, _, _, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)
    operator = DEFAULT_LOCAL_OPERATOR
    conversation, mission_id = "default", "mission-old"
    if scope == "other_operator":
        operator = replace(operator, operator_id="other")
    elif scope == "other_conversation":
        conversation = "other"
    elif scope == "unlinked":
        mission_id = "mission-private"
    else:
        operator = replace(operator, control_scopes=set())
    with pytest.raises(ValueError):
        gateway._make_task_history_reader(operator, conversation)(mission_id, view="visual")
    assert requests == []


def test_recent_context_and_catalog_do_not_poll_robots(tmp_path, monkeypatch):
    gateway, _, _, _, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)
    gateway._recent_conversation_execution(DEFAULT_LOCAL_OPERATOR.operator_id, "default", exclude_mission_id="preview-new")
    gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")(None)
    assert requests == []


def test_sync_failure_returns_local_evidence_and_explicit_unavailability(tmp_path, monkeypatch):
    gateway, _, _, destination, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)
    destination.evidence_store.ingest_transcript(mission_id="mission-old", entry_type="observation", robot_id="robot-1",
        content={"status": "failed", "reason": "provider_timeout", "image": {"sha256": "a" * 64}})
    monkeypatch.setattr(gateway.subagent_client._transport, "open", lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("secret transport data")))
    result = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")("mission-old", view="visual")
    assert result["robot_memory_sync"]["status"] == "unavailable"
    assert result["evidence_complete"] is False
    assert result["records"][0]["content"]["reason"] == "provider_timeout"
    assert "secret transport data" not in json.dumps(result)


def test_missing_security_is_reported_not_treated_as_no_visual_observation(tmp_path, monkeypatch):
    gateway, _, _, _, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)
    gateway.replication_security = None
    result = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")("mission-old", view="visual")
    assert result["robot_memory_sync"]["status"] == "not_configured"
    assert result["evidence_complete"] is False
    assert result["records"] == [] and requests == []


def test_visual_card_keeps_references_but_not_image_bytes_for_legacy_records():
    from fireclaw_core.mission.history_evidence import observation_card

    card = observation_card({
        "record_id": "legacy-frame", "mission_id": "mission-old", "created_at": "2026-10-20T06:00:00+00:00",
        "content": {"_embodied": {"provenance": None}, "status": "observed",
                    "image": {"sha256": "a" * 64, "relative_path": "frame.jpg", "base64": "do-not-recall-image-bytes"}},
    })
    assert card["provenance"] == {}
    assert card["content"]["image"]["relative_path"] == "frame.jpg"
    assert card["observed_at"] == "2026-10-20T06:00:00+00:00"
    assert "do-not-recall-image-bytes" not in json.dumps(card)


def test_sync_preserves_runtime_and_sensitivity_filters(tmp_path, monkeypatch):
    gateway, _, _, _, requests, add = _signed_history_fixture(tmp_path, monkeypatch)
    add("restricted-visual", {"image": {"sha256": "secret"}, "summary": "restricted-source"}, sensitivity="restricted")
    add("real-visual", {"image": {"sha256": "real"}, "summary": "real-source"}, runtime_mode="real")
    page = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")("mission-old", view="visual")
    encoded = json.dumps(page)
    assert "restricted-source" not in encoded and "real-source" not in encoded
    assert sum(row["content"].get("status") == "observed" for row in page["records"]) == 4


def test_next_question_incrementally_fetches_newly_completed_observations(tmp_path, monkeypatch):
    gateway, _, _, _, requests, add = _signed_history_fixture(tmp_path, monkeypatch)
    first = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")
    first("mission-old", view="visual")
    cursor = gateway.memory_reconciler.checkpoint("robot:robot-1", mission_id="mission-old")
    add("raw-4", {"observation_kind": "rgb_frame", "image": {"sha256": "4" * 64}})
    add("visual-4", {"observation_kind": "rgb_vlm_scene", "status": "observed",
                     "image": {"sha256": "4" * 64}, "summary": "newly completed analysis"})
    # The old reader is a stable, once-synchronized deliberation. A new
    # question refreshes from the existing checkpoint rather than zero.
    first("mission-old", view="visual")
    assert len(requests) == 1
    second = gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")
    page = second("mission-old", view="visual")
    assert len(requests) == 2 and requests[-1].cursor == cursor
    rows = list(page["records"])
    while page["next_offset"] is not None:
        page = second("mission-old", page["next_offset"], view="visual")
        rows.extend(page["records"])
    assert any(row["record_id"] == "visual-4" for row in rows)


def test_archived_history_is_denied_before_fetch_and_does_not_break_recent_context(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    gateway, _, _, _, requests, _ = _signed_history_fixture(tmp_path, monkeypatch)
    gateway.mission_agent.memory_lifecycle = SimpleNamespace(
        assert_operational=Mock(side_effect=RuntimeError("Mission memory is audit_only")),
    )
    with pytest.raises(RuntimeError, match="audit_only"):
        gateway._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")("mission-old", view="visual")
    context = gateway._recent_conversation_execution(DEFAULT_LOCAL_OPERATOR.operator_id, "default", exclude_mission_id="new")
    assert context[0]["reason_code"] == "historical_memory_not_operational"
    assert requests == []


def test_recent_projection_includes_terminal_outcome_after_many_actions(tmp_path):
    gateway, _, _, _, _ = _gateway(tmp_path)
    gateway.mission_agent.mission_memory = MissionMemoryStore(tmp_path / "memory.jsonl")
    preview = gateway.plan_mission("前往 (2.0, 1.5) 搜索", operator=DEFAULT_LOCAL_OPERATOR)
    submitted = gateway.confirm_plan(_confirmation(preview), operator=DEFAULT_LOCAL_OPERATOR)
    mission_id = submitted["mission_id"]
    for index in range(50):
        gateway.mission_agent.mission_memory.ingest_transcript(mission_id=mission_id, entry_type="skill_invocation", content={"index": index})
    gateway.mission_agent.mission_memory.ingest_transcript(mission_id=mission_id, entry_type="outcome", content={"status": "failed", "error": "late_action_failure", "retries": 2})
    recent = gateway._recent_conversation_execution(DEFAULT_LOCAL_OPERATOR.operator_id, "default", exclude_mission_id="new-preview")
    assert "late_action_failure" in json.dumps(recent)
    assert '"index": 49' in json.dumps(recent)
    assert recent[0]["evidence_complete"] is False


def test_old_conversation_coordinates_do_not_authorize_a_new_target(tmp_path):
    gateway, _, manager, _, _ = _gateway(tmp_path)
    gateway.plan_mission("前往 (2.0, 1.5) 搜索", operator=DEFAULT_LOCAL_OPERATOR)
    reply = gateway.plan_mission("再来一次", operator=DEFAULT_LOCAL_OPERATOR)
    assert reply["status"] != "preview_ready"
    assert reply["preview_created"] is False
    assert "plan_token" not in reply
    assert manager.calls == []


@pytest.mark.parametrize("stream", [False, True])
def test_answer_transport_contract_without_starting_a_gateway(tmp_path, monkeypatch, stream):
    from types import SimpleNamespace

    planner = _HistoryPlanner()
    gateway, _, manager, _, _ = _gateway(tmp_path, planner=planner)
    gateway.plan_mission("执行任务：去检查点", operator=DEFAULT_LOCAL_OPERATOR, conversation_id="demo")
    monkeypatch.setattr(gateway, "_read_json", lambda handler: {"command": "为什么失败？", "conversation_id": "demo"})
    replies = []
    if stream:
        monkeypatch.setattr(gateway, "_stream_planning_events",
                            lambda handler, run_planning: replies.append(run_planning(lambda *args: None)))
    else:
        monkeypatch.setattr(gateway, "_write_json", lambda handler, status, body: replies.append((status, body)))
    gateway._handle_post(SimpleNamespace(path="/plan-mission/stream" if stream else "/plan-mission"),
                         principal=SimpleNamespace(operator=DEFAULT_LOCAL_OPERATOR))
    reply = replies[0] if stream else replies[0][1]
    assert reply["status"] == "answered"
    assert reply["conversation_id"] == "demo"
    if not stream:
        assert replies[0][0] == 200
    assert manager.calls == []
