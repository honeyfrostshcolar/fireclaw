from __future__ import annotations

from dataclasses import replace
import json
from unittest.mock import MagicMock

import httpx
import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationLimits,
    MissionDeliberationRuntime,
)
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.plan_artifact import (
    validate_plan_2d,
    validate_plan_target_binding,
)
from fireclaw_core.mission.mission_state import (
    MissionEnvironmentFact,
    MissionStateSnapshotBuilder,
)
from fireclaw_core.planner.llm_planner import (
    LLMMissionPlanner,
    TOOL_PROTOCOL_REPAIR_MARKER,
)
from fireclaw_core.provider.provider import (
    ChatCompletion,
    OpenAICompatProvider,
    TokenUsage,
    ToolCall,
)
from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
from fireclaw_core.provider.model_catalog import ModelDescriptor


def _registry() -> RobotRegistry:
    return RobotRegistry([
        RobotRegistryEntry(
            robot_id="robot-a",
            base_url="http://robot-a.test",
            capabilities=("victim_search",),
        ),
        RobotRegistryEntry(
            robot_id="robot-b",
            base_url="http://robot-b.test",
            capabilities=("victim_search",),
        ),
    ])


def _snapshot(registry: RobotRegistry):
    return MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="mission-1",
        presence={
            "robot-a": {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": 20,
                    }
                },
            },
            "robot-b": {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": 85,
                    }
                },
            },
        },
        captured_at="2026-07-28T01:00:01+00:00",
    )


def _response(name: str, arguments: dict, *, call_id: str) -> ChatCompletion:
    return ChatCompletion(
        content=None,
        tool_calls=[
            ToolCall(
                id=call_id,
                name=name,
                arguments=arguments,
            )
        ],
        usage=TokenUsage(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
        ),
        model="test-model",
        finish_reason="tool_calls",
    )


def _plan_arguments(
    *,
    robot_id: str = "robot-b",
    frame_id: str = "map",
) -> dict:
    return {
        "intent": "search",
        "subtasks": [
            {
                "robot_id": robot_id,
                "command": "前往坐标 (2.0, 1.5) 搜索受困人员",
                "target": {
                    "frame_id": frame_id,
                    "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
                },
                "capability_required": "victim_search",
                "execution_group": 0,
            }
        ],
        "knowledge_refs": [],
    }


def _graph_arguments() -> dict:
    return {
        "intent": "search",
        "nodes": [
            {
                "node_id": "search_point_alpha",
                "task_type": "victim_search",
                "command": "搜索地图坐标 (2.0, 1.5) 周边受困人员",
                "target": {
                    "frame_id": "map",
                    "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
                },
                "capability_required": "victim_search",
                "completion_goal": "目标点周边搜索完成并上报受困人员位置",
                "depends_on": [],
                "execution_mode": "parallel",
            }
        ],
        "knowledge_refs": [],
    }


def _runtime(
    provider: MagicMock,
    *,
    limits: MissionDeliberationLimits | None = None,
):
    registry = _registry()
    snapshot = _snapshot(registry)
    planner = LLMMissionPlanner(provider=provider, model_id="test-model")
    runtime = MissionDeliberationRuntime(
        registry=registry,
        policy=planner,
        limits=limits or MissionDeliberationLimits(),
    )
    context = MissionPlannerContext(
        available_robots=registry.enabled_entries(),
        state_snapshot=snapshot.to_dict(),
    )
    return runtime, snapshot, context, planner


@pytest.mark.parametrize('max_iterations,max_tools', [(2, 1), (4, 1), (4, 3)])
def test_tool_feedback_reaches_model_and_exhausted_tools_are_not_offered(tmp_path, max_iterations, max_tools):
    from fireclaw_core.agent.tool_runtime import AgentToolRuntime
    from fireclaw_core.memory.context_sources import ContextSourceReader
    from fireclaw_core.plugin.plugin_host import FireClawPluginHost
    from fireclaw_core.policy.deployment import DeploymentProfile, SandboxProfile
    from fireclaw_plugin_sdk import ToolSpec

    host = FireClawPluginHost()
    assessment = MagicMock(return_value={'eligible': True, 'reason_code': 'ready', 'runtime': 'not_started'})
    host.activate('test.assessment', lambda api: api.register_tool(ToolSpec(
        name='assess_fixture', description='Assess an operation before proposing its plan.',
        input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
        handler=assessment, roles=('mission_agent',), modes=('simulation',),
        metadata={'planning_read_once': True})), trust_level='trusted')
    tools = AgentToolRuntime(plugin_host=host,
        profile=DeploymentProfile(mode='simulation', role='mission_agent',
            sandbox=SandboxProfile(enabled=False, workspace_root=tmp_path)))
    provider = MagicMock()
    calls = []
    def complete(**kwargs):
        calls.append(kwargs)
        names = {tool['function']['name'] for tool in kwargs['tools']}
        if len(calls) == 1:
            assert 'assess_fixture' in names
            return _response('assess_fixture', {}, call_id='assessment')
        assert len(calls) == 2
        payload = json.loads(kwargs['messages'][-1]['content'])
        feedback = payload['planning_context']['advisory']['agent_tool_observations']
        assert feedback[0]['data']['output']['eligible'] is True
        assert feedback[0]['authoritative'] is False
        assert payload['decision_budget']['agent_tool_executions_remaining'] == max_tools - 1
        assert 'assess_fixture' not in names
        assert 'propose_task_graph' in names
        if max_iterations == 2:
            assert payload['decision_budget']['final_decision_only']
            assert 'inspect_mission_state' not in names and 'read_context_source' not in names
        return _response('propose_task_graph', _graph_arguments(), call_id='plan-after-assessment')
    provider.chat_completion.side_effect = complete
    manager = ModelAwareContextManager(runtime=None, task='mission_planning',
        model_descriptor=ModelDescriptor(id='test-model', name='test', provider='offline',
            context_window=32768, max_tokens=4096, supports_tools=True),
        policy=ContextManagementPolicy(output_reserve_tokens=3072))
    planner = LLMMissionPlanner(provider=provider, model_id='test-model', plugin_host=host,
        agent_tool_runtime=tools, context_manager=manager)
    registry, snapshot = _registry(), _snapshot(_registry())
    runtime = MissionDeliberationRuntime(registry=registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=max_iterations, max_agent_tool_executions=max_tools))
    context = MissionPlannerContext(available_robots=registry.enabled_entries(), state_snapshot=snapshot.to_dict(),
        conversation_history=[{'record_id': f'old-{i}', 'text': 'history ' * 220} for i in range(12)],
        historical_execution=[{'mission_id': f'old-mission-{i}', 'summary': 'execution ' * 230} for i in range(3)],
        source_reader=ContextSourceReader(principal={'actor': 'operator'}, path=tmp_path/'sources.sqlite3'))
    result = runtime.deliberate(mission_id='mission-1', command='搜索坐标 (2.0, 1.5) 的受困人员',
        state_snapshot=snapshot, planner_context=context)
    assert result.status == 'proposed', (result.message, result.validation_errors)
    assert assessment.call_count == 1 and len(calls) == 2


