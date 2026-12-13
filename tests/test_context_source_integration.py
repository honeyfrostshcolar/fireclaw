"""Host binding, restart and model-facing integration for unified source reads."""
from dataclasses import replace
import json

import pytest

from fireclaw_core.agent.loop_checkpoint import JsonlAgentLoopCheckpointStore
from fireclaw_core.agent.robot_agent import LLMRobotAgentPlanner, RobotAgentPlannerError, RobotAgentTaskEnvelope
from fireclaw_core.agent.robot_deliberation import (
    LLMRobotAgentDecisionPolicy, RobotAgentDecision, RobotAgentDeliberationLimits, RobotAgentDeliberationRuntime,
)
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
from fireclaw_core.memory.context_sources import ContextSourceReader, READ_CONTEXT_SOURCE_TOOL
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.memory_lifecycle import MissionMemoryLifecycleStore
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.planner_memory_context import PlannerMemoryContextBuilder, PlannerMemoryContextRequest
from fireclaw_core.memory.memory_retrieval import RetrievedMemory
from fireclaw_core.mission.conversation import ConversationHistory
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import MissionDeliberationDecision, MissionDeliberationRuntime
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.mission_memory import MissionMemoryRecord
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_core.task.task_contract import StructuredRobotTask


def host(tmp_path, *, mode="simulation"):
    store = EmbodiedMemoryStore(tmp_path / "memory.jsonl")
    lifecycle = MissionMemoryLifecycleStore(
        store=store, lifecycle_path=tmp_path / "lifecycle.jsonl", knowledge_path=tmp_path / "knowledge.jsonl",
        runtime_mode=mode, audit_dir=tmp_path / "audit",
    )
    agent = MissionAgent(registry=RobotRegistry([]), mission_memory=store.evidence_store,
                         embodied_runtime_mode=mode, memory_lifecycle=lifecycle)
    return agent, store, lifecycle


def observe(store, *, mission="old-task", event_id="observation", text="original", mode="simulation", sensitivity="standard"):
    return EmbodiedMemoryProducer(store, producer_type="perception", producer_id="camera").record_event(
        mission_id=mission, event_id=event_id, event_type="observation", source_type="vision",
        runtime_mode=mode, robot_id="robot", sensor_id="rgb", confidence=0.8,
        evidence_kind="sensor_evidence", observed_at="2026-10-20T10:00:00+00:00",
        sensitivity=sensitivity, payload={"summary": text, "non_projected": {"original_only": True}},
    )


def sources(agent, *, allowed=None, operator=None, conversation="conversation-a"):
    return agent.context_source_reader("question", operator, conversation_id=conversation,
                                      allowed_missions=lambda: list(allowed or ()))


def test_host_binding_rechecks_task_links_lifecycle_runtime_and_caller(tmp_path):
    agent, store, lifecycle = host(tmp_path)
    event = observe(store)
    granted = ["old-task"]
    first = agent.context_source_reader("question", DEFAULT_LOCAL_OPERATOR, conversation_id="conversation-a",
                                       allowed_missions=lambda: list(granted))
    reference = first.register(event.to_mission_record().to_dict(), kind="historical_execution")
    assert first(source_ref=reference, field="/content/non_projected/original_only")["text"] == "true"
    assert sources(agent, allowed=granted, operator=DEFAULT_LOCAL_OPERATOR)(source_ref=reference)["record_complete"]
    for other in (
        sources(agent, allowed=granted, operator=replace(DEFAULT_LOCAL_OPERATOR, operator_id="other")),
        sources(agent, allowed=granted, operator=DEFAULT_LOCAL_OPERATOR, conversation="other"),
        sources(agent, allowed=granted, operator=replace(DEFAULT_LOCAL_OPERATOR, control_scopes=("state.read",))),
    ):
        with pytest.raises(ValueError):
            other(source_ref=reference)
    granted.clear()
    with pytest.raises(ValueError, match="scope"):
        first(source_ref=reference)
    granted.append("old-task")
    lifecycle.archive_mission("old-task", actor_id="operator", reason="retained for audit", mission_status="succeeded")
    with pytest.raises((ValueError, RuntimeError)):
        first(source_ref=reference)
    other_mode, _, _ = host(tmp_path, mode="real")
    with pytest.raises(ValueError):
        sources(other_mode, allowed=granted, operator=DEFAULT_LOCAL_OPERATOR)(source_ref=reference)


