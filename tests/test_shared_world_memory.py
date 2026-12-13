from __future__ import annotations

from dataclasses import replace
import json
import logging
from unittest.mock import MagicMock

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.config import load_config
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.gateway.control import OperatorContext
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryEvent, EmbodiedMemoryProducer, EmbodiedMemoryStore,
)
from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.entity_tools import EntityMemoryTools
from fireclaw_core.memory.memory_lifecycle import MissionMemoryLifecycleStore
from fireclaw_core.memory.memory_retrieval import MemoryRetriever
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    QUERY_WORLD_ENTITIES_TOOL, MissionMemoryTools, world_entity_tool_schema,
)
from fireclaw_core.memory.reconciliation import EmbodiedMemoryReconciler, EmbodiedMemoryReplicationExporter
from fireclaw_core.memory.planner_memory_context import (
    PlannerMemoryContextBuilder, PlannerMemoryContextRequest,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision, MissionDeliberationRuntime,
)
from fireclaw_core.mission.mission_planner import MissionPlan, MissionPlannerContext, MissionSubtask
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_runtime import MissionRuntimePaths, build_mission_agent_from_paths
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall


SCOPE = WorldMemoryScope("acceptance-world", "acceptance-map", "v1", "map", "demo-team")
T0 = "2026-10-20T02:00:00+00:00"
T1 = "2026-10-20T02:01:00+00:00"


def _stack(tmp_path, *, scope=SCOPE, runtime="simulation", lifecycle=None):
    store = EmbodiedMemoryStore(
        tmp_path / "evidence.jsonl", index_path=tmp_path / "index.sqlite",
        world_scope=scope,
    )
    service = EntityMemoryService(
        store=store, runtime_mode=runtime,
        resolver_producer=EmbodiedMemoryProducer(
            store, producer_type="entity_resolver", producer_id="test-resolver",
        ),
    )
    pipeline = EntityExtractionPipeline(store=store, entity_memory=service, runtime_mode=runtime)
    facade = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode=runtime, lifecycle=lifecycle)
    return store, service, pipeline, facade


def _observe(store, pipeline, *, mission_id="task-A", event_id="obs-A", name="检查点牌",
             runtime="simulation", frame="map", sensitivity="standard", observed_at=T0):
    event = EmbodiedMemoryProducer(
        store, producer_type="perception", producer_id="camera",
    ).record_event(
        mission_id=mission_id, event_id=event_id, event_type="observation",
        runtime_mode=runtime, source_type="vision", robot_id="robot-1",
        observed_at=observed_at, confidence=0.9, sensitivity=sensitivity,
        evidence_kind="sensor_evidence", sensor_id="camera",
        payload={"entities": [{
            "name": name, "entity_kind": "equipment", "confidence": 0.9,
            "source_track_namespace": "camera", "source_track_id": "7",
            "pose": {"frame_id": frame, "x": 1.4, "y": -1.6},
            "attributes": {"label": name},
        }]},
    )
    report = pipeline.process_observation(event)
    assert not report.issues
    assert len(report.entity_ids) == 1
    return event, report.entity_ids[0]


def _access(mission_id="task-B", *, runtime="simulation", restricted=False):
    scopes = {"state.read"}
    if restricted:
        scopes.add("memory.restricted.read")
    return MemoryAccessContext(mission_id=mission_id, runtime_mode=runtime,
                               requester_id="operator-B", scopes=frozenset(scopes))


def test_event_scope_roundtrip_producer_and_import_preserve_provenance(tmp_path):
    store, _, pipeline, _ = _stack(tmp_path)
    event, _ = _observe(store, pipeline)
    assert event.world_scope == SCOPE
    assert EmbodiedMemoryEvent.from_mission_record(event.to_mission_record()) == event
    producer = EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="test")
    produced = producer.record_event(
        mission_id="task-B", event_type="command", payload={"command": "查看检查点"},
        runtime_mode="simulation", source_type="operator", source_id="operator-B",
        evidence_kind="operator_assertion",
    )
    assert produced.world_scope == SCOPE
    assert produced.mission_id == "task-B"
    legacy = replace(event, event_id="legacy", world_scope=None)
    store.append_event(legacy)
    by_id = {item.event_id: item for item in store.list_events()}
    assert by_id["legacy"].world_scope is None
    assert by_id["obs-A"].mission_id == "task-A"