def test_last_planning_turn_offers_a_safe_terminal_decision():
    provider = MagicMock()
    def complete(**kwargs):
        names = {tool['function']['name'] for tool in kwargs['tools']}
        assert 'propose_task_graph' in names and 'request_clarification' in names and 'escalate' in names
        assert 'inspect_mission_state' not in names
        return _response('request_clarification', {'message': '请明确目标。'}, call_id='clarify')
    provider.chat_completion.side_effect = complete
    runtime, snapshot, context, _ = _runtime(provider, limits=MissionDeliberationLimits(max_iterations=1))
    result = runtime.deliberate(mission_id='mission-1', command='去检查一下',
        state_snapshot=snapshot, planner_context=context)
    assert result.status == 'clarification_required'


def test_llm_policy_reads_distinct_snapshot_views_then_proposes() -> None:
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response(
            "inspect_mission_state",
            {"kind": "robot_state", "subject_id": "robot-a"},
            call_id="read-a",
        ),
        _response(
            "inspect_mission_state",
            {"kind": "robot_state", "subject_id": "robot-b"},
            call_id="read-b",
        ),
        _response(
            "propose_plan",
            _plan_arguments(robot_id="robot-b"),
            call_id="plan",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "proposed"
    assert result.planning_result is not None
    assert result.planning_result.plan is not None
    assert result.planning_result.plan.subtasks[0].robot_id == "robot-b"
    assert [attempt.outcome for attempt in result.attempts] == [
        "observed",
        "observed",
        "accepted",
    ]
    assert provider.chat_completion.call_count == 3
    first_attempt_manifest = result.attempts[0].context_manifest
    assert first_attempt_manifest is not None
    assert first_attempt_manifest["model_context"]["scope"] == (
        "mission_planner"
    )
    assert first_attempt_manifest["model_context"][
        "used_input_tokens"
    ] > 0

    calls = provider.chat_completion.call_args_list
    tool_names = [
        tool["function"]["name"]
        for tool in calls[0].kwargs["tools"]
    ]
    assert tool_names == [
        "inspect_mission_state",
        "propose_task_graph",
        "propose_plan",
        "answer_operator",
        "request_clarification",
        "escalate",
    ]
    graph_schema = calls[0].kwargs["tools"][1]
    graph_node_schema = graph_schema["function"]["parameters"]["properties"]["nodes"]["items"]
    assert "robot_id" in graph_node_schema["properties"]
    assert "robot_id" not in graph_node_schema["required"]
    belief_id_schema = (
        graph_schema["function"]["parameters"]["properties"]["nodes"][
            "items"
        ]["properties"]["belief_assumptions"]["items"]["properties"][
            "belief_id"
        ]
    )
    assert "enum" not in belief_id_schema
    assert graph_schema["function"]["parameters"]["properties"]["nodes"][
        "items"
    ]["properties"]["belief_assumptions"]["maxItems"] == 0

    first_turn = json.loads(calls[0].kwargs["messages"][1]["content"])
    second_turn = json.loads(calls[1].kwargs["messages"][1]["content"])
    third_turn = json.loads(calls[2].kwargs["messages"][1]["content"])
    first_context = first_turn["planning_context"]
    second_context = second_turn["planning_context"]
    third_context = third_turn["planning_context"]
    assert first_context["authoritative"]["observations"] == []
    assert "battery_percent" not in calls[0].kwargs["messages"][0]["content"]
    assert second_context["authoritative"]["observations"][0]["data"][
        "robot"
    ]["battery_percent"] == 20.0
    assert [
        item["data"]["robot"]["battery_percent"]
        for item in third_context["authoritative"]["observations"]
    ] == [20.0, 85.0]
    assert all(
        item["authoritative"]["snapshot_contract"]["snapshot_id"]
        == "mission-1:state:1"
        for item in (first_context, second_context, third_context)
    )
    assert first_context["context_policy"][
        "safety_critical_context_preserved"
    ] is True


def test_llm_policy_compiles_semantic_graph_and_allocates_robot() -> None:
    provider = MagicMock()
    provider.chat_completion.return_value = _response(
        "propose_task_graph",
        _graph_arguments(),
        call_id="semantic-graph",
    )
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "proposed"
    assert result.planning_result is not None
    assert result.planning_result.graph_proposal is not None
    assert result.planning_result.plan is not None
    subtask = result.planning_result.plan.subtasks[0]
    assert subtask.node_id == "search_point_alpha"
    assert subtask.robot_id == "robot-b"
    assert subtask.target["pose"] == {
        "x": 2.0,
        "y": 1.5,
        "yaw": 0.0,
    }
    assert result.task_graph is not None
    node = result.task_graph.nodes[0]
    assert node.node_id == "search_point_alpha"
    assert node.robot_id == "robot-b"
    assert node.completion_goal == "目标点周边搜索完成并上报受困人员位置"
    assert {condition.kind for condition in node.preconditions} == {
        "robot_enabled",
        "robot_has_capability",
        "emergency_stop_inactive",
    }
    assert result.to_dict()["graph_proposal"]["nodes"][0]["node_id"] == (
        "search_point_alpha"
    )


@pytest.mark.parametrize("robots_online", [True, False])
def test_llm_receives_chronological_prior_messages_and_can_answer_without_plan(robots_online):
    provider = MagicMock()
    provider.chat_completion.return_value = _response(
        "answer_operator", {"message": "上一任务在规划阶段失败，尚未下发动作。"}, call_id="answer",
    )
    runtime, snapshot, context, _ = _runtime(provider)
    context = replace(context, available_robots=context.available_robots if robots_online else [], conversation_history=[
        {"record_id": "newer", "content": {"role": "assistant", "content": {"message": "目标校验失败"}}},
        {"record_id": "older", "content": {"role": "user", "content": {"text": "去检查点然后返回"}}},
    ])
    result = runtime.deliberate(mission_id="mission-1", command="为什么失败？",
                                state_snapshot=snapshot, planner_context=context)
    assert result.status == "answered"
    assert result.task_graph is None
    assert result.planning_result.plan is None
    messages = provider.chat_completion.call_args.kwargs["messages"]
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert "去检查点然后返回" in messages[1]["content"]
    assert "目标校验失败" in messages[2]["content"]
    assert "conversation_history" not in json.loads(messages[-1]["content"])["planning_context"]["advisory"]


def test_llm_history_tool_reads_local_evidence_then_answers():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "mission-old", "offset": 8}, call_id="read-history"),
        _response("answer_operator", {"message": "mission-old 的导航曾重试一次。"}, call_id="answer-history"),
    ]
    runtime, snapshot, context, _ = _runtime(provider)
    reader = MagicMock(return_value={"mission_id": "mission-old", "records": [{"retries": 1}]})
    context = replace(context, history_reader=reader)
    result = runtime.deliberate(mission_id="mission-1", command="总结上一任务",
                                state_snapshot=snapshot, planner_context=context)
    assert result.status == "answered"
    assert result.observations[0].authoritative is False
    reader.assert_called_once_with("mission-old", 8)
    second_payload = json.loads(provider.chat_completion.call_args.kwargs["messages"][-1]["content"])
    assert "mission-old" in json.dumps(second_payload["planning_context"]["advisory"])
    assert "mission-old" not in json.dumps(second_payload["planning_context"]["authoritative"]["observations"])