def test_registering_wrong_task_or_restricted_event_is_not_an_access_grant(tmp_path):
    agent, store, _ = host(tmp_path)
    event = observe(store, sensitivity="restricted")
    reader = sources(agent, allowed=["old-task"])
    with pytest.raises(ValueError, match="Restricted"):
        reader.register(event.to_mission_record().to_dict(), kind="historical_execution")
    event = observe(store, event_id="other", mission="unlinked")
    with pytest.raises(ValueError, match="scope"):
        reader.register(event.to_mission_record().to_dict(), kind="historical_execution")


def test_host_reader_keeps_source_identity_but_separates_question_delivery(tmp_path):
    agent, store, _ = host(tmp_path)
    original = observe(store).to_mission_record().to_dict()
    kwargs = {"conversation_id": "conversation-a", "allowed_missions": lambda: ["old-task"]}
    first = agent.context_source_reader("first-question", DEFAULT_LOCAL_OPERATOR, **kwargs)
    reference = first.register(original, kind="historical_execution")
    initial = first(source_ref=reference, field="/content/summary")
    assert initial["field_coverage"]["newly_delivered"] == len("original")
    resumed = agent.context_source_reader("first-question", DEFAULT_LOCAL_OPERATOR, **kwargs)
    assert resumed(source_ref=reference, field="/content/summary")["field_coverage"]["newly_delivered"] == 0
    later = agent.context_source_reader("next-question", DEFAULT_LOCAL_OPERATOR, **kwargs)
    assert later.register(original, kind="historical_execution") == reference
    assert later(source_ref=reference, field="/content/summary")["field_coverage"]["newly_delivered"] == len("original")


def test_canonical_mission_memory_ref_restores_provenance_not_just_planner_projection(tmp_path):
    agent, store, lifecycle = host(tmp_path)
    original = observe(store, mission="question", text="long observation " * 1000)
    reader = agent.context_source_reader("question")
    class Retriever:
        def retrieve(self, query, *, scope, limit=5):
            return [RetrievedMemory(record_id=original.event_id, mission_id="question", record_type="observation",
                                    content={"summary": "FORGED INDEX CONTENT"}, score=1.0,
                                    created_at=original.to_mission_record().created_at, source="lexical")]
    # A historical retrieval candidate, not a fresh current-state observation.
    # The authority map, never the retriever payload, supplies the original.
    facade = MissionMemoryFacade(store=store, runtime_mode="simulation", lifecycle=lifecycle)
    builder = PlannerMemoryContextBuilder(mission_memory=store.evidence_store, facade=facade, lifecycle=lifecycle,
                                          memory_retriever=Retriever())
    built = builder.build(PlannerMemoryContextRequest(command="read", mission_id="question", runtime_mode="simulation",
                                                       requester_id="operator", scopes=frozenset({"state.read"})),
                          source_reader=reader)
    item = next(item for item in built.memories if item.get("record_id") == original.event_id)
    metadata = reader(source_ref=item["source_ref"], field="/content/_embodied")
    assert json.loads(metadata["text"])["provenance"]["evidence_kind"] == "sensor_evidence"
    assert item["can_authorize_action"] is False


def test_reusable_original_is_not_readable_after_approval_revocation(tmp_path):
    agent, store, lifecycle = host(tmp_path)
    event = observe(store)
    knowledge = lifecycle.approve_knowledge(
        source_mission_id="old-task", source_event_ids=[event.event_id], knowledge_type="procedure",
        title="approved procedure", content={"text": "retained procedure"}, tags=[],
        actor_id="operator", reason="reviewed",
    )
    reader = agent.context_source_reader("question")
    reference = reader.register(knowledge.to_dict(), kind="retrieved_memories")
    assert reader(source_ref=reference, field="/approval_reason")["text"] == "reviewed"
    lifecycle.revoke_knowledge(knowledge.knowledge_id, actor_id="operator", reason="unsafe")
    with pytest.raises(ValueError, match="approved"):
        reader(source_ref=reference)