def test_task_b_reads_task_a_entity_without_opening_task_logs(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path)
    _, entity_id = _observe(store, pipeline)
    store.record_event(mission_id="task-A", event_type="command", payload={"private": "secret intent"},
                       runtime_mode="simulation", source_type="operator")
    assert not service.list_entities(mission_id="task-B")
    assert not facade.query_entities(_access())["entities"]
    result = facade.query_world_entities(_access(), name="检查点", reference_at=T1)
    entity = result["entities"][0]
    assert entity["entity_id"] == entity_id
    assert entity["source_mission_ids"] == ["task-A"]
    assert entity["mission_id"] == "task-A"
    assert result["world_scope"] == SCOPE.to_dict()
    assert entity["last_observed_pose"]["x"] == 1.4
    assert "current_pose" not in entity
    assert entity["requires_current_state_revalidation"]
    assert entity["can_authorize_action"] is False
    assert result["mission_id"] == "task-B"
    assert result["safety"]["can_authorize_action"] is False
    assert "secret intent" not in json.dumps(result, ensure_ascii=False)
    assert facade.query_world_entities(_access("new-conversation-task"))["count"] == 1


@pytest.mark.parametrize("field,value", [
    ("environment_id", "other-world"), ("map_id", "other-map"),
    ("map_revision", "v2"), ("frame_id", "other-frame"), ("access_group", "other-team"),
])
def test_world_scope_requires_all_identity_fields_to_match(tmp_path, field, value):
    store, _, pipeline, _ = _stack(tmp_path)
    _observe(store, pipeline)
    _, _, _, other = _stack(tmp_path, scope=replace(SCOPE, **{field: value}))
    assert other.query_world_entities(_access())["count"] == 0


def test_world_query_isolates_runtime_and_unscoped_legacy(tmp_path):
    store, _, pipeline, _ = _stack(tmp_path, scope=None)
    _observe(store, pipeline)
    _, _, _, scoped = _stack(tmp_path)
    assert scoped.query_world_entities(_access())["count"] == 0
    real_store, _, real_pipeline, _ = _stack(tmp_path, runtime="real")
    _observe(real_store, real_pipeline, event_id="real-obs", mission_id="real-A", runtime="real")
    assert scoped.query_world_entities(_access())["count"] == 0
    with pytest.raises(ValueError, match="runtime_mode"):
        scoped.query_world_entities(_access(runtime="real"))