def test_history_tool_cannot_read_unlinked_mission():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "private-other"}, call_id="read-history"),
        _response("answer_operator", {"message": "没有可访问的记录。"}, call_id="answer-history"),
    ]
    runtime, snapshot, context, _ = _runtime(provider)
    reader = MagicMock(side_effect=ValueError("Historical task is not linked to this authenticated conversation."))
    result = runtime.deliberate(mission_id="mission-1", command="总结任务",
                                state_snapshot=snapshot, planner_context=replace(context, history_reader=reader))
    assert result.status == "answered"
    assert result.attempts[0].reason_code == "history_read_denied"
    assert result.observations == ()


def test_llm_can_select_visual_history_and_receives_it_as_advisory():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "mission-old", "view": "visual"}, call_id="visual-history"),
        _response("answer_operator", {"message": "mission-old 有一条视觉分析，图片 frame.jpg。"}, call_id="answer-visual"),
    ]
    runtime, snapshot, context, _ = _runtime(provider)
    reader = MagicMock(return_value={"mission_id": "mission-old", "view": "visual", "offset": 0, "records": [
        {"record_id": "visual-1", "image": {"relative_path": "frame.jpg"}, "status": "observed"},
    ]})
    result = runtime.deliberate(mission_id="mission-1", command="刚才相机看到了什么？不要移动",
                                state_snapshot=snapshot, planner_context=replace(context, history_reader=reader))
    reader.assert_called_once_with("mission-old", 0, view="visual")
    assert result.status == "answered" and result.task_graph is None
    assert result.observations[0].authoritative is False
    messages = provider.chat_completion.call_args.kwargs["messages"]
    assert "frame.jpg" in messages[-1]["content"]


def test_repeated_history_page_is_rejected_without_repeating_io():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "mission-old"}, call_id="read-1"),
        _response("read_task_history", {"mission_id": "mission-old"}, call_id="read-2"),
        _response("answer_operator", {"message": "只能核实已取得的证据，不能推断未记录内容。"}, call_id="answer"),
    ]
    runtime, snapshot, context, _ = _runtime(provider)
    reader = MagicMock(return_value={"mission_id": "mission-old", "offset": 0, "next_offset": 3, "records": []})
    result = runtime.deliberate(mission_id="mission-1", command="总结上一任务",
                                state_snapshot=snapshot, planner_context=replace(context, history_reader=reader))
    assert result.status == "answered"
    reader.assert_called_once_with("mission-old", 0)
    assert len(result.observations) == 1
    assert result.attempts[1].reason_code == "repeated_history_read"
    final_payload = provider.chat_completion.call_args.kwargs["messages"][-1]["content"]
    assert "next_offset=3" in final_payload