def test_gateway_visual_history_keeps_original_fields_behind_its_card(tmp_path):
    agent, store, _ = host(tmp_path)
    event = observe(store, text="observation " * 2000 + "TAIL")
    history = ConversationHistory(tmp_path / "conversation.jsonl")
    history.append(operator_id=DEFAULT_LOCAL_OPERATOR.operator_id, conversation_id="conversation-a",
                   role="user", content={"text": "old request"}, mission_id="old-task")
    gateway = MissionGateway(MissionGatewayConfig(port=0), mission_agent=agent, registry=agent.registry,
                             conversation_history=history)
    reader = agent.context_source_reader("question", DEFAULT_LOCAL_OPERATOR, conversation_id="conversation-a",
                                       allowed_missions=lambda: history.mission_ids(DEFAULT_LOCAL_OPERATOR.operator_id, "conversation-a"))
    before = store.evidence_store.path.read_bytes()
    result = gateway._read_conversation_task_history(
        DEFAULT_LOCAL_OPERATOR.operator_id, "conversation-a", mission_id="old-task", view="observations", source_reader=reader,
    )
    row = next(row for row in result["records"] if row.get("record_id") == event.event_id)
    assert row["details_complete"] is False
    field = reader(source_ref=row["source_ref"], field="/content/non_projected")
    assert json.loads(field["text"]) == {"original_only": True}
    assert not result["evidence_complete"]
    assert store.evidence_store.path.read_bytes() == before


def completion(name, arguments):
    return ChatCompletion(content=None, tool_calls=[ToolCall(id="call", name=name, arguments=arguments)],
                          usage=TokenUsage(10, 20, 30), model="test", finish_reason="tool_calls")


