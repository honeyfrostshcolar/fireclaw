from dataclasses import replace
import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest

from fireclaw_core.agent.loop_checkpoint import JsonlAgentLoopCheckpointStore
from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryEvent, EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.entity_tools import EntityMemoryTools
from fireclaw_core.memory.entity_memory import EntityMemoryService, ExtractedEntityMention
from fireclaw_core.memory.evidence_reads import canonical_json, json_pointer, pack_records, unpack_records
from fireclaw_core.memory.memory_lifecycle import MissionMemoryLifecycleStore
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    MissionMemoryTools, QUERY_WORLD_ENTITIES_TOOL, READ_WORLD_EVIDENCE_TOOL,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision as Decision, MissionDeliberationLimits,
    MissionDeliberationRuntime, MissionStateObservation,
)
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.planning_context import MissionPlanningContextAssembler, MissionPlanningContextBudget
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall


WORLD = WorldMemoryScope("world", "map", "v1", "map", "team")
TIME = "2026-10-20T10:00:00+00:00"


def stack(tmp_path, *, lifecycle=False):
    store = EmbodiedMemoryStore(tmp_path / "events.jsonl", world_scope=WORLD)
    service = EntityMemoryService(
        store=store, runtime_mode="simulation", resolver_producer=EmbodiedMemoryProducer(
            store, producer_type="entity_resolver", producer_id="resolver",
        ),
        operator_producer=EmbodiedMemoryProducer(store, producer_type="approval_runtime", producer_id="operator"),
    )
    retention = MissionMemoryLifecycleStore(store=store, lifecycle_path=tmp_path / "lifecycle.jsonl",
                                           knowledge_path=tmp_path / "knowledge.jsonl", runtime_mode="simulation",
                                           audit_dir=tmp_path / "audit") if lifecycle else None
    facade = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode="simulation", lifecycle=retention)
    return store, service, facade, retention


def access(**kwargs):
    return MemoryAccessContext(mission_id="new-question", runtime_mode="simulation",
                               requester_id=kwargs.pop("requester_id", "operator"),
                               scopes=kwargs.pop("scopes", frozenset({"state.read"})), **kwargs)


def observe(store, service, index=0, *, description="背面有红色标识", mission_id="previous-task",
            track=None, sensitivity="standard", kind="equipment"):
    event = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="camera").record_event(
        mission_id=mission_id, event_id=f"obs-{index}", event_type="observation", source_type="vision",
        runtime_mode="simulation", observed_at=TIME, robot_id="robot", sensitivity=sensitivity,
        sensor_id="rgb", evidence_kind="sensor_evidence", confidence=0.8,
        payload={"summary": description, "entities": [{"name": f"object-{index}", "description": description}]},
    )
    mention = ExtractedEntityMention(
        name=f"object-{index}", entity_kind=kind, observation_event_id=event.event_id, confidence=0.8,
        attributes={"description": description, "image_sha256": f"image-{index}"},
        source_track_namespace="camera" if track is not None else None, source_track_id=track,
    )
    result = service.record_mention(mission_id=mission_id, mention=mention, extractor_method_id="test", robot_id="robot")
    return event, result.entity.entity_id


def readers(facade):
    tools = MissionMemoryTools(facade)
    def query(*, max_chars=5500, **arguments):
        return tools.execute(QUERY_WORLD_ENTITIES_TOOL, arguments, access=access(), max_chars=max_chars)
    def read(*, max_chars=5500, **arguments):
        return tools.execute(READ_WORLD_EVIDENCE_TOOL, arguments, access=access(), max_chars=max_chars)
    return query, read


def run(policy, facade, *, limits=None, frozen_snapshot=None, **runtime_options):
    registry = RobotRegistry([])
    snapshot = frozen_snapshot or MissionStateSnapshotBuilder(registry=registry).build(mission_id="new-question", presence={}, captured_at=TIME)
    query, read = readers(facade)
    return MissionDeliberationRuntime(registry=registry, policy=policy,
                                     limits=limits or MissionDeliberationLimits(timeout_seconds=60),
                                     **runtime_options).deliberate(
        mission_id="new-question", command="读取原始描述和全部证据，不执行新动作", state_snapshot=snapshot,
        planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), world_memory_reader=query,
                                             world_evidence_reader=read),
    )