def test_history_finalization_exposes_only_answer_tool_and_works_without_online_robots():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "mission-old", "view": "visual"}, call_id="history-1"),
        _response("read_task_history", {"mission_id": "mission-old", "view": "visual", "offset": 1}, call_id="history-2"),
        _response("answer_operator", {"message": "mission-old 在 07:55 观察到灰色地面；图片 frame.jpg。剩余记录未取全。"}, call_id="answer"),
    ]
    runtime, snapshot, context, _ = _runtime(provider, limits=MissionDeliberationLimits(max_history_queries=2))
    reader = MagicMock(side_effect=lambda mid, offset, **options: {
        "mission_id": mid, "view": "visual", "offset": offset, "total_records": 3, "next_offset": offset + 1,
        "records": [{"record_id": f"visual-{offset}", "observed_at": "07:55", "content": {
            "summary": "灰色地面", "image": {"relative_path": "frame.jpg"},
        }}],
    })
    result = runtime.deliberate(
        mission_id="mission-1", command="总结历史观察，不移动或拍照", state_snapshot=snapshot,
        planner_context=replace(context, available_robots=[], history_reader=reader),
    )
    assert result.status == "answered" and result.reason_code == "operator_answer"
    assert result.task_graph is None and result.observation_request is None
    assert provider.chat_completion.call_count == 3 and reader.call_count == 2
    final_call = provider.chat_completion.call_args.kwargs
    assert [tool["function"]["name"] for tool in final_call["tools"]] == ["answer_operator"]
    assert "最终只读收尾" in final_call["messages"][0]["content"]
    assert "剩余 0 次" in final_call["messages"][0]["content"]
    assert "frame.jpg" in final_call["messages"][-1]["content"]


def test_answer_finalization_provider_failure_preserves_partial_evidence():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response("read_task_history", {"mission_id": "mission-old", "view": "visual"}, call_id="history"),
        RuntimeError("fake provider unavailable"),
    ]
    runtime, snapshot, context, _ = _runtime(provider, limits=MissionDeliberationLimits(max_history_queries=1))
    reader = MagicMock(return_value={
        "mission_id": "mission-old", "view": "visual", "offset": 0, "total_records": 2,
        "records": [{"record_id": "visual-1", "observed_at": "07:55", "content": {
            "summary": "灰色地面", "image": {"relative_path": "frame.jpg"},
        }}],
    })
    result = runtime.deliberate(
        mission_id="mission-1", command="总结历史观察，不移动或拍照", state_snapshot=snapshot,
        planner_context=replace(context, history_reader=reader),
    )
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert "mission-old" in result.message and "frame.jpg" in result.message
    assert "1 条记录未读取" in result.message and "不是完整的模型总结" in result.message
    assert reader.call_count == 1 and result.task_graph is None


def test_small_context_reports_clipped_page_then_recovers_it_in_answer_only_turn():
    provider = MagicMock()
    calls = []

    def complete(**kwargs):
        calls.append(kwargs)
        payload = json.loads(kwargs["messages"][-1]["content"])["planning_context"]
        if len(calls) == 1:
            return _response("read_task_history", {"mission_id": "mission-old", "view": "visual"}, call_id="read")
        if len(calls) == 2:
            assert payload["context_policy"]["omitted_advisory_items"] > 0
            assert "large-visual-record" not in kwargs["messages"][-1]["content"]
            return _response("read_task_history", {"mission_id": "mission-old", "view": "visual"}, call_id="repeat")
        assert [tool["function"]["name"] for tool in kwargs["tools"]] == ["answer_operator"]
        assert "large-visual-record" in kwargs["messages"][-1]["content"]
        return _response("answer_operator", {"message": "根据已保存视觉记录：灰色地面；图片 frame.jpg。"}, call_id="answer")

    provider.chat_completion.side_effect = complete
    runtime, snapshot, context, _ = _runtime(provider, limits=MissionDeliberationLimits(max_history_queries=2))
    reader = MagicMock(return_value={
        "mission_id": "mission-old", "view": "visual", "offset": 0, "total_records": 1, "next_offset": None,
        "records": [{"record_id": "large-visual-record", "content": {
            "status": "observed", "summary": "灰色地面和黑色区域。" * 250,
            "image": {"relative_path": "frame.jpg"},
        }}],
    })
    result = runtime.deliberate(
        mission_id="mission-1", command="只总结之前的视觉记录，不移动", state_snapshot=snapshot,
        planner_context=replace(context, history_reader=reader),
    )
    assert result.status == "answered" and result.reason_code == "operator_answer"
    assert reader.call_count == 1 and provider.chat_completion.call_count == 3


@pytest.mark.parametrize("requested_limit", [20, 50])
def test_large_world_pages_reach_model_context_and_finish_after_five_reads(requested_limit):
    raw_entities = [{
        "entity_id": f"visual-entity-{index}", "canonical_name": f"cylinder-{index}",
        "entity_kind": "equipment", "last_seen_at": "2026-10-20T09:15:00+00:00", "last_observed_pose": None,
        "source_mission_ids": ["mission-previous"], "source_robot_ids": ["robot-b"],
        "evidence_event_ids": [f"visual-event-{index}"],
        "attributes": [{"description": "long visual description " * 60, "grounding": "image_only",
                        "position_status": "unknown", "image_sha256": f"image-{index}"}],
    } for index in range(55)]
    assert len(json.dumps(raw_entities[:requested_limit])) > 8000
    provider = MagicMock()
    next_offset = [0]
    calls = []

    def complete(**kwargs):
        calls.append(kwargs)
        payload = json.loads(kwargs["messages"][-1]["content"])["planning_context"]
        if len(calls) > 1:
            observed = payload["advisory"]["agent_tool_observations"]
            pages = [row["data"] for row in observed if row["kind"] == "shared_world_entities"]
            assert pages, "Explicit successful world reads must actually reach the model, not only the audit log"
            latest = max(pages, key=lambda page: page["offset"])
            assert latest["offset"] == next_offset[0]
            assert latest["entities"][0]["source_mission_ids"] == ["mission-previous"]
            assert latest["entities"][0]["last_seen_at"] == "2026-10-20T09:15:00+00:00"
            assert latest["entities"][0]["last_observed_pose"] is None
            assert latest["entities"][0]["grounding"] == "image_only"
            assert not payload["authoritative"]["observations"]
            next_offset[0] = latest["next_offset"]
        if len(calls) == 6:
            assert [tool["function"]["name"] for tool in kwargs["tools"]] == ["answer_operator"]
            return _response("answer_operator", {"message": "已读取的实体缺少物体 map 坐标，不能确认跨帧身份；尚有未读记录。"},
                             call_id="answer")
        assert len(calls) <= 5
        return _response("query_world_memory_entities", {"limit": requested_limit, "offset": next_offset[0]},
                         call_id=f"page-{len(calls)}")

    provider.chat_completion.side_effect = complete
    manager = ModelAwareContextManager(runtime=None, task="mission_planning",
        model_descriptor=ModelDescriptor(id="test-model", name="test", provider="offline", context_window=32768,
                                         max_tokens=4096, supports_tools=True),
        policy=ContextManagementPolicy(output_reserve_tokens=3072))
    planner = LLMMissionPlanner(provider=provider, model_id="test-model", context_manager=manager)
    registry, snapshot = _registry(), _snapshot(_registry())
    reader = MagicMock(side_effect=lambda **query: {
        "entities": raw_entities[query["offset"]:query["offset"] + query["limit"]],
        "offset": query["offset"], "total_entities": len(raw_entities),
    })
    dispatcher = MagicMock()
    result = MissionDeliberationRuntime(registry=registry, policy=planner, agent_tool_runtime=dispatcher,
        limits=MissionDeliberationLimits(max_history_queries=5)).deliberate(
        mission_id="mission-1", command="刚才哪些物体有 map 坐标？哪些是同一个？不移动、不拍照。",
        state_snapshot=snapshot, planner_context=MissionPlannerContext(
            available_robots=[], state_snapshot=snapshot.to_dict(), world_memory_reader=reader,
            conversation_history=[{"turn_id": f"chat-{i}", "text": "prior chat " * 100} for i in range(20)],
            historical_execution=[{"mission_id": f"prior-{i}", "summary": "prior execution " * 100} for i in range(6)],
        ),
    )
    assert result.status == "answered" and result.reason_code == "operator_answer"
    assert reader.call_count == 5 and len(calls) == 6
    assert result.task_graph is None and result.observation_request is None
    assert all(call["max_tokens"] == 3072 for call in calls)
    assert all(len(json.dumps(row.to_dict(), ensure_ascii=False)) < 8000 for row in result.observations)
    for attempt in result.attempts:
        section = next(row for row in attempt.context_manifest["sections"] if row["name"] == "agent_tool_observations")
        assert not section["omission_reasons"].get("item_too_large", 0)
    dispatcher.execute.assert_not_called()