class RobotSourceRuntime:
    def __init__(self, window, expected, *, plan=False):
        self.window, self.expected, self.plan = window, expected, plan
        self.parts, self.calls = [], []
        self.next_read = None

    def select_model(self, *, task):
        return ModelDescriptor(id="test", name="test", provider="local", context_window=self.window,
                               max_tokens=8192, supports_tools=True)

    def status(self):
        return {"model": "test"}

    def chat_completion(self, *, messages, tools, max_tokens, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        advisory = json.loads(messages[-1]["content"])["planning_context"]["advisory"]
        values = advisory.get("entity_memory_results", []) if self.plan else advisory.get("context_query_results", [])
        reads = [value.get("result" if self.plan else "output", {}) for value in values
                 if value.get("tool_name") == READ_CONTEXT_SOURCE_TOOL]
        if reads and "text" in reads[0]:
            result = reads[0]
            if not self.parts or result["offset"] == len("".join(self.parts)):
                self.parts.append(result["text"])
            self.next_read = result.get("next_read")
        if not self.parts:
            reference = advisory["session_history"][0]["source_ref"]
            return completion(READ_CONTEXT_SOURCE_TOOL, {"source_ref": reference, "field": "/detail"})
        if self.next_read:
            return completion(READ_CONTEXT_SOURCE_TOOL, self.next_read)
        assert "".join(self.parts) == self.expected
        if self.plan:
            return completion("create_robot_local_plan", {"intent": "diagnostic", "steps": [
                {"skill_name": "inspect_fixture", "inputs": {}},
            ]})
        return completion("complete_robot_task", {"message": "原文已读完。", "message_locale": "zh-CN"})


def robot_task():
    return StructuredRobotTask(task_id="read-only", task_type="diagnostic", robot_id="robot", mission_id="task-parent",
                               target={}, required_skills=[], command="只读原文，不执行动作")


@pytest.mark.parametrize("window", [8192, 131072])
def test_robot_actual_model_payloads_receive_exact_chunks_without_spending_action_budget(tmp_path, window):
    expected = "机器人原文" * 4000 + "TAIL"
    provider = RobotSourceRuntime(window, expected)
    actions = []
    runtime = RobotAgentDeliberationRuntime(
        policy=LLMRobotAgentDecisionPolicy(provider), limits=RobotAgentDeliberationLimits(max_iterations=2, max_context_queries=1),
        checkpoint_store=JsonlAgentLoopCheckpointStore(tmp_path / "robot-checkpoints.jsonl"),
        source_scope={"runtime_mode": "simulation"},
    )
    result = runtime.run(robot_task(), fallback_robot_id="robot",
                         context_provider=lambda: {"session_history": [{"record_id": "history", "detail": expected}]},
                         execute_skill=lambda step: actions.append(step))
    assert result.status == "completed" and not actions
    assert "".join(provider.parts) == expected
    assert all(call["max_tokens"] == 2048 for call in provider.calls)
    state = runtime.checkpoint_store.latest("robot:robot:task:read-only").adapter_state
    assert state["context_query_count"] == 0 and state["skill_execution_count"] == 0
    assert state["source_continuations"] == len(provider.calls) - 1


def test_robot_legacy_plan_can_expand_history_before_returning_a_plan(tmp_path):
    expected = "原始局部规划参考" * 3000 + "TAIL"
    provider = RobotSourceRuntime(32768, expected, plan=True)
    planner = LLMRobotAgentPlanner(provider, source_cache_path=tmp_path / "robot-sources.sqlite3")
    envelope = RobotAgentTaskEnvelope(task_id="read-plan", mission_id="parent", robot_id="robot",
                                      command="prepare", task_type="diagnostic", target={}, allowed_skills=["inspect_fixture"],
                                      required_skills=["inspect_fixture"], constraints={}, risk_level="low", operator_id="operator")
    result = planner.plan(envelope, context={"session_history": [{"record_id": "history", "detail": expected}]})
    assert result.steps[0].skill_name == "inspect_fixture"
    assert "".join(provider.parts) == expected and all(call["max_tokens"] == 2048 for call in provider.calls)


class ResumableSourcePolicy:
    def __init__(self, text, *, crash=False):
        self.text, self.crash, self.calls = text, crash, 0
    def decide(self, request):
        self.calls += 1
        observations = [item for item in request.observations if item.tool_name == READ_CONTEXT_SOURCE_TOOL]
        if not observations:
            reference = request.source_reader.register({"detail": self.text}, kind="session_history")
            arguments = {"source_ref": reference, "field": "/detail"}
        else:
            if self.crash:
                raise SystemExit("simulated crash after committed source read")
            arguments = observations[-1].output.get("next_read")
            if arguments is None:
                return RobotAgentDecision(operation="complete", message="done")
        return RobotAgentDecision(operation="query_context", message="read", tool_name=READ_CONTEXT_SOURCE_TOOL, inputs=arguments)


def test_robot_source_snapshot_and_progress_counters_survive_restart(tmp_path):
    checkpoints = JsonlAgentLoopCheckpointStore(tmp_path / "checkpoints.jsonl")
    text = "original " * 4000 + "TAIL"
    first = RobotAgentDeliberationRuntime(policy=ResumableSourcePolicy(text, crash=True), checkpoint_store=checkpoints,
                                         source_scope={"runtime_mode": "simulation"})
    with pytest.raises(SystemExit):
        first.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: {}, execute_skill=lambda step: pytest.fail("physical action"))
    state = checkpoints.latest("robot:robot:task:read-only").adapter_state
    assert state["source_continuations"] == 1
    second = RobotAgentDeliberationRuntime(policy=ResumableSourcePolicy(text), checkpoint_store=checkpoints,
                                          source_scope={"runtime_mode": "simulation"})
    result = second.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: {},
                         execute_skill=lambda step: pytest.fail("physical action"))
    assert result.status == "completed"
    reads = [item for item in result.observations if item.tool_name == READ_CONTEXT_SOURCE_TOOL]
    assert "".join(item.output["text"] for item in reads) == text
    assert checkpoints.latest("robot:robot:task:read-only").adapter_state["source_continuations"] == len(reads)


def test_robot_recovery_refuses_another_runtime_world_scope_before_any_operation(tmp_path):
    checkpoints = JsonlAgentLoopCheckpointStore(tmp_path / "checkpoints.jsonl")
    first = RobotAgentDeliberationRuntime(policy=ResumableSourcePolicy("long " * 4000, crash=True),
                                         checkpoint_store=checkpoints, source_scope={"runtime_mode": "simulation"})
    with pytest.raises(SystemExit):
        first.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: {}, execute_skill=lambda step: pytest.fail("action"))
    policy = ResumableSourcePolicy("long " * 4000)
    other = RobotAgentDeliberationRuntime(policy=policy, checkpoint_store=checkpoints, source_scope={"runtime_mode": "real"})
    with pytest.raises(RobotAgentPlannerError, match="scope"):
        other.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: pytest.fail("context"),
                  execute_skill=lambda step: pytest.fail("action"))
    assert policy.calls == 0


