"""Recoverability, access isolation and actual prompt admission, without I/O to robots/providers."""
from dataclasses import replace
import json

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.context.manager import ContextBudgetExceeded, ContextManagementPolicy, ModelAwareContextManager
from fireclaw_core.memory.context_sources import (
    ContextSourceReader, READ_CONTEXT_SOURCE_TOOL, SOURCE_INDEX_SECTION, context_source_tool_schema,
)
from fireclaw_core.memory.evidence_reads import canonical_json, content_hash
from fireclaw_core.mission.conversation import ConversationHistory
from fireclaw_core.mission.mission_deliberation import MissionDeliberationRuntime
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.planning_context import MissionPlanningContextAssembler, MissionPlanningContextBudget
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_core.rag.knowledge_grounding import ExternalKnowledgeRagAdapter


def reader(tmp_path, *, actor="operator", scope="conversation-a", authorize=None):
    return ContextSourceReader(principal={"actor": actor, "scope": scope},
                               path=tmp_path / "sources.sqlite3", authorize=authorize, read_job_id="test-job")


def read_all(source_reader, reference, *, field="", max_chars=2800):
    arguments = {"source_ref": reference, "field": field}
    parts, hashes = [], set()
    for _ in range(300):
        result = source_reader(**arguments, max_chars=max_chars)
        assert len(canonical_json(result)) <= max_chars
        parts.append(result["text"])
        hashes.add(result["source_sha256"])
        if result["next_offset"] is None:
            assert result["field_coverage"]["complete"]
            return "".join(parts), hashes, result
        arguments = result["next_read"]
    pytest.fail("Unbounded original-source continuation")


@pytest.mark.parametrize("kind", ["conversation_history", "historical_execution", "retrieved_memories",
                                  "operator_corrections", "external_knowledge", "session_history",
                                  "context_query_results", "entity_memory_results", "shared_world_entities"])
def test_all_advisory_kinds_have_the_same_exact_read_contract(tmp_path, kind):
    sources = reader(tmp_path)
    text = ('原文🔥"\\\n' * 1400) + "ONLY-AT-THE-END"
    value = {"record_id": "source-one", "content": {"long": text}, "zero": 0, "empty": "", "false": False}
    before = canonical_json(value)
    overview = sources.project(value, kind=kind, max_chars=1200)
    assert not overview["details_complete"]
    assert "source_ref" in overview
    restored, hashes, receipt = read_all(sources, overview["source_ref"], field="/content/long")
    assert restored == text and len(hashes) == 1
    assert not receipt["record_complete"]  # A complete field is not the whole record.
    restored, _, receipt = read_all(sources, overview["source_ref"])
    assert restored == canonical_json(value) and receipt["record_complete"]
    assert canonical_json(value) == before


def test_source_read_is_durable_gap_aware_and_principal_bound(tmp_path):
    first = reader(tmp_path)
    reference = first.register({"body": "a" * 12000}, kind="historical_execution")
    tail = first(source_ref=reference, field="/body", offset=11000, max_chars=2800)
    assert tail["next_offset"] is None and not tail["field_coverage"]["complete"]
    assert tail["resume_read"]["offset"] == 0
    restarted = reader(tmp_path)
    restored, _, receipt = read_all(restarted, reference, field="/body")
    assert restored == "a" * 12000 and receipt["field_coverage"]["complete"]
    for other in (reader(tmp_path, actor="other"), reader(tmp_path, scope="other")):
        with pytest.raises(ValueError, match="unavailable|unauthorized"):
            other(source_ref=reference)


def test_revocation_blocks_original_catalog_and_derived_excerpt(tmp_path):
    allowed = {"source": True}
    def authorize(descriptor):
        if descriptor["source_kind"] == "historical_execution" and not allowed["source"]:
            raise ValueError("Historical source revoked")
    sources = reader(tmp_path, authorize=authorize)
    prepared = sources.prepare({"historical_execution": [{"record_id": "original", "payload": "secret detail"}]})
    original = prepared["historical_execution"][0]["source_ref"]
    catalog = prepared[SOURCE_INDEX_SECTION][0]["source_ref"]
    excerpt = sources(source_ref=original)
    derived = sources.register({"result": excerpt}, kind="context_query_results")
    allowed["source"] = False
    for reference in (original, catalog, derived):
        with pytest.raises(ValueError, match="revoked"):
            sources(source_ref=reference)