@pytest.mark.parametrize("failure,final_failure", [("length", False), ("length", True), ("rate_limit", False)])
def test_four_history_reads_then_provider_output_truncation_has_bounded_no_action_finalization(failure, final_failure):
    requests = []
    calls = [
        ("read_task_history", {}),
        ("read_task_history", {"mission_id": "mission-new", "view": "visual"}),
        ("read_task_history", {"mission_id": "mission-new", "view": "visual", "offset": 3}),
        ("read_task_history", {"mission_id": "mission-old", "view": "visual"}),
    ]

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        number = len(requests)
        if number <= 4:
            name, arguments = calls[number - 1]
        elif number == 5 and failure == "rate_limit":
            return httpx.Response(429, json={"error": {"message": "rate limit fixture"}})
        elif number == 5 or final_failure:
            assert number <= 6, "An isolated answer must never retry indefinitely"
            return httpx.Response(200, content=(" \n\n " + json.dumps({
                "model": "test-model", "choices": [{"finish_reason": "tool_calls", "native_finish_reason": "length",
                    "message": {"role": "assistant", "content": None, "reasoning": "private-reasoning-sentinel",
                        "tool_calls": [{"id": "unfinished", "function": {"name": "answer_operator",
                            "arguments": '{"message":"private-unfinished-argument-sentinel'}}]}}],
                "usage": {"prompt_tokens": 14000, "completion_tokens": 3072, "total_tokens": 17072},
            })).encode())
        else:
            assert number == 6
            assert [tool["function"]["name"] for tool in payload["tools"]] == ["answer_operator"]
            name, arguments = "answer_operator", {"message": "任务 mission-new 有 5 条、mission-old 有 3 条视觉记录，见各时间和图片证据；物体身份不确定。"}
        return httpx.Response(200, json={
            "model": "test-model", "choices": [{"finish_reason": "tool_calls", "message": {
                "content": None, "tool_calls": [{"id": f"call-{number}", "function": {
                    "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
                }}],
            }}], "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        })

    provider = OpenAICompatProvider(base_url="http://localhost:8080", api_key="test-only",
                                    transport=httpx.MockTransport(handler))
    manager = ModelAwareContextManager(runtime=None, task="mission_planning",
        model_descriptor=ModelDescriptor(id="test-model", name="test", provider="offline", context_window=32768,
                                         max_tokens=4096, supports_tools=True),
        policy=ContextManagementPolicy(output_reserve_tokens=3072))
    planner = LLMMissionPlanner(provider=provider, model_id="test-model", context_manager=manager)
    runtime = MissionDeliberationRuntime(registry=_registry(), policy=planner)
    snapshot = _snapshot(_registry())

    def read(mission_id, offset, **options):
        if mission_id is None:
            return {"tasks": [{"mission_id": "mission-new"}, {"mission_id": "mission-old"}]}
        total = 5 if mission_id == "mission-new" else 3
        end = min(total, offset + 3)
        return {"mission_id": mission_id, "view": "visual", "offset": offset, "total_records": total,
                "next_offset": end if end < total else None, "records": [{
                    "record_id": f"{mission_id}-visual-{index}", "mission_id": mission_id, "robot_id": "robot-b",
                    "observed_at": f"2026-10-20T08:44:{index:02d}+00:00", "content": {
                        "status": "observed", "summary": "灰色地面，物体位置未知。",
                        "image": {"relative_path": f"{mission_id}-frame-{index}.jpg"},
                    },
                } for index in range(offset, end)]}

    reader = MagicMock(side_effect=read)
    result = runtime.deliberate(
        mission_id="mission-1", command="分别总结刚才两次导航的视觉记录，不移动或拍照。", state_snapshot=snapshot,
        planner_context=MissionPlannerContext(available_robots=[], state_snapshot=snapshot.to_dict(), history_reader=reader),
    )
    assert result.status == "answered" and result.task_graph is None and result.observation_request is None
    assert reader.call_count == 4
    assert len(requests) == (5 if failure == "rate_limit" else 6)
    assert all(payload["max_tokens"] == 3072 for payload in requests)
    assert "private-reasoning-sentinel" not in result.message
    assert "private-unfinished-argument-sentinel" not in result.message
    if failure == "length":
        assert result.attempts[4].operation == "finalize_history"
        assert result.attempts[4].reason_code == "provider_response_truncated"
        assert result.attempts[4].context_manifest["model_context"]["output_reserve_tokens"] == 3072
        error = result.attempts[4].context_manifest["model_context"]["provider_error"]
        assert error["native_finish_reason"] == "length" and error["http_status"] == 200
        assert error["usage"]["completion_tokens"] == 3072
        assert "private-reasoning-sentinel" not in json.dumps(error)
        final_payload = json.dumps(requests[-1]["messages"], ensure_ascii=False)
        for mid, count in (("mission-new", 5), ("mission-old", 3)):
            for index in range(count):
                assert f"{mid}-visual-{index}" in final_payload
        assert [tool["function"]["name"] for tool in requests[-1]["tools"]] == ["answer_operator"]
    if final_failure or failure == "rate_limit":
        assert result.reason_code == "history_answer_incomplete"
        assert "不是完整的模型总结" in result.message
        assert "mission-new-frame-4.jpg" in result.message and "mission-old-frame-2.jpg" in result.message
    else:
        assert result.reason_code == "operator_answer"


def test_llm_policy_receives_parser_error_and_repairs_plan_next_round() -> None:
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response(
            "propose_plan",
            _plan_arguments(frame_id="building"),
            call_id="invalid-plan",
        ),
        _response(
            "propose_plan",
            _plan_arguments(),
            call_id="repaired-plan",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "rejected",
        "accepted",
    ]
    second_turn = json.loads(
        provider.chat_completion.call_args_list[1].kwargs["messages"][1]["content"]
    )
    planning_context = second_turn["planning_context"]
    assert "无效的二维 map 目标点" in planning_context["authoritative"][
        "validation_errors"
    ][0]
    assert planning_context["continuity"]["last_plan_proposal"][
        "status"
    ] == "error"


def test_llm_policy_reads_invalidation_evidence_before_plan_revision() -> None:
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response(
            "inspect_mission_state",
            {"kind": "environment_beliefs", "subject_id": "route_blocked"},
            call_id="read-invalidation",
        ),
        _response(
            "propose_plan",
            _plan_arguments(robot_id="robot-b"),
            call_id="revision",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)
    fact = MissionEnvironmentFact(
        fact_id="route-blocked",
        kind="route_blocked",
        value="task-1",
        source="execution_monitor",
        observed_at="2026-07-28T01:00:01+00:00",
        evidence_ids=("route-blocked-evidence",),
        confidence=1.0,
        subject_id="task-1",
    )
    snapshot = MissionStateSnapshotBuilder(
        registry=_registry()
    ).with_environment_facts(
        replace(
            snapshot,
            snapshot_id="mission-1:state:2",
            version=2,
            previous_snapshot_id="mission-1:state:1",
        ),
        (fact,),
        extra_evidence_ids=("route-blocked-evidence",),
    )
    context = replace(context, state_snapshot=snapshot.to_dict())

    result = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
        plan_revision=2,
        supersedes_plan_id="mission-1:plan:1",
        invalidation_evidence_ids=("route-blocked-evidence",),
    )

    assert result.status == "proposed"
    assert result.task_graph is not None
    assert result.task_graph.revision == 2
    calls = provider.chat_completion.call_args_list
    assert "必须调用 inspect_mission_state" in calls[0].kwargs["messages"][0][
        "content"
    ]
    second_turn = json.loads(calls[1].kwargs["messages"][1]["content"])
    planning_context = second_turn["planning_context"]
    assert planning_context["authoritative"]["plan_revision"] == 2
    assert planning_context["continuity"]["supersedes_plan_id"] == (
        "mission-1:plan:1"
    )
    assert planning_context["authoritative"][
        "invalidation_evidence_ids"
    ] == [
        "route-blocked-evidence"
    ]
    assert planning_context["authoritative"]["observations"][0]["data"][
        "environment_beliefs"
    ][0]["evidence_ids"] == ["route-blocked-evidence"]
    revision_graph_schema = calls[1].kwargs["tools"][1]
    revision_belief_schema = (
        revision_graph_schema["function"]["parameters"]["properties"][
            "nodes"
        ]["items"]["properties"]["belief_assumptions"]["items"][
            "properties"
        ]["belief_id"]
    )
    assert revision_belief_schema["enum"] == [
        snapshot.environment_beliefs[0].belief_id
    ]


def test_llm_policy_can_request_observation_only_after_belief_inspection() -> None:
    provider = MagicMock()
    runtime, snapshot, context, _ = _runtime(provider)
    fact = MissionEnvironmentFact(
        fact_id="west-corridor-camera",
        kind="passable",
        value=True,
        source="fixed_camera",
        observed_at="2026-07-28T01:00:00+00:00",
        evidence_ids=("camera-frame-1",),
        confidence=0.6,
        subject_id="west-corridor",
    )
    snapshot = MissionStateSnapshotBuilder(
        registry=_registry()
    ).with_environment_facts(snapshot, (fact,))
    belief_id = snapshot.environment_beliefs[0].belief_id
    context = replace(context, state_snapshot=snapshot.to_dict())
    provider.chat_completion.side_effect = [
        _response(
            "inspect_mission_state",
            {
                "kind": "environment_beliefs",
                "subject_id": belief_id,
            },
            call_id="inspect-belief",
        ),
        _response(
            "request_observation",
            {
                "belief_id": belief_id,
                "target": {
                    "frame_id": "map",
                    "area_id": "west-corridor",
                },
                "capability_required": "victim_search",
                "required_sensor": "thermal_camera",
                "reason": "Confirm west stair passability.",
            },
            call_id="observe-belief",
        ),
    ]

    result = runtime.deliberate(
        mission_id="mission-1",
        command="搜索地图区域 west-corridor 的受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "observation_required"
    assert result.observation_request is not None
    assert result.observation_request.belief_id == belief_id
    calls = provider.chat_completion.call_args_list
    first_tools = {
        tool["function"]["name"]
        for tool in calls[0].kwargs["tools"]
    }
    second_tools = {
        tool["function"]["name"]
        for tool in calls[1].kwargs["tools"]
    }
    assert "request_observation" not in first_tools
    assert "request_observation" in second_tools
    assert result.attempts[-1].outcome == "requested"


def test_llm_policy_escalates_unknown_or_multiple_tool_calls() -> None:
    unknown_provider = MagicMock()
    unknown_provider.chat_completion.return_value = _response(
        "drive_robot",
        {"robot_id": "robot-b"},
        call_id="unsafe-tool",
    )
    runtime, snapshot, context, _ = _runtime(unknown_provider)

    unknown = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert unknown.status == "escalated"
    assert unknown.reason_code == "unexpected_tool_name"
    assert unknown.attempts[0].operation == "escalate"
    assert unknown_provider.chat_completion.call_count == 1

    multiple_provider = MagicMock()
    multiple_provider.chat_completion.return_value = ChatCompletion(
        content=None,
        tool_calls=[
            ToolCall(
                id="one",
                name="inspect_mission_state",
                arguments={"kind": "fleet_state"},
            ),
            ToolCall(
                id="two",
                name="propose_plan",
                arguments=_plan_arguments(),
            ),
        ],
        usage=TokenUsage(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
        ),
        model="test-model",
        finish_reason="tool_calls",
    )
    runtime, snapshot, context, _ = _runtime(multiple_provider)

    multiple = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert multiple.status == "escalated"
    assert multiple.reason_code == "invalid_llm_decision"
    assert len(multiple.attempts) == 1
    assert multiple_provider.chat_completion.call_count == 2
    repair_messages = multiple_provider.chat_completion.call_args_list[
        1
    ].kwargs["messages"]
    assert TOOL_PROTOCOL_REPAIR_MARKER in json.dumps(repair_messages)


def test_llm_policy_recovers_one_invalid_tool_count_without_dispatch() -> None:
    invalid_response = ChatCompletion(
        content=None,
        tool_calls=[
            ToolCall(
                id="duplicate-one",
                name="inspect_mission_state",
                arguments={"kind": "fleet_state"},
            ),
            ToolCall(
                id="duplicate-two",
                name="inspect_mission_state",
                arguments={"kind": "fleet_state"},
            ),
        ],
        usage=TokenUsage(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
        ),
        model="test-model",
        finish_reason="tool_calls",
    )
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        invalid_response,
        _response(
            "propose_plan",
            _plan_arguments(),
            call_id="repaired-plan",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="前往坐标 (2.0, 1.5) 搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "proposed"
    assert result.planning_result is not None
    assert result.planning_result.plan is not None
    assert provider.chat_completion.call_count == 2
    assert len(result.attempts) == 1
    assert result.attempts[0].outcome == "accepted"
    repair_messages = provider.chat_completion.call_args_list[1].kwargs[
        "messages"
    ]
    assert TOOL_PROTOCOL_REPAIR_MARKER in json.dumps(repair_messages)


def test_mission_agent_uses_llm_planner_as_deliberation_policy() -> None:
    registry = _registry()
    planner = LLMMissionPlanner(provider=MagicMock(), model_id="test-model")

    agent = MissionAgent(registry=registry, planner=planner)

    assert agent.mission_deliberation_runtime is not None
    assert agent.mission_deliberation_runtime.policy is planner


def test_mission_agent_runs_llm_read_then_plan_flow_before_dispatch() -> None:
    class AgentClient:
        def __init__(self) -> None:
            self.submissions = []

        def check_presence(self, entry):
            battery = 20 if entry.robot_id == "robot-a" else 85
            return {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": battery,
                    }
                },
            }

        def submit_task(self, entry, **kwargs):
            self.submissions.append((entry.robot_id, kwargs))
            return {
                "status": "accepted",
                "task_id": f"task-{entry.robot_id}",
            }

    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response(
            "inspect_mission_state",
            {"kind": "robot_state", "subject_id": "robot-b"},
            call_id="read-b",
        ),
        _response(
            "propose_plan",
            _plan_arguments(robot_id="robot-b"),
            call_id="plan",
        ),
    ]
    registry = _registry()
    client = AgentClient()
    planner = LLMMissionPlanner(provider=provider, model_id="test-model")
    agent = MissionAgent(
        registry=registry,
        subagent_client=client,
        planner=planner,
    )

    result = agent.plan_and_submit(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        session_id="mission-1",
        use_scheduler=False,
    )

    assert result["status"] == "planned"
    assert [
        attempt["outcome"]
        for attempt in result["deliberation"]["attempts"]
    ] == ["observed", "accepted"]
    assert result["deliberation"]["observations"][0]["data"]["robot"][
        "battery_percent"
    ] == 85.0
    assert client.submissions[0][0] == "robot-b"
    assert provider.chat_completion.call_count == 2