def test_restricted_evidence_filtered_before_aliases_and_counts(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    _observe(store, pipeline, event_id="secret-obs", name="PRIVATE-PERSON", observed_at=T1,
             sensitivity="restricted")
    visible = facade.query_world_entities(_access())
    assert visible["count"] == visible["total_entities"] == 1
    assert "PRIVATE-PERSON" not in json.dumps(visible)
    restricted = facade.query_world_entities(_access(restricted=True))
    assert "PRIVATE-PERSON" in json.dumps(restricted)
    # Switching caller privileges must not reuse a more privileged cache.
    assert "PRIVATE-PERSON" not in json.dumps(facade.query_world_entities(_access()))


def test_missing_backing_observation_and_wrong_frame_not_shared(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline, frame="camera-frame")
    assert facade.query_world_entities(_access())["count"] == 0
    events = store.list_events()
    for event in events:
        if event.event_type == "entity_mention":
            store.append_event(replace(
                event, event_id="orphan-mention", pose=None,
                payload={**event.payload, "entity_id": "orphan",
                         "observation_event_id": "not-present"},
            ))
    assert facade.query_world_entities(_access())["count"] == 0


def test_same_name_or_reused_track_is_not_cross_task_identity(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _, entity_a = _observe(store, pipeline)
    _, entity_b = _observe(store, pipeline, mission_id="task-B", event_id="obs-B", observed_at=T1)
    assert entity_a != entity_b
    result = facade.query_world_entities(_access("task-C"))
    assert {item["entity_id"] for item in result["entities"]} == {entity_a, entity_b}
    assert facade.query_world_entities(_access(), entity_id=entity_a)["count"] == 1
    assert facade.query_world_entities(_access(), entity_kind="victim")["count"] == 0
    assert facade.query_world_entities(_access(), limit=1)["truncated"]


def test_world_pages_apply_filter_and_permissions_before_offset(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path)
    for index, name in enumerate(("marker-alpha", "other", "marker-beta", "PRIVATE-marker")):
        _observe(store, pipeline, mission_id=f"task-{index}", event_id=f"obs-{index}", name=name,
                 sensitivity="restricted" if index == 3 else "standard")
    first = facade.query_world_entities(_access(), name="marker", limit=1)
    second = facade.query_world_entities(_access(), name="marker", limit=1, offset=first["next_offset"])
    assert first["offset"] == 0 and first["total_entities"] == 2 and first["truncated"]
    assert second["offset"] == 1 and not second["truncated"] and second["next_offset"] is None
    assert first["entities"][0]["entity_id"] != second["entities"][0]["entity_id"]
    assert "PRIVATE" not in json.dumps([first, second])
    past = facade.query_world_entities(_access(), name="marker", offset=100)
    assert past["entities"] == [] and past["total_entities"] == 2 and past["next_offset"] is None
    tools = MissionMemoryTools(facade)
    assert tools.execute(QUERY_WORLD_ENTITIES_TOOL, {"name": "marker", "offset": 1}, access=_access())["count"] == 1
    robot_tools = EntityMemoryTools(service, world_facade=facade)
    assert robot_tools.execute(QUERY_WORLD_ENTITIES_TOOL, {"name": "marker", "offset": 1}, mission_id="task-B")["count"] == 1
    assert world_entity_tool_schema()["function"]["parameters"]["properties"]["offset"]["minimum"] == 0


@pytest.mark.parametrize("offset", [-1, True, 1.5, "1"])
def test_world_query_rejects_invalid_offset(tmp_path, offset):
    *_, facade = _stack(tmp_path)
    with pytest.raises(ValueError, match="offset"):
        facade.query_world_entities(_access(), offset=offset)


def test_remembered_position_cannot_authorize_new_navigation(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    entity = facade.query_world_entities(_access())["entities"][0]
    plan = MissionPlan(intent="navigation", command="去检查点", subtasks=[
        MissionSubtask(robot_id="robot-1", command="去检查点", floor=None, capability_required="navigation",
                       target={"frame_id": "map", "pose": {"x": 1.4, "y": -1.6}}),
    ])
    assert entity["last_observed_pose"]["x"] == 1.4
    assert any("not bound" in error for error in validate_plan_target_binding(plan))


def test_world_view_recovers_after_restart_and_cache_invalidates(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    assert facade.query_world_entities(_access())["count"] == 1
    _observe(store, pipeline, event_id="obs-B", mission_id="task-B")
    assert facade.query_world_entities(_access())["count"] == 2
    store.rebuild_index()
    _, _, _, restarted = _stack(tmp_path)
    assert restarted.query_world_entities(_access(), reference_at=T1)["entities"] == facade.query_world_entities(_access(), reference_at=T1)["entities"]


def test_source_mission_archive_removes_shared_entities(tmp_path):
    store, service, pipeline, _ = _stack(tmp_path)
    lifecycle = MissionMemoryLifecycleStore(
        store=store, lifecycle_path=tmp_path / "lifecycle.jsonl", audit_dir=tmp_path / "audit",
        knowledge_path=tmp_path / "knowledge.jsonl", runtime_mode="simulation",
    )
    facade = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode="simulation", lifecycle=lifecycle)
    _observe(store, pipeline)
    assert facade.query_world_entities(_access())["count"] == 1
    lifecycle.archive_mission("task-A", actor_id="test", reason="retention", mission_status="succeeded")
    assert facade.query_world_entities(_access())["count"] == 0


def test_builder_keeps_mission_logs_isolated_and_adds_world_advisory(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    builder = PlannerMemoryContextBuilder(
        memory_retriever=MemoryRetriever(store.index), mission_memory=store.evidence_store, facade=facade,
    )
    result = builder.build(PlannerMemoryContextRequest(
        command="检查点", mission_id="task-B", runtime_mode="simulation", requester_id="operator-B",
        scopes=frozenset({"state.read"}),
    ))
    assert result.shared_world_entities[0]["source_mission_ids"] == ["task-A"]
    assert all(item.get("mission_id") != "task-A" for item in result.memories)
    denied = builder.build(PlannerMemoryContextRequest(
        command="检查点", mission_id="task-B", runtime_mode="simulation", requester_id="denied",
    ))
    assert not denied.shared_world_entities
    assert any(warning.code == "shared_world_memory_unavailable" for warning in denied.warnings)


def test_world_tools_bind_host_scope_and_filter_query_parameters(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    tools = MissionMemoryTools(facade)
    assert tools.execute(QUERY_WORLD_ENTITIES_TOOL, {"name": "检查点"}, access=_access())["count"] == 1
    for override in ("mission_id", "world_scope", "environment_id", "runtime_mode", "scopes"):
        with pytest.raises(ValueError):
            tools.execute(QUERY_WORLD_ENTITIES_TOOL, {override: "other"}, access=_access())
    robot_tools = EntityMemoryTools(service, world_facade=facade)
    assert robot_tools.execute(QUERY_WORLD_ENTITIES_TOOL, {}, mission_id="task-B")["count"] == 1
    assert QUERY_WORLD_ENTITIES_TOOL in {tool["function"]["name"] for tool in robot_tools.tool_schemas()}
    assert "world_scope" not in world_entity_tool_schema()["function"]["parameters"]["properties"]


def _completion(name, arguments):
    return ChatCompletion(content=None, tool_calls=[ToolCall(id=name, name=name, arguments=arguments)],
                          usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
                          model="offline", finish_reason="tool_calls")


def test_llm_queries_shared_world_then_answers_without_action(tmp_path):
    store, _, pipeline, facade = _stack(tmp_path)
    _observe(store, pipeline)
    provider = MagicMock()
    provider.chat_completion.side_effect = [
        _completion(QUERY_WORLD_ENTITIES_TOOL, {"name": "检查点"}),
        _completion("answer_operator", {"message": "在 task-A 观察过检查点牌；这是历史位置，行动前需验证。"}),
    ]
    # This test checks evidence routing, not context compaction. Leave room for
    # the full query receipt in the fallback 8K model's input window; the reply
    # is one short answer_operator call.
    planner = LLMMissionPlanner(provider=provider, model_id="offline", max_output_tokens=1024)
    registry = RobotRegistry([RobotRegistryEntry(robot_id="offline-robot", base_url="http://unused.test")])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="task-B", presence={}, captured_at=T1,
    )
    tools = MissionMemoryTools(facade)
    result = MissionDeliberationRuntime(registry=registry, policy=planner).deliberate(
        mission_id="task-B", command="之前看到哪些物体？", state_snapshot=snapshot,
        planner_context=MissionPlannerContext(
            state_snapshot=snapshot.to_dict(),
            shared_world_entities=facade.query_world_entities(_access())["entities"],
            world_memory_reader=lambda **args: tools.execute(QUERY_WORLD_ENTITIES_TOOL, args, access=_access()),
        ),
    )
    assert result.status == "answered", (result.message, result.reason_code, result.validation_errors)
    assert result.observations[0].kind == "shared_world_entities"
    assert result.observations[0].authoritative is False
    assert result.planning_result.plan is None
    first = provider.chat_completion.call_args_list[0].kwargs
    assert QUERY_WORLD_ENTITIES_TOOL in {tool["function"]["name"] for tool in first["tools"]}
    messages = provider.chat_completion.call_args_list[1].kwargs["messages"]
    payload = json.loads(messages[-1]["content"])["planning_context"]
    query_results = payload["advisory"]["agent_tool_observations"]
    assert query_results and query_results[0]["data"]["entities"][0]["source_mission_ids"] == ["task-A"], payload["advisory"]
    assert not payload["authoritative"]["observations"]


def test_runtime_binds_world_to_producers_and_readers(tmp_path):
    registry = tmp_path / "robots.json"
    registry.write_text('{"robots": []}', encoding="utf-8")
    paths = MissionRuntimePaths(robot_registry=registry, mission_registry=tmp_path / "missions.jsonl",
                                mission_memory=tmp_path / "evidence.jsonl", embodied_runtime_mode="simulation",
                                world_scope=SCOPE)
    agent = build_mission_agent_from_paths(paths, operator_id="op", role="operator", resume_dispatches=False)
    assert agent.embodied_memory_store.world_scope == SCOPE
    assert agent._world_memory_reader("new-task")()["world_scope"] == SCOPE.to_dict()
    denied = OperatorContext(operator_id="denied", role="viewer", control_scopes=set(), source="test")
    with pytest.raises(ValueError, match="requires state.read"):
        agent._world_memory_reader("new-task", denied)()
    with pytest.raises(ValueError, match="requires embodied_runtime_mode"):
        build_mission_agent_from_paths(replace(paths, embodied_runtime_mode=None), operator_id="op", role="operator")


def test_preview_builds_shared_context_from_another_task_without_injected_history(tmp_path):
    store, _, pipeline, _ = _stack(tmp_path)
    _observe(store, pipeline)
    registry = tmp_path / "robots.json"
    registry.write_text('{"robots": [{"robot_id": "robot-1", "base_url": "http://unused.test"}]}', encoding="utf-8")

    class Policy:
        supports_mission_deliberation = True

        def decide(self, request):
            entities = request.planner_context.shared_world_entities
            assert entities[0]["source_mission_ids"] == ["task-A"]
            assert request.planner_context.world_memory_reader(name="检查点")["count"] == 1
            assert not request.planner_context.conversation_history
            return MissionDeliberationDecision.answer("任务 A 观察过检查点牌。")

    agent = build_mission_agent_from_paths(
        MissionRuntimePaths(robot_registry=registry, mission_registry=tmp_path / "missions.jsonl",
                            mission_memory=tmp_path / "evidence.jsonl", embodied_runtime_mode="simulation",
                            world_scope=SCOPE),
        operator_id="op", role="operator", planner=Policy(), resume_dispatches=False,
    )
    result = agent.deliberate_preview(
        "之前看见什么物体？", mission_id="task-B", presence={}, available_robot_ids=set(), operator_id="op",
    )
    assert result.status == "answered"
    assert result.planning_result.plan is None


def test_generic_world_sources_use_world_permissions_and_revalidate_nested_snapshots(tmp_path):
    store, service, pipeline, _ = _stack(tmp_path)
    event, _ = _observe(store, pipeline)
    lifecycle = MissionMemoryLifecycleStore(
        store=store, lifecycle_path=tmp_path / "lifecycle.jsonl", knowledge_path=tmp_path / "knowledge.jsonl",
        runtime_mode="simulation", audit_dir=tmp_path / "audit",
    )
    facade = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode="simulation", lifecycle=lifecycle)
    operator = OperatorContext(operator_id="op", control_scopes={"state.read"})
    agent = MissionAgent(registry=RobotRegistry([]), operator=operator, mission_memory=store.evidence_store,
                         mission_memory_tools=MissionMemoryTools(facade), memory_lifecycle=lifecycle,
                         embodied_runtime_mode="simulation")
    access = MemoryAccessContext(mission_id="task-B", runtime_mode="simulation", requester_id="op",
                                 scopes=frozenset({"state.read"}))
    item = facade.query_world_entities(access)["entities"][0]
    reader = agent.context_source_reader("task-B")
    reference = reader.register(item, kind="shared_world_entities")
    assert json.loads(reader(source_ref=reference, field="/source_mission_ids")["text"]) == ["task-A"]
    # A world read grant must not make the source task's private log readable.
    with pytest.raises(ValueError, match="scope"):
        reader.register(event.to_mission_record().to_dict(), kind="historical_execution")
    exact = facade.read_world_evidence(access, snapshot_id=item["detail_ref"]["snapshot_id"], event_id=event.event_id)
    wrapper = reader.register({"mission_id": "task-B", "data": exact}, kind="agent_tool_observations")
    assert reader(source_ref=wrapper, field="/data/record_id")["text"] == event.event_id
    lifecycle.archive_mission("task-A", actor_id="op", reason="audit", mission_status="succeeded")
    for retained in (reference, wrapper):
        with pytest.raises(ValueError, match="snapshot (source|visibility) changed"):
            reader(source_ref=retained)


def test_replication_preserves_scope_without_relabeling_or_task_loss(tmp_path):
    source, _, pipeline, _ = _stack(tmp_path / "robot")
    _, entity_id = _observe(source, pipeline)
    destination, _, _, facade = _stack(tmp_path / "mission")
    exporter = EmbodiedMemoryReplicationExporter(
        store=source, source_store_id="robot-store", source_robot_id="robot-1",
    )
    reconciler = EmbodiedMemoryReconciler(
        destination=destination, state_path=tmp_path / "reconciliation.jsonl",
        runtime_mode="simulation", allow_legacy_unsigned=True,
    )
    batch = exporter.export_batch(mission_id="task-A", runtime_mode="simulation")
    report = reconciler.ingest_batch(batch, expected_robot_id="robot-1", expected_mission_id="task-A")
    assert not report.rejected
    assert facade.query_world_entities(_access(), entity_id=entity_id)["count"] == 1
    assert all(event.world_scope == SCOPE and event.mission_id == "task-A" for event in destination.list_events())


def test_robot_host_uses_same_world_without_starting_any_service(tmp_path):
    gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run", extension_paths=(), robot_id="robot-1",
        memory_path=str(tmp_path / "robot.jsonl"), event_path=str(tmp_path / "events.jsonl"),
        task_queue_path=str(tmp_path / "queue.jsonl"), runtime_state_path=str(tmp_path / "runtime.sqlite"),
        embodied_memory_path=str(tmp_path / "evidence.jsonl"), embodied_runtime_mode="simulation",
        world_scope=SCOPE,
    ))
    assert gateway.embodied_memory.world_scope == SCOPE
    assert gateway._server is None and gateway._thread is None
    _observe(gateway.embodied_memory, gateway.entity_extraction_pipeline)
    result = gateway.entity_memory_tools.execute(QUERY_WORLD_ENTITIES_TOOL, {}, mission_id="task-B")
    assert result["world_scope"] == SCOPE.to_dict()
    assert result["count"] == 1


@pytest.mark.parametrize("config", [
    {"enabled": True}, {"enabled": "true"}, {"enabled": True, **SCOPE.to_dict(), "map_revision": ""},
    {"enabled": True, **SCOPE.to_dict(), "unknown": "x"}, "not-a-table",
    {"environment_id": "only-one-field"}, {**SCOPE.to_dict(), "map_revision": ""},
    {**SCOPE.to_dict(), "unknown": "x"},
])
def test_invalid_world_config_fails_closed(config):
    with pytest.raises(ValueError):
        WorldMemoryScope.from_config(config)


@pytest.mark.parametrize("enabled", [None, True])
def test_config_enables_complete_world_identity_by_default(tmp_path, enabled):
    path = tmp_path / "config.toml"
    switch = "enabled = true\n" if enabled is True else ""
    path.write_text("[world_memory]\n" + switch + "\n".join(
        f'{key} = "{value}"' for key, value in SCOPE.to_dict().items()
    ), encoding="utf-8")
    assert WorldMemoryScope.from_config(load_config(path)["world_memory"]) == SCOPE
    assert WorldMemoryScope.from_config(None) is None
    assert WorldMemoryScope.from_config({"enabled": False}) is None


def test_explicit_diagnostic_disable_still_overrides_complete_identity(tmp_path):
    disabled = WorldMemoryScope.from_config({**SCOPE.to_dict(), "enabled": False})
    assert disabled is None
    store, _, pipeline, facade = _stack(tmp_path, scope=disabled)
    event, _ = _observe(store, pipeline)
    assert event.world_scope is None
    assert QUERY_WORLD_ENTITIES_TOOL not in {
        tool["function"]["name"] for tool in MissionMemoryTools(facade).tool_schemas()
    }
    with pytest.raises(ValueError, match="not configured"):
        facade.query_world_entities(_access())


def test_mission_startup_warns_when_environment_identity_is_missing(tmp_path, caplog):
    registry = tmp_path / "robots.json"
    registry.write_text('{"robots": []}', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        agent = build_mission_agent_from_paths(
            MissionRuntimePaths(
                robot_registry=registry, mission_registry=tmp_path / "missions.jsonl",
                mission_memory=tmp_path / "evidence.jsonl", embodied_runtime_mode="simulation",
            ), operator_id="op", role="operator", resume_dispatches=False,
        )
    assert agent.embodied_memory_store.world_scope is None
    assert "Mission Agent: shared-world memory is unavailable" in caplog.text
    assert "Memory remains task-local" in caplog.text
    assert "new events will not have a world scope" in caplog.text


def test_robot_startup_warns_without_scope_but_scoped_startup_does_not(tmp_path, caplog):
    config = GatewayConfig(
        adapter="dry-run", extension_paths=(),
        memory_path=str(tmp_path / "robot.jsonl"), event_path=str(tmp_path / "events.jsonl"),
        task_queue_path=str(tmp_path / "queue.jsonl"), runtime_state_path=str(tmp_path / "runtime.sqlite"),
        embodied_memory_path=str(tmp_path / "evidence.jsonl"), embodied_runtime_mode="simulation",
    )
    with caplog.at_level(logging.WARNING):
        gateway = FireClawGateway(config)
    assert gateway._server is None and gateway._thread is None
    assert "Robot Gateway: shared-world memory is unavailable" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        scoped = FireClawGateway(replace(config, world_scope=SCOPE))
    assert scoped.embodied_memory.world_scope == SCOPE
    assert "shared-world memory is unavailable" not in caplog.text


def test_locate_and_standoff_match_bilingual_attribute_descriptions_and_abstain_when_stale(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path, scope=SCOPE)
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="camera")
    img_ev = producer.record_event(
        mission_id="task-A",
        event_id="img-rgb-1",
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        confidence=1.0,
        runtime_mode="simulation",
        source_type="rgb_image",
        robot_id="gazebo_turtlebot3",
        observed_at=T0,
        payload={"sha256": "abc123"},
    )
    ev1 = producer.record_event(
        mission_id="task-A",
        event_id="obs-rgb-1",
        event_type="observation",
        evidence_kind="cognitive_artifact",
        method_id="fireclaw.rgb-vlm:v1",
        derived_from=(img_ev.event_id,),
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=T0,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "camera_pose": {"frame_id": "map", "x": -1.65, "y": -0.72, "z": 0.14},
            "entities": [
                {
                    "name": "fire_extinguisher_red",
                    "entity_kind": "equipment",
                    "confidence": 0.72,
                    "pose": {"frame_id": "map", "x": -0.75, "y": -0.72, "z": 0.22, "uncertainty_radius_m": 0.15},
                    "attributes": {
                        "description": "红色灭火器 / red fire extinguisher cylinder",
                        "position_status": "grounded",
                    },
                }
            ],
        },
    )
    pipeline.process_observation(ev1)
    ents = service.list_entities(mission_id="task-A")
    assert len(ents) == 1
    assert ents[0].properties == {}

    new_ctx = MemoryAccessContext(
        mission_id="task-B",
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=frozenset({"state.read"}),
    )
    located = facade.locate_entity(new_ctx, name="红色灭火器")
    assert located["count"] == 1
    assert located["abstained"] is False
    assert isinstance(located["locations"][0].get("standoff_pose"), dict)

    targets = facade.list_grounded_standoff_targets(new_ctx)
    assert len(targets) == 1
    assert "红色灭火器" in targets[0]["aliases"]

    service.mark_entity_stale(
        mission_id="task-A",
        entity_id=ents[0].entity_id,
        reason="clear_view_revisit_miss_x2",
        observed_at=T1,
    )
    stale_located = facade.locate_entity(new_ctx, name="红色灭火器")
    assert stale_located["count"] == 0
    assert stale_located["abstained"] is True
    assert facade.list_grounded_standoff_targets(new_ctx) == []


