from __future__ import annotations

from dataclasses import replace

import pytest

from fireclaw_core.agent.robot_registry import (
    RobotRegistry,
    RobotRegistryEntry,
)
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision,
    MissionDeliberationRuntime,
    MissionStateObservation,
)
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.planning_context import (
    MissionPlanningContextAssembler,
    MissionPlanningContextAssemblyError,
    MissionPlanningContextBudget,
)
from fireclaw_core.planner.llm_planner import (
    build_constrained_graph_proposal_tool,
)
from fireclaw_core.memory.context_sources import ContextSourceReader


@pytest.mark.parametrize('source_aware', [False, True])
def test_current_agent_tool_output_survives_dense_automatic_history(source_aware):
    _, snapshot = _snapshot()
    context = _context(snapshot,
        conversation_history=[{'record_id': f'chat-{i}', 'text': 'h' * 1550} for i in range(12)],
        historical_execution=[{'mission_id': f'old-{i}', 'summary': 'e' * 2200} for i in range(3)],
        shared_world_entities=[{'record_id': 'old-entity', 'description': 's' * 2500}],
        source_reader=ContextSourceReader(principal={'actor': 'operator', 'scope': 'test'})
            if source_aware else None)
    observation = MissionStateObservation(kind='agent_tool:assess_fixture', iteration=1,
        authoritative=False, data={'status': 'executed', 'tool_name': 'assess_fixture',
            'decision': {'policy_audit': 'p' * 4000},
            'output': {'eligible': True, 'reason_code': 'ready_for_proposal', 'runtime': 'not_started'}})
    assembly = MissionPlanningContextAssembler().assemble(mission_id='mission-1',
        command='Prepare the shared operation at (2, 1)', state_snapshot=snapshot,
        planner_context=context, iteration=2, observations=[observation])
    envelope = assembly.envelope
    feedback = envelope.advisory['agent_tool_observations']
    assert feedback and feedback[0].get('data', {}).get('output', {}).get('eligible') is True
    assert not feedback[0]['authoritative']
    assert envelope.authoritative['observations'] == []
    assert envelope.manifest.used_dynamic_chars <= envelope.manifest.max_dynamic_chars == 32000
    assert any(section.omitted_count or section.included_chars < 2400
        for section in envelope.manifest.sections if section.name == 'shared_world_entities')


def _registry() -> RobotRegistry:
    return RobotRegistry([
        RobotRegistryEntry(
            robot_id="robot-a",
            base_url="http://robot-a.test",
            capabilities=("navigate", "recon"),
            zone="west",
        )
    ])


def _snapshot():
    registry = _registry()
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="mission-1",
        presence={
            "robot-a": {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": 80,
                        "current_floor": 1,
                    },
                    "emergency_stop": {"active": False},
                },
            }
        },
        captured_at="2026-07-28T01:00:01+00:00",
    )
    return registry, snapshot


def _context(snapshot, **overrides):
    values = {
        "available_robots": list(_registry().enabled_entries()),
        "state_snapshot": snapshot.to_dict(),
        "retrieved_memories": [],
        "operator_corrections": [],
        "external_knowledge": [],
    }
    values.update(overrides)
    return MissionPlannerContext(**values)


def test_assembler_preserves_critical_context_and_provenance() -> None:
    _, snapshot = _snapshot()
    observation = MissionStateObservation(
        kind="robot_state",
        subject_id="robot-a",
        iteration=1,
        data={
            "found": True,
            "robot": {
                "robot_id": "robot-a",
                "emergency_stop_active": False,
            },
        },
    )
    context = _context(
        snapshot,
        operator_clarifications=[{
            "round": 1,
            "question": "请提供坐标。",
            "answer": "map 坐标 (1.8, -0.1)",
            "answer_source": "authenticated_operator",
        }],
        operator_corrections=[{"record_id": "correction-1"}],
        retrieved_memories=[{"record_id": "memory-1"}],
        external_knowledge=[{"knowledge_id": "guide-1"}],
    )

    assembly = MissionPlanningContextAssembler().assemble(
        mission_id="mission-1",
        command="经西侧楼梯去二楼",
        state_snapshot=snapshot,
        planner_context=context,
        iteration=2,
        observations=(observation,),
        validation_errors=("previous proposal was invalid",),
        plan_revision=2,
        supersedes_plan_id="mission-1:plan:1",
        invalidation_evidence_ids=("evidence:route-blocked",),
    )

    envelope = assembly.envelope
    authoritative = envelope.authoritative
    assert authoritative["operator_command"] == "经西侧楼梯去二楼"
    assert authoritative["operator_clarifications"][0][
        "answer_source"
    ] == "authenticated_operator"
    assert authoritative["snapshot_contract"]["snapshot_id"] == (
        snapshot.snapshot_id
    )
    assert authoritative["observations"] == [observation.to_dict()]
    assert authoritative["validation_errors"] == [
        "previous proposal was invalid"
    ]
    assert authoritative["invalidation_evidence_ids"] == [
        "evidence:route-blocked"
    ]
    assert envelope.continuity["supersedes_plan_id"] == (
        "mission-1:plan:1"
    )
    assert envelope.manifest.safety_critical_context_preserved is True
    sections = {
        section.name: section
        for section in envelope.manifest.sections
    }
    assert sections["observations"].critical is True
    assert sections["observations"].trust == "authoritative"
    assert sections["operator_clarifications"].critical is True
    assert sections["operator_clarifications"].trust == "authoritative"
    assert sections["operator_corrections"].trust == (
        "operator_advisory"
    )
    assert sections["external_knowledge"].trust == (
        "untrusted_advisory"
    )