def test_explicit_llm_clarification_cannot_trigger_primitive_fallback() -> None:
    class AgentClient:
        def __init__(self) -> None:
            self.submissions = []

        def check_presence(self, entry):
            return {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": 85,
                    }
                },
            }

        def submit_task(self, entry, **kwargs):
            self.submissions.append((entry.robot_id, kwargs))
            return {"status": "accepted", "task_id": "unexpected-task"}

    provider = MagicMock()
    provider.chat_completion.return_value = _response(
        "request_clarification",
        {
            "message": "请确认受困人员所在区域。",
            "reason_code": "victim_location_required",
        },
        call_id="clarify",
    )
    registry = _registry()
    client = AgentClient()
    agent = MissionAgent(
        registry=registry,
        subagent_client=client,
        planner=LLMMissionPlanner(provider=provider, model_id="test-model"),
        primitive_skills_by_robot={
            "robot-a": ("navigate_to_waypoint",),
            "robot-b": ("navigate_to_waypoint",),
        },
    )

    result = agent.plan_and_submit(
        "前往坐标 (2.0, 1.5) 搜索受困人员",
        session_id="mission-clarify",
        use_scheduler=False,
    )

    assert result["status"] == "clarify"
    assert result["message"] == "请确认受困人员所在区域。"
    assert result["deliberation"]["reason_code"] == "victim_location_required"
    assert client.submissions == []