def test_exact_read_recovers_older_attributes_and_original_scene(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    first, entity_id = observe(store, service, 0, description="ONLY-IN-OLDER-ATTRIBUTE: 红色安全锁", track="same")
    observe(store, service, 1, description="latest description", track="same")
    before = store.evidence_store.path.read_bytes()
    page = facade.query_world_entities(access(), entity_id=entity_id)
    ref = page["entities"][0]["detail_ref"]
    result = facade.read_world_evidence(access(), **ref, field="/attributes")
    assert "ONLY-IN-OLDER-ATTRIBUTE" in result["text"]
    assert len(json.loads(result["text"])) == 2
    assert result["field_coverage"]["complete"] and not result["record_complete"]
    original = facade.read_world_evidence(access(), snapshot_id=page["snapshot_id"], event_id=first.event_id)
    assert json.loads(original["text"])["content"]["summary"] == "ONLY-IN-OLDER-ATTRIBUTE: 红色安全锁"
    assert original["record_complete"]
    assert store.evidence_store.path.read_bytes() == before


def test_large_unicode_field_roundtrips_across_many_exact_chunks(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    text = ('完整描述🔥"\\\n' * 2000) + "ONLY-AT-THE-END"
    _, entity_id = observe(store, service, description=text)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    assert not page["details_complete"]
    arguments = {**page["entities"][0]["detail_ref"], "field": "/attributes/0/description"}
    parts, digests = [], set()
    while True:
        result = facade.read_world_evidence(access(), max_chars=3000, **arguments)
        assert len(canonical_json(result)) <= 3000
        parts.append(result["text"])
        digests.add(result["source_sha256"])
        if result["next_offset"] is None:
            break
        assert result["next_offset"] > arguments.get("offset", 0)
        assert not result["field_coverage"]["complete"]
        arguments = result["next_read"]
    assert len(parts) > 8
    assert "".join(parts) == text and len(digests) == 1
    assert result["field_coverage"]["complete"] and not result["record_complete"]


def test_record_root_chunks_reassemble_to_exact_projection(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service, description="original " * 2000)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    args = page["entities"][0]["detail_ref"]
    parts = []
    while True:
        result = facade.read_world_evidence(access(), max_chars=4096, **args)
        parts.append(result["text"])
        if result["next_offset"] is None:
            break
        args = result["next_read"]
    value = json.loads("".join(parts))
    assert value["attributes"][0]["description"] == "original " * 2000
    assert hashlib.sha256(canonical_json(value).encode()).hexdigest() == result["source_sha256"]
    assert result["record_complete"] and value["last_observed_pose"] is None


def test_catalog_snapshot_survives_append_restart_and_has_exact_scan_counts(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    original_ids = {observe(store, service, index)[1] for index in range(12)}
    first = facade.query_world_entities(access(), limit=1, view="summary")
    assert first["structured_scan"] == {
        "complete": True, "checked_entity_records": 12, "with_historical_pose": 0,
        "without_historical_pose": 12, "physical_identity_verified": False,
        "scope": "authorized_snapshot_filtered_entities",
    }
    assert not first["catalog_coverage"]["complete"]
    observe(store, service, 99)
    restarted = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode="simulation")
    ids, page = {first["entities"][0]["entity_id"]}, first
    for _ in range(15):
        if page["next_offset"] is None:
            break
        page = restarted.query_world_entities(access(), **page["next_query"], limit=1, view="summary")
        ids.update(item["entity_id"] for item in page["entities"])
        assert page["total_entities"] == 12
    assert ids == original_ids and page["catalog_coverage"]["complete"]
    assert page["catalog_coverage"]["delivered"] == 12
    assert restarted.query_world_entities(access())["total_entities"] == 13


@pytest.mark.parametrize("change", ["requester", "permissions", "runtime", "world", "retention"])
def test_exact_reads_revalidate_every_scope_and_source_lifecycle(tmp_path, change):
    store, service, facade, retention = stack(tmp_path, lifecycle=True)
    _, entity_id = observe(store, service)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    caller, reader = access(), facade
    if change == "requester":
        caller = replace(caller, requester_id="another-operator")
    elif change == "permissions":
        caller = replace(caller, scopes=frozenset())
    elif change == "runtime":
        caller = replace(caller, runtime_mode="real")
    elif change == "world":
        other_store = EmbodiedMemoryStore(store.evidence_store.path, world_scope=replace(WORLD, map_revision="v2"))
        reader = MissionMemoryFacade(store=other_store, entity_memory=service, runtime_mode="simulation")
    else:
        retention.archive_mission("previous-task", actor_id="operator", reason="retention", mission_status="succeeded")
    with pytest.raises(ValueError):
        reader.read_world_evidence(caller, **page["entities"][0]["detail_ref"])


def test_raw_evidence_read_never_opens_task_logs_or_restricted_records(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service)
    hidden, _ = observe(store, service, 1, sensitivity="restricted", description="RESTRICTED")
    command = store.record_event(mission_id="previous-task", event_type="command", payload={"text": "PRIVATE TASK"},
                                 runtime_mode="simulation", source_type="operator")
    page = facade.query_world_entities(access(), entity_id=entity_id)
    for event_id in (hidden.event_id, command.event_id, "unknown"):
        with pytest.raises(ValueError, match="unavailable"):
            facade.read_world_evidence(access(), snapshot_id=page["snapshot_id"], event_id=event_id)
    with pytest.raises(ValueError, match="filters"):
        facade.query_world_entities(access(), snapshot_id=page["snapshot_id"], name="different")


def test_original_source_rewrite_invalidates_snapshot_instead_of_wrong_continuation(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service, description="ORIGINAL-MARKER")
    page = facade.query_world_entities(access(), entity_id=entity_id)
    path = store.evidence_store.path
    path.write_text(path.read_text().replace("ORIGINAL-MARKER", "MODIFIED-MARKER"))
    with pytest.raises(ValueError, match="source changed"):
        facade.read_world_evidence(access(), **page["entities"][0]["detail_ref"])


@pytest.mark.parametrize("arguments", [
    {"field": "../../private"}, {"field": "/missing"}, {"field": "/attributes/-1"},
    {"offset": -1}, {"offset": True}, {"offset": 999999}, {"max_chars": True}, {"max_chars": 1000},
])
def test_invalid_field_and_range_are_rejected(tmp_path, arguments):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    with pytest.raises(ValueError):
        facade.read_world_evidence(access(), **page["entities"][0]["detail_ref"], **arguments)


def test_structural_table_is_lossless_for_missing_null_and_distinct_scalar_types():
    records = [{"common": "repeated metadata " * 100, "value": None, "optional": 0},
               {"common": "repeated metadata " * 100, "value": False},
               {"common": "repeated metadata " * 100, "value": 0, "optional": ""}]
    encoded = pack_records(records)
    assert unpack_records(encoded) == records
    assert canonical_json(unpack_records(encoded)) == canonical_json(records)
    assert len(canonical_json(encoded)) < len(canonical_json(records)) / 2
    assert json_pointer({"a/b": {"~": ["exact"]}}, "/a~1b/~0/0") == "exact"


def test_progressive_catalog_can_read_more_than_eight_pages(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    for index in range(12):
        observe(store, service, index)
    class Policy:
        def decide(self, request):
            assert not request.answer_only
            pages = [item.data for item in request.observations if item.kind == "shared_world_entities"]
            if not pages:
                return Decision.query_world({"limit": 1, "view": "summary"})
            if pages[-1]["next_offset"] is not None:
                return Decision.query_world({**pages[-1]["next_query"], "limit": 1, "view": "summary"})
            assert pages[-1]["catalog_coverage"]["complete"]
            return Decision.answer("已核对全部12条实体记录，历史位置均未记录。")
    result = run(Policy(), facade, limits=MissionDeliberationLimits(max_history_queries=2, timeout_seconds=60))
    assert result.status == "answered" and len(result.observations) == 12
    assert sum(attempt.reason_code == "memory_read_progress" for attempt in result.attempts) == 11
    assert result.planning_result.plan is None


def test_latest_exact_page_wins_context_admission_and_source_index_survives(tmp_path):
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="new-question", presence={}, captured_at=TIME)
    observations = [MissionStateObservation(kind="world_memory_evidence", authoritative=False, iteration=index,
        data={"snapshot_id": "a" * 64, "record_id": "entity", "offset": index * 2000,
              "field": "/attributes", "text": f"page-{index}" + "x" * 2000}) for index in range(5)]
    assembler = MissionPlanningContextAssembler(MissionPlanningContextBudget(max_dynamic_chars=5500, max_item_chars=3500))
    result = assembler.assemble(mission_id="new-question", command="read details", state_snapshot=snapshot,
                                planner_context=MissionPlannerContext(), iteration=6, observations=observations)
    admitted = result.envelope.advisory["agent_tool_observations"]
    assert admitted[0]["data"]["text"].startswith("page-4")
    assert result.envelope.advisory["memory_read_index"][0]["snapshots"][0]["snapshot_id"] == "a" * 64
    assert result.envelope.manifest.omitted_count > 0


@pytest.mark.parametrize("context_window", [8192, 131072])
def test_llm_receives_original_hidden_detail_in_actual_model_payload(tmp_path, context_window):
    store, service, facade, _ = stack(tmp_path)
    description = "ONLY-IN-ORIGINAL-DETAIL: red safety lock " + "需完整回读的中文原始描述🔥" * 700
    _, entity_id = observe(store, service, description=description)
    provider = MagicMock()
    observed, chunks = [], []
    def completion(**kwargs):
        observed.append(kwargs)
        payload = json.loads(kwargs["messages"][-1]["content"])["planning_context"]
        pages = payload["advisory"]["agent_tool_observations"]
        if not pages:
            name, args = QUERY_WORLD_ENTITIES_TOOL, {"entity_id": entity_id, "view": "summary"}
        elif pages[0]["kind"] == "shared_world_entities":
            name, args = READ_WORLD_EVIDENCE_TOOL, {**pages[0]["data"]["entities"][0]["detail_ref"],
                                                  "field": "/attributes/0/description"}
        else:
            chunks.append(pages[0]["data"]["text"])
            if pages[0]["data"].get("next_read") is not None:
                name, args = READ_WORLD_EVIDENCE_TOOL, pages[0]["data"]["next_read"]
            else:
                assert "".join(chunks) == description
                name, args = "answer_operator", {"message": "原始描述记载 red safety lock；这是历史证据。"}
        return ChatCompletion(content=None, tool_calls=[ToolCall(id=str(len(observed)), name=name, arguments=args)],
                              usage=TokenUsage(10, 10, 20), model="offline", finish_reason="tool_calls")
    provider.chat_completion.side_effect = completion
    manager = ModelAwareContextManager(runtime=None, task="mission_planning",
        model_descriptor=ModelDescriptor(id="offline", name="offline", provider="test", context_window=context_window,
                                         max_tokens=4096, supports_tools=True),
        policy=ContextManagementPolicy(output_reserve_tokens=3072))
    planner = LLMMissionPlanner(provider=provider, model_id="offline", context_manager=manager)
    result = run(planner, facade)
    assert result.status == "answered", (result.reason_code, result.message)
    assert len(observed) >= 3 and "red safety lock" in result.message
    assert result.observations[-1].data["next_offset"] is None
    assert "".join(chunks) == description
    assert all(call["max_tokens"] == 3072 for call in observed)
    model_context = result.attempts[1].context_manifest["model_context"]
    assert model_context["used_input_tokens"] <= model_context["max_input_tokens"]


def test_lossless_table_is_used_for_real_entity_results(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    for index in range(5):
        observe(store, service, index)
    page = facade.query_world_entities(access(), limit=5, max_chars=64000)
    assert page["details_complete"] and page["entity_encoding"] == "table-v1"
    for record in unpack_records(page["entity_table"]):
        details = facade.read_world_evidence(access(), **record["detail_ref"], max_chars=64000)
        expected = {key: value for key, value in record.items() if key not in {"available_fields", "detail_ref"}}
        assert json.loads(details["text"]) == expected


def test_gapped_read_has_recovery_cursor_and_never_claims_record_complete(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service, description="x" * 100)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    result = facade.read_world_evidence(access(), **page["entities"][0]["detail_ref"],
                                         field="/attributes/0/description", offset=50)
    assert result["next_offset"] is None and result["resume_read"]["offset"] == 0
    assert not result["field_coverage"]["complete"] and not result["record_complete"]


def test_evicted_exact_evidence_can_be_rehydrated_without_resetting_budgets(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    ids = [observe(store, service, index)[1] for index in range(2)]
    class Policy:
        def decide(self, request):
            step = len(request.observations)
            if step == 0:
                return Decision.query_world({"view": "summary"})
            if step in {1, 2, 3}:
                snapshot_id = request.observations[0].data["snapshot_id"]
                return Decision.read_world({"snapshot_id": snapshot_id, "entity_id": ids[0 if step in {1, 3} else 1],
                                            "field": "/attributes/0/description"})
            assert request.history_queries_remaining == 6
            return Decision.answer("已重新加载先前移出上下文的原文。")
    assembler = MissionPlanningContextAssembler(MissionPlanningContextBudget(max_agent_tool_observations=1))
    result = run(Policy(), facade, context_assembler=assembler)
    assert result.status == "answered" and len(result.observations) == 4
    assert result.observations[1].data["text"] == result.observations[3].data["text"]
    assert all(attempt.outcome != "rejected" for attempt in result.attempts)


def test_read_continuation_budget_and_source_snapshot_survive_checkpoint(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service, description="old evidence " * 2000)
    checkpoints = JsonlAgentLoopCheckpointStore(tmp_path / "checkpoint.jsonl")
    class Crash(BaseException):
        pass
    class Interrupted:
        snapshot = None
        def decide(self, request):
            self.snapshot = request.state_snapshot
            if len(request.observations) == 0:
                return Decision.query_world({"entity_id": entity_id})
            if len(request.observations) == 1:
                return Decision.read_world({**request.observations[0].data["entities"][0]["detail_ref"],
                                            "field": "/attributes/0/description"})
            raise Crash()
    before = Interrupted()
    with pytest.raises(Crash):
        run(before, facade, checkpoint_store=checkpoints)
    class Resumed:
        def decide(self, request):
            assert request.history_queries_remaining == 7
            if len(request.observations) == 2:
                assert request.memory_continuations_remaining == 63
                return Decision.read_world(request.observations[-1].data["next_read"])
            assert request.memory_continuations_remaining == 62
            return Decision.answer("续读已恢复；剩余证据保留原始引用。")
    result = run(Resumed(), facade, checkpoint_store=checkpoints, frozen_snapshot=before.snapshot)
    assert result.status == "answered" and len(result.observations) == 3


def test_continuation_cap_returns_snapshot_recovery_without_unbounded_reads(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    for index in range(5):
        observe(store, service, index)
    class Policy:
        def decide(self, request):
            if request.answer_only:
                return Decision.query_world({})  # Host fallback must preserve the cursor.
            pages = [item.data for item in request.observations]
            return Decision.query_world({"limit": 1, "view": "summary", **(pages[-1]["next_query"] if pages else {})})
    result = run(Policy(), facade, limits=MissionDeliberationLimits(max_history_queries=2, max_memory_continuations=1,
                                                                  timeout_seconds=60))
    assert result.status == "answered" and len(result.observations) == 3
    assert "快照续读引用" in result.message and result.observations[-1].data["snapshot_id"] in result.message


@pytest.mark.parametrize("cancel", [True, False])
def test_cancellation_and_deadline_stop_exact_read_continuation(tmp_path, cancel):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service, description="long text " * 1000)
    clock, cancelled, calls = [0.0], [False], []
    query, read = readers(facade)
    def slow(**arguments):
        calls.append(arguments)
        result = read(**arguments)
        clock[0] = 2
        cancelled[0] = cancel
        return result
    class Policy:
        def decide(self, request):
            if not request.observations:
                return Decision.query_world({"entity_id": entity_id})
            assert len(request.observations) == 1
            return Decision.read_world(request.observations[0].data["entities"][0]["detail_ref"])
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="new-question", presence={}, captured_at=TIME)
    result = MissionDeliberationRuntime(registry=registry, policy=Policy(),
        limits=MissionDeliberationLimits(timeout_seconds=1), monotonic=lambda: clock[0],
        cancellation_requested=lambda: cancelled[0]).deliberate(
            mission_id="new-question", command="read", state_snapshot=snapshot,
            planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), world_memory_reader=query,
                                                 world_evidence_reader=slow),
        )
    assert len(calls) == 1, (result.reason_code, result.validation_errors, [(a.operation, a.reason_code) for a in result.attempts])
    assert result.status == ("cancelled" if cancel else "answered")
    if not cancel:
        assert "原文证据" in result.message


def test_resolution_original_is_reachable_from_full_entity_evidence(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service)
    resolution_id = service.apply_operator_resolution(mission_id="previous-task", action="confirm",
                                                      entity_ids=(entity_id,), operator_id="operator")
    page = facade.query_world_entities(access(), entity_id=entity_id)
    record = facade.read_world_evidence(access(), **page["entities"][0]["detail_ref"])
    assert resolution_id in json.loads(record["text"])["evidence_event_ids"]
    evidence = facade.read_world_evidence(access(), snapshot_id=page["snapshot_id"], event_id=resolution_id)
    assert json.loads(evidence["text"])["content"]["action"] == "confirm"


def test_unrelated_logs_are_filtered_before_event_hydration(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    event, entity_id = observe(store, service)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    store.record_event(mission_id="previous-task", event_type="plan", runtime_mode="simulation", source_type="planner",
                       payload={"large_unrelated_log": "x" * 100_000})
    original = EmbodiedMemoryEvent.from_mission_record
    with patch.object(EmbodiedMemoryEvent, "from_mission_record", wraps=original) as hydrate:
        result = facade.read_world_evidence(access(), snapshot_id=page["snapshot_id"], event_id=event.event_id)
        assert json.loads(result["text"])["record_type"] == "observation"
        assert all(call.args[0].record_type in {"observation", "entity_mention", "entity_resolution"}
                   for call in hydrate.call_args_list)


def test_robot_tool_binding_and_secret_redaction_remain_authoritative(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    description = 'original token="secret-fixture-value" and red safety lock'
    _, entity_id = observe(store, service, description=description)
    robot_tools = EntityMemoryTools(service, world_facade=facade)
    page = robot_tools.execute(QUERY_WORLD_ENTITIES_TOOL, {"entity_id": entity_id}, mission_id="new-question")
    args = {**page["entities"][0]["detail_ref"], "field": "/attributes/0/description"}
    result = robot_tools.execute(READ_WORLD_EVIDENCE_TOOL, args, mission_id="new-question")
    assert "secret-fixture-value" not in result["text"] and "red safety lock" in result["text"]
    assert description in store.list_events(event_type="observation")[0].payload["summary"]
    for override in ("mission_id", "runtime_mode", "world_scope", "scopes", "max_chars"):
        with pytest.raises(ValueError):
            robot_tools.execute(READ_WORLD_EVIDENCE_TOOL, {**args, override: "untrusted"}, mission_id="new-question")


def test_projection_policy_change_refuses_mixed_version_chunks(tmp_path):
    store, service, facade, _ = stack(tmp_path)
    _, entity_id = observe(store, service)
    page = facade.query_world_entities(access(), entity_id=entity_id)
    facade._freshness_config = replace(facade._freshness_config, observation_max_age_seconds=9999)
    with pytest.raises(ValueError, match="policy changed"):
        facade.read_world_evidence(access(), **page["entities"][0]["detail_ref"])