def test_locate_and_standoff_prefer_crisp_observation_over_newer_coarse_smear(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path, scope=SCOPE)
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="camera")
    img_ev = producer.record_event(
        mission_id="task-A",
        event_id="img-rgb-sort",
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        confidence=1.0,
        runtime_mode="simulation",
        source_type="rgb_image",
        robot_id="gazebo_turtlebot3",
        observed_at=T0,
        payload={"sha256": "abc123"},
    )

    # 1) Earlier crisp detection (uncertainty_radius_m=0.15)
    ev_crisp = producer.record_event(
        mission_id="task-A",
        event_id="obs-crisp-1",
        event_type="observation",
        evidence_kind="cognitive_artifact",
        method_id="fireclaw.rgb-vlm:v1",
        derived_from=(img_ev.event_id,),
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=T0,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "camera_pose": {"frame_id": "map", "x": -1.65, "y": -0.72, "z": 0.14},
            "entities": [
                {
                    "name": "fire_extinguisher_red_crisp",
                    "entity_kind": "equipment",
                    "confidence": 0.85,
                    "pose": {"frame_id": "map", "x": -0.75, "y": -0.72, "z": 0.22, "uncertainty_radius_m": 0.15},
                    "attributes": {
                        "description": "红色灭火器 / crisp",
                        "position_status": "grounded",
                    },
                }
            ],
        },
    )
    pipeline.process_observation(ev_crisp)

    # 2) Later coarse motion-smear detection (uncertainty_radius_m=0.35 > 0.25)
    ev_coarse = producer.record_event(
        mission_id="task-A",
        event_id="obs-coarse-2",
        event_type="observation",
        evidence_kind="cognitive_artifact",
        method_id="fireclaw.rgb-vlm:v1",
        derived_from=(img_ev.event_id,),
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=T1,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "camera_pose": {"frame_id": "map", "x": -1.20, "y": -0.72, "z": 0.14},
            "entities": [
                {
                    "name": "fire_extinguisher_red_ghost",
                    "entity_kind": "equipment",
                    "confidence": 0.72,
                    "pose": {"frame_id": "map", "x": -0.09, "y": -0.58, "z": 0.22, "uncertainty_radius_m": 0.35},
                    "attributes": {
                        "description": "红色灭火器 / ghost smear",
                        "position_status": "grounded",
                    },
                }
            ],
        },
    )
    pipeline.process_observation(ev_coarse)

    ctx_b = MemoryAccessContext(
        mission_id="task-B",
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=frozenset({"state.read"}),
    )
    located = facade.locate_entity(ctx_b, name="红色灭火器")
    assert located["count"] == 2
    assert located["locations"][0]["canonical_name"] == "fire_extinguisher_red_crisp"
    targets = facade.list_grounded_standoff_targets(ctx_b)
    assert [item["canonical_name"] for item in targets] == [
        "fire_extinguisher_red_crisp",
        "fire_extinguisher_red_ghost",
    ]

    # 3) A still-newer crisp detection beats the earlier crisp one.
    t2 = "2026-12-09T02:00:00+00:00"
    ev_crisp_new = producer.record_event(
        mission_id="task-A",
        event_id="obs-crisp-3",
        event_type="observation",
        evidence_kind="cognitive_artifact",
        method_id="fireclaw.rgb-vlm:v1",
        derived_from=(img_ev.event_id,),
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=t2,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "camera_pose": {"frame_id": "map", "x": -1.55, "y": -0.72, "z": 0.14},
            "entities": [
                {
                    "name": "fire_extinguisher_red_relocated",
                    "entity_kind": "equipment",
                    "confidence": 0.88,
                    "pose": {"frame_id": "map", "x": -0.80, "y": -0.60, "z": 0.22, "uncertainty_radius_m": 0.18},
                    "attributes": {
                        "description": "红色灭火器 / relocated crisp",
                        "position_status": "grounded",
                    },
                }
            ],
        },
    )
    pipeline.process_observation(ev_crisp_new)

    located_after = facade.locate_entity(ctx_b, name="红色灭火器")
    assert located_after["locations"][0]["canonical_name"] == "fire_extinguisher_red_relocated"
    targets_after = facade.list_grounded_standoff_targets(ctx_b)
    assert targets_after[0]["canonical_name"] == "fire_extinguisher_red_relocated"
    assert targets_after[-1]["canonical_name"] == "fire_extinguisher_red_ghost"