def test_sources_are_redacted_before_caching_and_do_not_merge_physical_identity(tmp_path):
    sources = reader(tmp_path)
    value = {"api_key": "private-key", "nested": {"approval_token": "action-grant"},
             "raw_model_reasoning": "not public evidence", "reason": "door blocked",
             "entities": [{"name": "same"}, {"name": "same"}]}
    reference = sources.register(value, kind="historical_execution")
    restored, _, _ = read_all(sources, reference)
    assert "private-key" not in restored and "action-grant" not in restored
    parsed = json.loads(restored)
    assert parsed["reason"] == "door blocked" and len(parsed["entities"]) == 2
    assert parsed["raw_model_reasoning"] == "***"
    stored = sources.snapshots.load(reference, sources.principal)
    assert "private-key" not in canonical_json(stored)


@pytest.mark.parametrize("arguments", [
    {"field": "not-a-pointer"}, {"field": "/missing"}, {"field": "/bad~2escape"},
    {"offset": -1}, {"offset": True}, {"offset": 999999}, {"max_chars": 100},
])
def test_exact_source_read_rejects_invalid_ranges_and_fields(tmp_path, arguments):
    sources = reader(tmp_path)
    reference = sources.register({"text": "retained"}, kind="conversation_history")
    with pytest.raises(ValueError):
        sources(source_ref=reference, **arguments)


def test_path_strings_are_not_filesystem_read_capabilities(tmp_path):
    sources = reader(tmp_path)
    for reference in ("/etc/passwd", "../conversation.jsonl", "f" * 64):
        with pytest.raises(ValueError):
            sources(source_ref=reference)
    properties = context_source_tool_schema()["function"]["parameters"]["properties"]
    assert set(properties) == {"source_ref", "field", "offset"}
    assert not {"actor", "scope", "mission_id", "max_chars", "path"} & properties.keys()


def test_source_cache_detects_payload_corruption_and_has_private_file_mode(tmp_path):
    sources = reader(tmp_path)
    reference = sources.register({"record_id": "source", "text": "original"}, kind="conversation_history")
    assert sources.snapshots.path.stat().st_mode & 0o777 == 0o600
    descriptor = sources.snapshots.load(reference, sources.principal)
    descriptor["value"]["text"] = "corrupted"
    with sources.snapshots._connect() as connection:
        connection.execute("UPDATE snapshots SET descriptor=? WHERE id=?", (canonical_json(descriptor), reference))
    with pytest.raises(ValueError, match="integrity"):
        sources(source_ref=reference)


def test_source_cache_refuses_symlink_targets(tmp_path):
    target = tmp_path / "user-file"
    target.write_text("unchanged", encoding="utf-8")
    path = tmp_path / "sources.sqlite3"
    path.symlink_to(target)
    sources = ContextSourceReader(principal={"actor": "operator"}, path=path)
    with pytest.raises(OSError):
        sources.register({"text": "source"}, kind="conversation_history")
    assert target.read_text(encoding="utf-8") == "unchanged"


def test_catalog_dependencies_are_checked_once_per_read_not_exponentially(tmp_path):
    visits = []
    sources = reader(tmp_path, authorize=lambda value: visits.append(value["value"].get("record_id")))
    root = sources.register({"record_id": "original"}, kind="historical_execution")
    previous = root
    for index in range(8):
        derived = sources.register({"record_id": f"derived-{index}", "source_ref": previous}, kind="context_query_results")
        previous = sources.register({"sources": [{"source_ref": root}, {"source_ref": previous}, {"source_ref": derived}]},
                                    kind="source_catalog")
    visits.clear()
    sources(source_ref=previous)
    assert len(visits) == 9  # One original plus eight derived documents.


def test_expired_source_and_source_size_budget_are_explicit_not_false_absence(tmp_path):
    from fireclaw_core.memory.evidence_reads import EvidenceReadSnapshots
    sources = ContextSourceReader(principal={"actor": "operator"},
                                  snapshots=EvidenceReadSnapshots(None, max_snapshots=1))
    first = sources.register({"text": "first"}, kind="historical_execution")
    sources.register({"text": "second"}, kind="historical_execution")
    with pytest.raises(ValueError, match="unavailable|query"):
        sources(source_ref=first)
    with pytest.raises(ValueError, match="16 MiB"):
        sources.register({"text": "x" * (16 * 1024 * 1024)}, kind="historical_execution")


def test_a_new_read_job_does_not_inherit_another_questions_complete_coverage(tmp_path):
    sources = reader(tmp_path)
    reference = sources.register({"body": "原始材料" * 4000}, kind="retrieved_memories")
    _, _, first_receipt = read_all(sources, reference, field="/body")
    assert first_receipt["field_coverage"]["complete"]
    next_question = sources.for_job("next-question")
    first_chunk = next_question(source_ref=reference, field="/body", max_chars=2800)
    assert first_chunk["field_coverage"]["newly_delivered"] > 0
    assert not first_chunk["field_coverage"]["complete"]
    assert first_chunk["read_job_id"] == "next-question"
    restored, _, receipt = read_all(next_question, reference, field="/body")
    assert restored == "原始材料" * 4000 and receipt["field_coverage"]["complete"]