@pytest.mark.parametrize("model_context", [
    {"omitted_advisory_items": 2},
    {"omitted_advisory_items": 2, "omitted_refs": [{"ref": "page-1"}, {"ref": "page-2"}]},
])
def test_prompt_policy_reports_model_budget_omissions_once(model_context):
    _, snapshot = _snapshot()
    envelope = MissionPlanningContextAssembler().assemble(
        mission_id="mission-1", command="总结历史", state_snapshot=snapshot,
        planner_context=_context(snapshot), iteration=1,
    ).envelope
    envelope = replace(envelope, manifest=replace(envelope.manifest, model_context=model_context))
    assert envelope.to_prompt_dict()["context_policy"]["omitted_advisory_items"] == 2


def test_explicit_history_retrieval_wins_over_automatic_chat_under_budget():
    _, snapshot = _snapshot()
    observation = MissionStateObservation(
        kind="task_history", iteration=1, authoritative=False, subject_id="mission-old",
        data={"mission_id": "mission-old", "records": [{"record_id": "visual-1", "image": {"sha256": "a" * 64}}]},
    )
    base = MissionPlanningContextAssembler().assemble(
        mission_id="mission-1", command="刚才相机看到了什么", state_snapshot=snapshot,
        planner_context=_context(snapshot), iteration=2, observations=[observation],
    )
    assembler = MissionPlanningContextAssembler(MissionPlanningContextBudget(
        max_dynamic_chars=base.envelope.manifest.used_dynamic_chars,
    ))
    result = assembler.assemble(
        mission_id="mission-1", command="刚才相机看到了什么", state_snapshot=snapshot,
        planner_context=_context(snapshot, conversation_history=[{"message": "old conversation " * 200}],
                                 historical_execution=[{"message": "automatic history " * 200}]),
        iteration=2, observations=[observation],
    )
    evidence = result.envelope.advisory["agent_tool_observations"]
    assert evidence[0]["data"]["records"][0]["record_id"] == "visual-1"
    assert not result.envelope.advisory["conversation_history"]
    assert not result.envelope.authoritative["observations"]


def test_assembler_prioritizes_advisory_sections_under_budget() -> None:
    _, snapshot = _snapshot()
    correction = {"record_id": "correction-1", "content": "hold west"}
    context_with_correction = _context(
        snapshot,
        operator_corrections=[correction],
    )
    correction_only = MissionPlanningContextAssembler(
        MissionPlanningContextBudget(max_dynamic_chars=100_000)
    ).assemble(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=context_with_correction,
        iteration=1,
    )
    exact_budget = correction_only.envelope.manifest.used_dynamic_chars
    context = _context(
        snapshot,
        operator_corrections=[correction],
        retrieved_memories=[
            {"record_id": "memory-1", "content": "past route"}
        ],
        external_knowledge=[
            {"knowledge_id": "guide-1", "excerpt": "route guidance"}
        ],
    )

    assembly = MissionPlanningContextAssembler(
        MissionPlanningContextBudget(
            max_dynamic_chars=exact_budget,
        )
    ).assemble(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=context,
        iteration=1,
    )

    assert assembly.planner_context.operator_corrections == [correction]
    assert assembly.planner_context.retrieved_memories == []
    assert assembly.planner_context.external_knowledge == []
    assert assembly.planner_context.state_snapshot == snapshot.to_dict()
    assert assembly.planner_context.tool_exposed_belief_ids == ()
    sections = {
        section.name: section
        for section in assembly.envelope.manifest.sections
    }
    assert dict(
        sections["retrieved_memories"].omission_reasons
    ) == {"dynamic_budget": 1}
    assert dict(
        sections["external_knowledge"].omission_reasons
    ) == {"dynamic_budget": 1}


def test_assembler_deduplicates_and_applies_item_limits() -> None:
    _, snapshot = _snapshot()
    memory = {"record_id": "memory-1"}
    context = _context(
        snapshot,
        retrieved_memories=[
            memory,
            dict(memory),
            {"record_id": "memory-2"},
        ],
    )

    assembly = MissionPlanningContextAssembler(
        MissionPlanningContextBudget(
            max_dynamic_chars=100_000,
            max_memories=1,
        )
    ).assemble(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=context,
        iteration=1,
    )

    assert assembly.planner_context.retrieved_memories == [memory]
    section = next(
        item
        for item in assembly.envelope.manifest.sections
        if item.name == "retrieved_memories"
    )
    assert dict(section.omission_reasons) == {
        "duplicate_item": 1,
        "item_limit": 1,
    }
    assert section.included_refs == ("memory-1",)
    assert section.omitted_refs == (
        ("memory-1", "duplicate_item"),
        ("memory-2", "item_limit"),
    )