def test_robot_source_quota_is_bounded_and_does_not_execute_actions(tmp_path):
    policy = ResumableSourcePolicy("long " * 4000)
    runtime = RobotAgentDeliberationRuntime(policy=policy, limits=RobotAgentDeliberationLimits(max_source_continuations=1))
    result = runtime.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: {},
                         execute_skill=lambda step: pytest.fail("action"))
    assert result.status == "blocked" and result.reason_code == "context_source_limit"
    assert sum(item.reason_code == "context_source_progress" for item in result.observations) == 1


def test_cancelled_robot_does_not_start_source_or_model_work(tmp_path):
    policy = ResumableSourcePolicy("long " * 4000)
    runtime = RobotAgentDeliberationRuntime(policy=policy)
    result = runtime.run(robot_task(), fallback_robot_id="robot", context_provider=lambda: pytest.fail("context"),
                         execute_skill=lambda step: pytest.fail("action"), cancellation_requested=lambda: True)
    assert result.status == "cancelled" and policy.calls == 0


class ReportRuntime:
    def __init__(self, expected):
        self.expected, self.parts, self.calls = expected, [], []
        self.cursor = None
    def status(self):
        return {"model": "report"}
    def chat_completion(self, *, messages, tools, max_tokens, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        payload = json.loads(messages[-1]["content"])
        assert payload["mission_status"] == "completed"
        assert payload["execution_facts"]["subtasks"] == [{"task_id": "one", "robot_id": "robot", "status": "completed"}]
        reads = payload["source_reads"]
        if reads and "text" in reads[0]["data"]:
            data = reads[0]["data"]
            self.parts.append(data["text"])
            self.cursor = data.get("next_read")
        if not self.parts:
            return completion(READ_CONTEXT_SOURCE_TOOL, {"source_ref": payload["trace"]["source_ref"], "field": "/details"})
        if self.cursor:
            return completion(READ_CONTEXT_SOURCE_TOOL, self.cursor)
        assert "".join(self.parts) == self.expected
        return ChatCompletion(content='{"summary":"已依据原始记录完成报告。"}', tool_calls=[],
                              usage=TokenUsage(10, 20, 30), model="report", finish_reason="stop")


def test_final_report_can_expand_original_details_without_weakening_terminal_facts(tmp_path):
    text = "完整报告原文" * 3500 + "TAIL"
    provider = ReportRuntime(text)
    planner = LLMMissionPlanner(provider_runtime=provider)
    reader = ContextSourceReader(principal={"role": "report", "mission": "task"}, path=tmp_path / "sources.sqlite3")
    trace = {"mission_id": "task", "status": "completed", "details": text,
             "subtasks": [{"task_id": "one", "robot_id": "robot", "status": "completed"}]}
    original = json.dumps(trace, ensure_ascii=False, sort_keys=True)
    report = planner.generate_final_report(mission_id="task", command="report", mission_status="completed", trace=trace, source_reader=reader)
    assert report["summary"] == "已依据原始记录完成报告。"
    assert "".join(provider.parts) == text
    assert all(call["max_tokens"] == 3072 for call in provider.calls)
    assert json.dumps(trace, ensure_ascii=False, sort_keys=True) == original
    assert all({tool["function"]["name"] for tool in call["tools"]} <= {READ_CONTEXT_SOURCE_TOOL} for call in provider.calls)


class LegacyMissionRuntime:
    def __init__(self, expected):
        self.expected, self.parts, self.calls = expected, [], []
        self.cursor = None
    def status(self):
        return {"model": "legacy-plan"}
    def chat_completion(self, *, messages, tools, max_tokens, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        payload = json.loads(messages[-1]["content"])["planning_context"]
        assert payload["authoritative"]["command"] == "去 map 坐标 (1, 2)"
        advisory = payload["advisory"]
        if advisory["source_reads"]:
            data = advisory["source_reads"][0]["data"]
            if "text" in data:
                self.parts.append(data["text"])
                self.cursor = data.get("next_read")
        if not self.parts:
            return completion(READ_CONTEXT_SOURCE_TOOL, {"source_ref": advisory["retrieved_memories"][0]["source_ref"], "field": "/detail"})
        if self.cursor:
            return completion(READ_CONTEXT_SOURCE_TOOL, self.cursor)
        assert "".join(self.parts) == self.expected
        return completion("create_mission_plan", {"intent": "patrol", "subtasks": [{
            "robot_id": "robot", "command": "去 map 坐标 (1, 2)", "capability_required": "patrol",
            "target": {"frame_id": "map", "pose": {"x": 1, "y": 2, "yaw": 0}}, "execution_group": 0,
        }]})


def test_legacy_mission_plan_uses_the_same_source_reader_and_returns_only_a_proposal(tmp_path):
    text = "原始规划参考" * 3000 + "TAIL"
    provider = LegacyMissionRuntime(text)
    planner = LLMMissionPlanner(provider_runtime=provider)
    reader = ContextSourceReader(principal={"role": "plan"}, path=tmp_path / "sources.sqlite3")
    context = MissionPlannerContext(
        available_robots=[RobotRegistryEntry(robot_id="robot", base_url="http://robot.invalid", capabilities=("patrol",))],
        retrieved_memories=[{"record_id": "history", "detail": text}], source_reader=reader,
    )
    result = planner.plan("去 map 坐标 (1, 2)", context)
    assert result.status == "planned" and result.plan.subtasks[0].target["pose"]["x"] == 1
    assert "".join(provider.parts) == text
    assert all(call["max_tokens"] == 3072 for call in provider.calls)
    assert all({tool["function"]["name"] for tool in call["tools"]} <= {"create_mission_plan", READ_CONTEXT_SOURCE_TOOL}
               for call in provider.calls)


def test_private_context_reference_cannot_be_used_as_a_world_evidence_snapshot(tmp_path):
    from fireclaw_core.memory.world_scope import WorldMemoryScope
    world = WorldMemoryScope("world", "map", "v1", "map", "team")
    store = EmbodiedMemoryStore(tmp_path / "world.jsonl", world_scope=world)
    facade = MissionMemoryFacade(store=store, runtime_mode="simulation")
    private = ContextSourceReader(principal={"actor": "operator", "conversation": "private"}, path=tmp_path / "sources.sqlite3")
    reference = private.register({"text": "private chat"}, kind="conversation_history")
    access = MemoryAccessContext(mission_id="question", runtime_mode="simulation", requester_id="operator",
                                 scopes=frozenset({"state.read"}))
    with pytest.raises(ValueError, match="unavailable|unauthorized"):
        facade.read_world_evidence(access, snapshot_id=reference, event_id="anything")


@pytest.mark.parametrize("extra", [{"max_chars": 64000}, {"mission_id": "foreign"}, {"path": "/etc/passwd"}])
def test_runtime_rejects_source_scope_or_budget_overrides(tmp_path, extra):
    reader = ContextSourceReader(principal={"actor": "operator"})
    reference = reader.register({"text": "original"}, kind="retrieved_memories")
    class Policy:
        calls = 0
        def decide(self, request):
            self.calls += 1
            if self.calls == 1:
                return MissionDeliberationDecision.read_source({"source_ref": reference, **extra})
            return MissionDeliberationDecision.answer("未越权读取。")
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="question", presence={})
    result = MissionDeliberationRuntime(registry=registry, policy=Policy()).deliberate(
        mission_id="question", command="read", state_snapshot=snapshot,
        planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), source_reader=reader),
    )
    assert result.status == "answered" and result.attempts[0].outcome == "rejected"
    assert not result.observations