def test_huge_field_names_do_not_make_original_unreadable(tmp_path):
    sources = reader(tmp_path)
    value = {f"{'long-field' * 100}-{i}": {"value": i} for i in range(40)}
    overview = sources.project(value, kind="historical_execution", max_chars=1800)
    assert len(canonical_json(overview)) <= 1800
    restored, _, _ = read_all(sources, overview["source_ref"])
    assert json.loads(restored) == value


def builder(authoritative, continuity, advisory, policy):
    return [{"role": "system", "content": "test"},
            {"role": "user", "content": json.dumps({"authoritative": authoritative, "continuity": continuity,
                                                   "advisory": advisory, "policy": policy}, ensure_ascii=False)}], []


def manager(window=8192):
    return ModelAwareContextManager(
        runtime=None, task="offline_test", policy=ContextManagementPolicy(output_reserve_tokens=1024),
        model_descriptor=ModelDescriptor(id="test", name="test", provider="local", context_window=window,
                                         max_tokens=4096, supports_tools=True),
    )


def test_short_records_are_not_summarized_just_because_there_are_more_than_four(tmp_path):
    sources = reader(tmp_path)
    values = [{"record_id": f"record-{i}", "non_whitelist_fact": f"hidden-{i}"} for i in range(7)]
    managed = manager(32768).fit(scope="test", context_id="test", authoritative={"command": "hold"},
                                continuity={"step": "waiting"}, advisory={"retrieved_memories": values},
                                build_request=builder, compact_sections=("retrieved_memories",), source_reader=sources)
    assert not managed.manifest.compacted_sections
    assert len(managed.advisory["retrieved_memories"]) == len(values)
    assert all(item["non_whitelist_fact"] == f"hidden-{i}" for i, item in enumerate(managed.advisory["retrieved_memories"]))
    assert managed.authoritative == {"command": "hold"} and managed.continuity == {"step": "waiting"}


def test_one_large_record_becomes_a_recoverable_view_not_an_inaccessible_omission(tmp_path):
    sources = reader(tmp_path)
    original = {"record_id": "long", "non_whitelist_fact": "detail" * 18000 + "TAIL"}
    managed = manager().fit(scope="test", context_id="test", authoritative={"must": "hold"}, continuity={},
                            advisory={"retrieved_memories": [original]}, build_request=builder,
                            compact_sections=("retrieved_memories",), source_reader=sources)
    assert managed.manifest.used_input_tokens <= managed.manifest.max_input_tokens
    overview = managed.advisory["retrieved_memories"][0]
    assert not overview["details_complete"]
    restored, _, _ = read_all(sources, overview["source_ref"], field="/non_whitelist_fact", max_chars=4000)
    assert restored == original["non_whitelist_fact"]


def test_character_and_count_prefilters_keep_a_complete_candidate_catalog(tmp_path):
    sources = reader(tmp_path)
    registry = RobotRegistry([])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="question", presence={})
    values = [{"record_id": f"record-{i}", "payload": "field" * 6000} for i in range(5)]
    assembly = MissionPlanningContextAssembler(MissionPlanningContextBudget(max_memories=1)).assemble(
        mission_id="question", command="read without moving", state_snapshot=snapshot, iteration=1,
        planner_context=MissionPlannerContext(retrieved_memories=values, source_reader=sources),
    )
    assert len(assembly.envelope.advisory["retrieved_memories"]) == 1
    catalog_ref = assembly.envelope.advisory[SOURCE_INDEX_SECTION][0]["source_ref"]
    catalog, _, _ = read_all(sources, catalog_ref)
    entries = json.loads(catalog)["sources"]
    assert len(entries) == 5
    for entry, original in zip(entries, values):
        data, _, _ = read_all(sources, entry["source_ref"], field="/payload")
        assert data == original["payload"]


def test_critical_layers_still_fail_closed_instead_of_becoming_optional_sources(tmp_path):
    sources = reader(tmp_path)
    with pytest.raises(ContextBudgetExceeded, match="critical|authoritative"):
        manager().fit(scope="test", context_id="test", authoritative={"must": "不能丢失" * 8000},
                      continuity={}, advisory={"retrieved_memories": [{"record_id": "optional"}]},
                      build_request=builder, source_reader=sources)


def test_long_conversation_message_can_be_read_back_without_rewriting_transcript(tmp_path):
    history = ConversationHistory(tmp_path / "conversation.jsonl")
    original = "完整消息" * 4000 + "最后一句是关键"
    history.append(operator_id="operator", conversation_id="conversation-a", role="user", content={"text": original})
    before = history.store.path.read_bytes()
    sources = reader(tmp_path)
    overview = history.recent("operator", "conversation-a", source_reader=sources)[0]
    assert not overview["details_complete"]
    raw, _, _ = read_all(sources, overview["source_ref"], field="/content/content/text")
    assert raw == original and history.store.path.read_bytes() == before
    assert history.recent("other", "conversation-a", source_reader=sources) == []