def test_invented_navigation_target_is_rejected_then_llm_must_clarify() -> None:
    provider = MagicMock()
    invented = _plan_arguments(robot_id="robot-a")
    invented["subtasks"][0]["target"] = {
        "frame_id": "map",
        "pose": {"x": 0.0, "y": 0.0, "yaw": 0.0},
    }
    provider.chat_completion.side_effect = [
        _response("propose_plan", invented, call_id="invented-plan"),
        _response(
            "request_clarification",
            {
                "message": "请提供明确的 map 坐标；当前没有地图候选点证据。",
                "reason_code": "navigation_target_required",
            },
            call_id="clarify-after-rejection",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="随便往前走到一个没有障碍物的地方",
        state_snapshot=snapshot,
        planner_context=context,
        proposal_validators=(
            validate_plan_target_binding,
            validate_plan_2d,
        ),
    )

    assert result.status == "clarification_required"
    assert result.reason_code == "navigation_target_required"
    assert [attempt.outcome for attempt in result.attempts] == [
        "rejected",
        "terminal",
    ]
    assert any(
        "not bound to an explicit coordinate" in error
        for error in result.attempts[0].validation_errors
    )
    second_turn = json.loads(
        provider.chat_completion.call_args_list[1].kwargs["messages"][1][
            "content"
        ]
    )
    assert any(
        "not bound to an explicit coordinate" in error
        for error in second_turn["planning_context"]["authoritative"][
            "validation_errors"
        ]
    )
    system_prompt = provider.chat_completion.call_args_list[0].kwargs[
        "messages"
    ][0]["content"]
    assert "绝不能用 (0,0) 等臆造目标代替" in system_prompt


def test_deliberation_iteration_limit_with_unbound_coordinate_falls_back_to_clarification():
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
    provider = MagicMock()
    # Always try to propose plan with unbound coordinate (99.0, 99.0)
    args = _plan_arguments(robot_id="robot-a")
    args["subtasks"][0]["target"] = {
        "frame_id": "map",
        "pose": {"x": 99.0, "y": 99.0, "yaw": 0.0},
    }
    provider.chat_completion.side_effect = [
        _response(
            "propose_plan",
            args,
            call_id="call-1",
        ),
        _response(
            "propose_plan",
            args,
            call_id="call-2",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(
        provider,
        limits=MissionDeliberationLimits(max_iterations=2),
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="先导航到A点，然后再返回现在的位置",
        state_snapshot=snapshot,
        planner_context=context,
        proposal_validators=(
            validate_plan_target_binding,
            validate_plan_2d,
        ),
    )

    assert result.status == "clarification_required"
    assert result.reason_code == "coordinate_grounding_required"
    assert "请补充说明" in result.message or "请提供" in result.message


def test_repeated_robot_state_read_without_pose_becomes_clarification():
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _response(
            "inspect_mission_state",
            {"kind": "robot_state", "subject_id": "robot-a"},
            call_id="call-1",
        ),
        _response(
            "inspect_mission_state",
            {"kind": "robot_state", "subject_id": "robot-a"},
            call_id="call-2",
        ),
    ]
    runtime, snapshot, context, _ = _runtime(provider)

    result = runtime.deliberate(
        mission_id="mission-1",
        command=(
            "先去坐标 (0.63, 0.54)，再前往 (1.0, 0.0)，"
            "最后返回现在的位置"
        ),
        state_snapshot=snapshot,
        planner_context=context,
        proposal_validators=(
            validate_plan_target_binding,
            validate_plan_2d,
        ),
    )

    assert result.status == "clarification_required"
    assert result.reason_code == "coordinate_grounding_required"
    assert "没有 robot-a 可验证的 map 位姿" in result.message
    assert [attempt.outcome for attempt in result.attempts] == [
        "observed",
        "clarification_requested",
    ]


def test_validate_plan_target_binding_allows_relative_keywords_with_pose_evidence():
    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask

    plan = MissionPlan(
        intent="search",
        command="先导航到坐标 (0.63, 0.54)，然后再返回现在的位置",
        subtasks=[
            MissionSubtask(
                robot_id="robot-a",
                command="前往 (0.63, 0.54)",
                floor=1,
                capability_required="victim_search",
                execution_group=0,
                target={"pose": {"x": 0.63, "y": 0.54, "yaw": 0.0}},
            ),
            MissionSubtask(
                robot_id="robot-a",
                command="返回起点",
                floor=1,
                capability_required="victim_search",
                execution_group=1,
                target={"pose": {"x": -2.0, "y": -0.5, "yaw": 0.0}},
            ),
        ],
    )

    # With state snapshot containing robot pose evidence
    snapshot = {
        "robots": [
            {
                "robot_id": "robot-a",
                "pose": {"x": -2.0, "y": -0.5, "yaw": 0.0, "frame_id": "map"},
            }
        ]
    }

    errors = validate_plan_target_binding(plan, state_snapshot=snapshot)
    assert errors == []


def test_validate_plan_target_binding_explicit_axis_format():
    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask

    plan = MissionPlan(
        intent="navigation",
        command="前往 x=0.63, y=0.54 的位置",
        subtasks=[
            MissionSubtask(
                robot_id="robot-a",
                command="前往目标点",
                floor=1,
                capability_required="navigation",
                execution_group=0,
                target={"pose": {"x": 0.63, "y": 0.54, "yaw": 0.0}},
            ),
        ],
    )

    errors = validate_plan_target_binding(plan)
    assert errors == []