def test_source_ref_survives_answered_question_without_polluting_task_catalog(tmp_path):
    agent, store, _ = host(tmp_path)
    history = ConversationHistory(tmp_path / "conversation.jsonl")
    history.append(operator_id=DEFAULT_LOCAL_OPERATOR.operator_id, conversation_id="conversation-a", role="user",
                   mission_id="previous-question", content={"text": "old question"})
    event = observe(store, mission="previous-question")
    def make(current):
        return agent.context_source_reader(current, DEFAULT_LOCAL_OPERATOR, conversation_id="conversation-a",
            allowed_missions=lambda: history.mission_ids(DEFAULT_LOCAL_OPERATOR.operator_id, "conversation-a", include_answered=True))
    previous = make("previous-question")
    reference = previous.register(event.to_mission_record().to_dict(), kind="retrieved_memories")
    history.append(operator_id=DEFAULT_LOCAL_OPERATOR.operator_id, conversation_id="conversation-a", role="assistant",
                   mission_id="previous-question", content={"status": "answered", "text": "answer"})
    assert history.mission_ids(DEFAULT_LOCAL_OPERATOR.operator_id, "conversation-a") == []
    assert make("next-question")(source_ref=reference, field="/content/non_projected/original_only")["text"] == "true"


@pytest.mark.parametrize("cancel", [False, True])
def test_mission_cancellation_or_deadline_prevents_another_original_source_read(tmp_path, cancel):
    clock, cancelled, calls = [0.0], [False], []
    class CountedReader(ContextSourceReader):
        def __call__(self, **arguments):
            calls.append(arguments)
            return super().__call__(**arguments)
    reader = CountedReader(principal={"actor": "operator"})
    reference = reader.register({"text": "raw " * 4000}, kind="retrieved_memories")
    class Policy:
        def decide(self, request):
            if request.observations:
                if cancel:
                    cancelled[0] = True
                else:
                    clock[0] = 2.0
                return MissionDeliberationDecision.read_source(request.observations[-1].data["next_read"])
            return MissionDeliberationDecision.read_source({"source_ref": reference, "field": "/text"})
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="question", presence={})
    result = MissionDeliberationRuntime(
        registry=registry, policy=Policy(), limits=MissionDeliberationLimits(timeout_seconds=1),
        monotonic=lambda: clock[0], cancellation_requested=lambda: cancelled[0],
    ).deliberate(mission_id="question", command="read", state_snapshot=snapshot,
                 planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), source_reader=reader))
    assert len(calls) == 1
    assert result.status == ("cancelled" if cancel else "answered")
    if not cancel:
        assert result.reason_code == "history_answer_incomplete"