def test_rag_source_retains_full_text_and_extra_metadata_after_the_old_excerpt_cut(tmp_path):
    original = {"source_kind": "external_knowledge", "chunk_id": "chunk-1", "doc_id": "manual",
                "clean_text": "文档原文" * 2500 + "TAIL-DETAIL", "source_url": "https://example.invalid/manual",
                "allowed_use": "reference_only", "calibration_appendix": {"not_in_old_projection": "full appendix"}}
    class Retriever:
        def query(self, query, *, top_k=5):
            return [{"record": original, "score": 0.9}]
    adapter = ExternalKnowledgeRagAdapter(Retriever())
    legacy = adapter.retrieve("query")[0]
    assert legacy["excerpt_truncated"] and "TAIL-DETAIL" not in legacy["excerpt"]
    sources = reader(tmp_path)
    item = adapter.retrieve("query", source_reader=sources)[0]
    text, _, _ = read_all(sources, item["source_ref"], field="/clean_text")
    assert text == original["clean_text"]
    appendix = sources(source_ref=item["source_ref"], field="/calibration_appendix/not_in_old_projection")
    assert appendix["text"] == "full appendix" and not appendix["can_assert_current_state"]


class SourceRuntime:
    def __init__(self, window, field, expected):
        self.window, self.field, self.expected = window, field, expected
        self.calls, self.parts = [], []
        self.next_read = None

    def select_model(self, *, task):
        return ModelDescriptor(id="test", name="test", provider="local", context_window=self.window,
                               max_tokens=8192, supports_tools=True)

    def status(self):
        return {"model": "test"}

    def chat_completion(self, *, messages, tools, temperature=0, max_tokens=4096, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        payload = json.loads(messages[-1]["content"])
        advisory = payload["planning_context"]["advisory"]
        reads = [item["data"] for item in advisory.get("agent_tool_observations", [])
                 if item.get("kind") == "context_source" and "text" in item.get("data", {})]
        if reads:
            newest = reads[0]
            if not self.parts or newest["offset"] == len("".join(self.parts)):
                self.parts.append(newest["text"])
            self.next_read = newest.get("next_read")
        if not self.parts:
            reference = advisory["retrieved_memories"][0]["source_ref"]
            name, args = READ_CONTEXT_SOURCE_TOOL, {"source_ref": reference, "field": self.field}
        elif self.next_read:
            name, args = READ_CONTEXT_SOURCE_TOOL, self.next_read
        else:
            assert "".join(self.parts) == self.expected
            name, args = "answer_operator", {"message": "已完整取回指定字段；没有执行新动作。"}
        return ChatCompletion(content=None, tool_calls=[ToolCall(id=str(len(self.calls)), name=name, arguments=args)],
                              usage=TokenUsage(10, 20, 30), model="test", finish_reason="tool_calls")


@pytest.mark.parametrize("window", [8192, 131072])
def test_exact_context_chunks_reach_actual_model_payload_under_small_and_large_windows(tmp_path, window):
    expected = "完整原文" * 5000 + "关键尾部"
    sources = reader(tmp_path)
    registry = RobotRegistry([])
    original = {"record_id": "original", "non_whitelist_fact": expected}
    reference = sources.register(original, kind="retrieved_memories")
    previous_jobs = set()
    # A later question must earn its own progress credits for the same original,
    # rather than exhausting eight ordinary reads against an old delivery ledger.
    for question in ("first-question", "next-question"):
        assert sources.register(original, kind="retrieved_memories") == reference
        snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id="question", presence={})
        provider = SourceRuntime(window, "/non_whitelist_fact", expected)
        planner = LLMMissionPlanner(provider_runtime=provider)
        result = MissionDeliberationRuntime(registry=registry, policy=planner).deliberate(
            mission_id="question", command=f"{question}: 读取原始字段，不执行新动作", state_snapshot=snapshot,
            planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), source_reader=sources,
                                                 retrieved_memories=[original]),
        )
        assert result.status == "answered"
        jobs = {item.data["read_job_id"] for item in result.observations if item.kind == "context_source"}
        assert len(jobs) == 1 and not jobs.intersection(previous_jobs)
        previous_jobs.update(jobs)
        assert "".join(provider.parts) == expected
        assert all(call["max_tokens"] == 3072 for call in provider.calls)
        assert all(READ_CONTEXT_SOURCE_TOOL in {tool["function"]["name"] for tool in call["tools"]}
                   for call in provider.calls)
        if window == 8192:
            assert len(provider.parts) > 8