def test_locate_entity_caps_default_limit_and_expands_explicit_limit(tmp_path):
    store, service, pipeline, facade = _stack(tmp_path, scope=SCOPE)
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="camera")
    img_ev = producer.record_event(
        mission_id="task-A",
        event_id="img-rgb-limit",
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        confidence=1.0,
        runtime_mode="simulation",
        source_type="rgb_image",
        robot_id="gazebo_turtlebot3",
        observed_at=T0,
        payload={"sha256": "abc123"},
    )
    for idx in range(6):
        ev = producer.record_event(
            mission_id="task-A",
            event_id=f"obs-limit-{idx}",
            event_type="observation",
            evidence_kind="cognitive_artifact",
            method_id="fireclaw.rgb-vlm:v1",
            derived_from=(img_ev.event_id,),
            runtime_mode="simulation",
            source_type="rgb_vlm_scene",
            robot_id="gazebo_turtlebot3",
            observed_at=f"2026-12-09T01:00:0{idx}+00:00",
            payload={
                "observation_kind": "rgb_vlm_scene",
                "authority": "advisory",
                "position_status": "grounded",
                "camera_pose": {"frame_id": "map", "x": -1.65, "y": -0.72, "z": 0.14},
                "entities": [
                    {
                        "name": f"fire_extinguisher_red_{idx}",
                        "entity_kind": "equipment",
                        "confidence": 0.85,
                        "pose": {
                            "frame_id": "map",
                            "x": -0.75,
                            "y": -0.72 + idx * 0.5,
                            "z": 0.22,
                            "uncertainty_radius_m": 0.15,
                        },
                        "attributes": {
                            "description": f"红色灭火器 / instance {idx}",
                            "position_status": "grounded",
                        },
                    }
                ],
            },
        )
        pipeline.process_observation(ev)

    ctx_b = MemoryAccessContext(
        mission_id="task-B",
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=frozenset({"state.read"}),
    )
    default_res = facade.locate_entity(ctx_b, name="红色灭火器")
    assert default_res["count"] == 4
    expanded_res = facade.locate_entity(ctx_b, name="红色灭火器", limit=10)
    assert expanded_res["count"] == 6