def test_mission_source_ranges_and_progress_credits_survive_checkpoint_resume(tmp_path):
    path = tmp_path / "sources.sqlite3"
    first = ContextSourceReader(principal={"actor": "operator"}, path=path)
    reference = first.register({"text": "retained original " * 2000}, kind="retrieved_memories")
    checkpoints = JsonlAgentLoopCheckpointStore(tmp_path / "mission-checkpoints.jsonl")
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="question", presence={})

    class Crash(BaseException):
        pass

    class Interrupted:
        def decide(self, request):
            if request.observations:
                raise Crash()
            return MissionDeliberationDecision.read_source({"source_ref": reference, "field": "/text"})

    def run(policy, reader):
        return MissionDeliberationRuntime(registry=registry, policy=policy, checkpoint_store=checkpoints).deliberate(
            mission_id="question", command="read", state_snapshot=snapshot,
            planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), source_reader=reader))

    with pytest.raises(Crash):
        run(Interrupted(), first)

    class Resumed:
        def decide(self, request):
            assert request.history_queries_remaining == 8
            if len(request.observations) == 1:
                assert request.memory_continuations_remaining == 63
                return MissionDeliberationDecision.read_source(request.observations[-1].data["next_read"])
            assert request.memory_continuations_remaining == 62
            return MissionDeliberationDecision.answer("已从检查点续读。")

    result = run(Resumed(), ContextSourceReader(principal={"actor": "operator"}, path=path))
    assert result.status == "answered" and len(result.observations) == 2
    first_chunk, next_chunk = [item.data for item in result.observations]
    assert first_chunk["read_job_id"] == next_chunk["read_job_id"]
    assert next_chunk["field_coverage"]["delivered"] == len(first_chunk["text"]) + len(next_chunk["text"])
    assert next_chunk["field_coverage"]["newly_delivered"] == len(next_chunk["text"])