def test_tool_schema_exposes_only_knowledge_in_projected_context() -> None:
    _, snapshot = _snapshot()
    context = _context(
        snapshot,
        external_knowledge=[
            {"knowledge_id": "guide-1", "excerpt": "first"},
            {"knowledge_id": "guide-2", "excerpt": "second"},
        ],
    )
    assembly = MissionPlanningContextAssembler(
        MissionPlanningContextBudget(
            max_dynamic_chars=100_000,
            max_external_knowledge=1,
        )
    ).assemble(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=context,
        iteration=1,
    )

    tool = build_constrained_graph_proposal_tool(
        assembly.planner_context
    )
    knowledge_schema = (
        tool["function"]["parameters"]["properties"]["knowledge_refs"]
    )
    assumption_schema = (
        tool["function"]["parameters"]["properties"]["nodes"]["items"][
            "properties"
        ]["belief_assumptions"]["items"]["properties"][
            "knowledge_refs"
        ]
    )
    assert knowledge_schema["items"]["enum"] == ["guide-1"]
    assert assumption_schema["items"]["enum"] == ["guide-1"]
    section = next(
        item
        for item in assembly.envelope.manifest.sections
        if item.name == "external_knowledge"
    )
    assert section.included_refs == ("guide-1",)
    assert section.omitted_refs == (("guide-2", "item_limit"),)


def test_assembler_fails_closed_instead_of_truncating_critical_context() -> None:
    _, snapshot = _snapshot()
    context = _context(snapshot)

    with pytest.raises(
        MissionPlanningContextAssemblyError,
        match="will not be silently truncated",
    ):
        MissionPlanningContextAssembler(
            MissionPlanningContextBudget(max_dynamic_chars=64)
        ).assemble(
            mission_id="mission-1",
            command="去二楼",
            state_snapshot=snapshot,
            planner_context=context,
            iteration=1,
        )


class _EscalatePolicy:
    def __init__(self) -> None:
        self.calls = 0

    def decide(self, _request):
        self.calls += 1
        return MissionDeliberationDecision.escalate(
            "operator review required",
            reason_code="test_escalation",
        )


def test_runtime_persists_exact_context_manifest_for_each_attempt() -> None:
    registry, snapshot = _snapshot()
    policy = _EscalatePolicy()
    runtime = MissionDeliberationRuntime(
        registry=registry,
        policy=policy,
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
    )

    assert result.status == "escalated"
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.context_id is not None
    assert attempt.context_manifest is not None
    assert attempt.context_manifest[
        "safety_critical_context_preserved"
    ] is True
    serialized = result.to_dict()["attempts"][0]
    assert serialized["context_id"] == attempt.context_id
    assert serialized["context_manifest"]["used_dynamic_chars"] > 0
    assert policy.calls == 1


def test_runtime_blocks_before_policy_when_critical_context_exceeds_budget(
) -> None:
    registry, snapshot = _snapshot()
    policy = _EscalatePolicy()
    runtime = MissionDeliberationRuntime(
        registry=registry,
        policy=policy,
        context_assembler=MissionPlanningContextAssembler(
            MissionPlanningContextBudget(max_dynamic_chars=64)
        ),
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
    )

    assert result.status == "blocked"
    assert result.reason_code == "context_budget_exceeded"
    assert policy.calls == 0
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.operation == "assemble_context"
    assert attempt.outcome == "rejected"
    assert attempt.context_id is None
    assert attempt.context_manifest is None


def test_conversation_budget_reports_omissions_without_promoting_old_state():
    _, snapshot = _snapshot()
    context = _context(snapshot, conversation_history=[
        {"record_id": "too-large", "content": {"role": "assistant", "content": "x" * 12000}},
        {"record_id": "recent", "content": {"role": "user", "content": "总结上一任务"}},
    ], historical_execution=[{"record_id": "old-outcome", "mission_id": "mission-old", "status": "failed"}])
    assembly = MissionPlanningContextAssembler().assemble(
        mission_id="mission-1", command="为什么失败？", state_snapshot=snapshot,
        planner_context=context, iteration=1,
    )
    sections = {section.name: section for section in assembly.envelope.manifest.sections}
    assert sections["conversation_history"].omitted_count == 1
    assert dict(sections["conversation_history"].omission_reasons) == {"item_too_large": 1}
    assert assembly.envelope.authoritative["operator_command"] == "为什么失败？"
    assert "historical_execution" not in assembly.envelope.authoritative
    assert assembly.envelope.advisory["historical_execution"][0]["status"] == "failed"
    assert assembly.envelope.manifest.safety_critical_context_preserved is True
