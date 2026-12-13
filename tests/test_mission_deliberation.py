from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from fireclaw_core.agent.bounded_loop import BoundedAgentLoop
from fireclaw_core.agent.loop_checkpoint import (
    JsonlAgentLoopCheckpointStore,
)
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision,
    MissionDeliberationLimits,
    MissionDeliberationRuntime,
    MissionSnapshotReader,
)
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlannerContext,
    MissionPlanningResult,
    MissionSubtask,
)
from fireclaw_core.mission.mission_state import (
    MissionEnvironmentFact,
    MissionStateSnapshotBuilder,
)
from fireclaw_core.mission.planning_context import (
    MissionPlanningContextAssembler,
    MissionPlanningContextAssemblyError,
)
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding


def _registry() -> RobotRegistry:
    return RobotRegistry([
        RobotRegistryEntry(
            robot_id="robot-a",
            base_url="http://robot-a.test",
            capabilities=("victim_search",),
        ),
    ])


def _snapshot():
    return MissionStateSnapshotBuilder(registry=_registry()).build(
        mission_id="mission-1",
        presence={
            "robot-a": {
                "online": True,
                "last_seen_at": "2026-07-28T01:00:00+00:00",
                "state": {
                    "robot_state": {
                        "battery_percent": 85,
                        "current_floor": 1,
                    }
                },
            }
        },
        captured_at="2026-07-28T01:00:01+00:00",
    )


def _context(snapshot):
    return MissionPlannerContext(
        available_robots=_registry().enabled_entries(),
        state_snapshot=snapshot.to_dict(),
    )


def _planning_result(*, floor: int = 2) -> MissionPlanningResult:
    return MissionPlanningResult(
        status="planned",
        message="planned",
        intent="search",
        plan=MissionPlan(
            intent="search",
            command="去二楼搜索受困人员",
            subtasks=[
                MissionSubtask(
                    robot_id="robot-a",
                    command="去二楼搜索受困人员",
                    floor=floor,
                    capability_required="victim_search",
                )
            ],
        ),
    )


class _SequencePolicy:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.requests = []

    def decide(self, request):
        self.requests.append(request)
        return self.decisions.pop(0)


def test_rejected_plan_feedback_survives_successful_state_read():
    snapshot = MissionStateSnapshotBuilder(registry=_registry()).build(
        mission_id="mission-1", presence={"robot-a": {"online": False}},
        captured_at="2026-07-28T01:00:01+00:00")
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.escalate("Required robot is offline."),
    ])
    result = MissionDeliberationRuntime(registry=_registry(), policy=policy).deliberate(
        mission_id="mission-1", command="去二楼搜索受困人员", state_snapshot=snapshot,
        planner_context=_context(snapshot), proposal_validators=(lambda _plan: ["Required robot is offline."],))
    assert result.status == "escalated" and result.task_graph is None
    assert result.attempts[0].reason_code == "invalid_plan_proposal"
    assert result.attempts[1].outcome == "observed"
    assert policy.requests[2].validation_errors == result.attempts[0].validation_errors
    assert policy.requests[2].context_envelope.authoritative["validation_errors"] == list(result.attempts[0].validation_errors)


def _run(policy, *, snapshot=None, limits=None, **kwargs):
    current_snapshot = snapshot or _snapshot()
    runtime = MissionDeliberationRuntime(
        registry=_registry(),
        policy=policy,
        limits=limits,
        **kwargs,
    )
    return runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=current_snapshot,
        planner_context=_context(current_snapshot),
    )


def _history_run(policy, *, reader=None, limits=None, **kwargs):
    snapshot = _snapshot()
    runtime = MissionDeliberationRuntime(registry=_registry(), policy=policy, limits=limits, **kwargs)
    return runtime.deliberate(
        mission_id="mission-1", command="总结前两次任务，不移动，不拍照",
        state_snapshot=snapshot, planner_context=replace(_context(snapshot), history_reader=reader or _history_page),
    )


def _history_page(mission_id, offset=0, **options):
    return {"mission_id": mission_id, "view": options.get("view", "all"), "offset": offset,
            "total_records": 10, "next_offset": offset + 1, "records": [{
                "record_id": f"{mission_id}-{offset}", "mission_id": mission_id, "robot_id": "robot-a",
                "observed_at": "2026-10-20T07:55:34+00:00", "content": {
                    "status": "observed", "summary": "gray floor", "image": {"relative_path": "frame.jpg"},
                },
            }]}


def _world_page(**query):
    offset = query.get("offset", 0)
    return {"offset": offset, "total_entities": 10, "entities": [{
        "entity_id": f"entity-{offset}", "canonical_name": "cylinder", "last_observed_pose": None,
        "last_seen_at": "2026-10-20T09:15:00+00:00", "source_mission_ids": ["mission-old"],
        "evidence_event_ids": [f"observation-{offset}"], "attributes": [{"image_sha256": "frame-hash"}],
    }]}


def _memory_run(policy, *, reader=None, limits=None, **kwargs):
    snapshot = _snapshot()
    return MissionDeliberationRuntime(registry=_registry(), policy=policy, limits=limits, **kwargs).deliberate(
        mission_id="mission-1", command="刚才观察到的物体哪些有 map 坐标？只查记录，不移动、不拍照",
        state_snapshot=snapshot, planner_context=replace(
            _context(snapshot), history_reader=_history_page, world_memory_reader=reader or _world_page),
    )


def test_world_reads_can_continue_beyond_four_without_using_live_observation_quota():
    policy = _SequencePolicy([MissionDeliberationDecision.query_world({"offset": i}) for i in range(5)]
                             + [MissionDeliberationDecision.answer("五条记录的位置未知，物体身份不能确认。")])
    result = _memory_run(policy, limits=MissionDeliberationLimits(max_iterations=1, max_observations=0))
    assert result.status == "answered" and len(result.observations) == 5 and result.task_graph is None
    assert [request.history_queries_remaining for request in policy.requests] == [8, 7, 6, 5, 4, 3]
    assert all(item.authoritative is False for item in result.observations)


def test_history_and_world_queries_share_one_allowance_not_two():
    policy = _SequencePolicy([
        MissionDeliberationDecision.history("mission-old"), MissionDeliberationDecision.query_world({}),
        MissionDeliberationDecision.history("mission-old", 1), MissionDeliberationDecision.answer("有限总结。"),
    ])
    result = _memory_run(policy, limits=MissionDeliberationLimits(max_history_queries=3))
    assert result.status == "answered"
    assert [request.history_queries_remaining for request in policy.requests] == [3, 2, 1, 0]
    assert [request.answer_only for request in policy.requests] == [False, False, False, True]


def test_world_duplicate_larger_limit_does_not_repeat_io_and_next_offset_does():
    reader = MagicMock(side_effect=_world_page)
    policy = _SequencePolicy([
        MissionDeliberationDecision.query_world({"limit": 20}),
        MissionDeliberationDecision.query_world({"limit": 50, "offset": 0}),
        MissionDeliberationDecision.query_world({"offset": 1}),
        MissionDeliberationDecision.answer("有限总结。"),
    ])
    result = _memory_run(policy, reader=reader)
    assert result.status == "answered" and reader.call_count == 2
    assert result.attempts[1].reason_code == "repeated_world_memory_read"
    assert "next_offset=1" in policy.requests[2].validation_errors[0]


@pytest.mark.parametrize("bad_decision", [
    MissionDeliberationDecision.query_world({"offset": 1}),
    MissionDeliberationDecision.history("mission-old"),
    MissionDeliberationDecision.propose(_planning_result()),
    MissionDeliberationDecision.execute_tool("navigate_to_point", {}, tool_effect="physical"),
    MissionDeliberationDecision.escalate("Incomplete", reason_code="provider_response_truncated"),
])
def test_world_answer_only_blocks_actions_or_further_reads_and_preserves_evidence(bad_decision):
    reader, dispatcher = MagicMock(side_effect=_world_page), MagicMock()
    policy = _SequencePolicy([MissionDeliberationDecision.query_world({}), bad_decision])
    result = _memory_run(policy, reader=reader, limits=MissionDeliberationLimits(max_history_queries=1),
                         agent_tool_runtime=dispatcher)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert policy.requests[-1].answer_only and reader.call_count == 1
    assert "mission-old" in result.message and "frame-hash" in result.message and "位置" in result.message
    assert result.task_graph is None and result.observation_request is None
    dispatcher.execute.assert_not_called()


def test_world_output_truncation_gets_one_isolated_answer_before_query_limit():
    policy = _SequencePolicy([
        MissionDeliberationDecision.query_world({}),
        MissionDeliberationDecision.escalate("Incomplete", reason_code="provider_response_truncated"),
        MissionDeliberationDecision.answer("这些图像实体没有物体坐标。"),
    ])
    result = _memory_run(policy)
    assert result.status == "answered" and result.reason_code == "operator_answer"
    assert [item.operation for item in result.attempts] == ["query_world_entities", "finalize_history", "answer_operator"]
    assert policy.requests[-1].answer_only and policy.requests[-1].history_queries_remaining == 0


def test_world_outage_uses_evidence_without_provider_retry():
    policy = _SequencePolicy([
        MissionDeliberationDecision.query_world({}),
        MissionDeliberationDecision.escalate("Unavailable", reason_code="provider_api_error"),
    ])
    result = _memory_run(policy)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert len(policy.requests) == 2 and "frame-hash" in result.message


@pytest.mark.parametrize("cancel", [False, True])
def test_world_read_deadline_and_cancellation_never_start_extra_model_or_action(cancel):
    clock, cancelled = [0.0], [False]

    def reader(**query):
        if cancel:
            cancelled[0] = True
        else:
            clock[0] = 2.0
        return _world_page(**query)

    policy = _SequencePolicy([MissionDeliberationDecision.query_world({})])
    result = _memory_run(policy, reader=reader, limits=MissionDeliberationLimits(timeout_seconds=1),
                         monotonic=lambda: clock[0], cancellation_requested=lambda: cancelled[0])
    assert len(policy.requests) == 1 and result.task_graph is None
    assert result.status == ("cancelled" if cancel else "answered")
    if not cancel:
        assert result.reason_code == "history_answer_incomplete" and "frame-hash" in result.message


def test_world_read_checkpoint_restores_shared_budget_and_duplicate_detection(tmp_path):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "world-loop.jsonl")
    reader = MagicMock(side_effect=_world_page)

    class ReadThenLoseProcess:
        def decide(self, request):
            if request.iteration == 1:
                return MissionDeliberationDecision.query_world({"limit": 20})
            raise SystemExit("process loss")

    limits = MissionDeliberationLimits(max_history_queries=2)
    with pytest.raises(SystemExit):
        _memory_run(ReadThenLoseProcess(), reader=reader, limits=limits, checkpoint_store=store)
    policy = _SequencePolicy([MissionDeliberationDecision.query_world({"limit": 50}),
                              MissionDeliberationDecision.answer("已查到记录，不能确认物体坐标和身份。")])
    result = _memory_run(policy, reader=reader, limits=limits, checkpoint_store=store)
    assert result.status == "answered" and reader.call_count == 1
    assert policy.requests[0].history_queries_remaining == 1 and policy.requests[-1].answer_only
    assert result.attempts[1].reason_code == "repeated_world_memory_read"


def test_world_reads_do_not_reset_physical_planning_budget():
    policy = _SequencePolicy([
        MissionDeliberationDecision.query_world({}),
        MissionDeliberationDecision.propose(_planning_result(floor=0)),
        MissionDeliberationDecision.propose(_planning_result(floor=0)),
    ])
    result = _memory_run(policy, limits=MissionDeliberationLimits(max_iterations=2))
    assert result.status == "blocked" and result.reason_code == "iteration_limit"
    assert len(policy.requests) == 3 and result.task_graph is None


def test_history_has_a_separate_budget_and_can_answer_after_five_reads():
    policy = _SequencePolicy([
        MissionDeliberationDecision.history("mission-old", offset, view="visual") for offset in range(5)
    ] + [MissionDeliberationDecision.answer("已查阅两个任务的现有证据。")])
    result = _history_run(policy, limits=MissionDeliberationLimits(max_iterations=1, max_observations=0))
    assert result.status == "answered" and result.task_graph is None
    assert len(result.attempts) == 6 and len(result.observations) == 5
    assert [request.history_queries_remaining for request in policy.requests] == [8, 7, 6, 5, 4, 3]


def test_history_limit_reserves_an_answer_only_turn():
    policy = _SequencePolicy([
        MissionDeliberationDecision.history("mission-old", offset) for offset in range(2)
    ] + [MissionDeliberationDecision.answer("证据尚未取全，只能做有限总结。")])
    result = _history_run(policy, limits=MissionDeliberationLimits(max_history_queries=2))
    assert result.status == "answered" and len(result.attempts) == 3
    assert [request.answer_only for request in policy.requests] == [False, False, True]
    assert policy.requests[-1].history_queries_remaining == 0


@pytest.mark.parametrize("bad_decision", [
    MissionDeliberationDecision.history("mission-old", 1),
    MissionDeliberationDecision.propose(_planning_result()),
    MissionDeliberationDecision.execute_tool("navigate_to_point", {}, tool_effect="physical"),
    MissionDeliberationDecision.inspect("robot_state"),
    MissionDeliberationDecision.answer(""),
    None,
])
def test_answer_only_refuses_more_reads_proposals_or_actions(bad_decision):
    reader = MagicMock(side_effect=_history_page)
    dispatcher = MagicMock()
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old", view="visual"), bad_decision])
    result = _history_run(policy, reader=reader, limits=MissionDeliberationLimits(max_history_queries=1),
                          agent_tool_runtime=dispatcher)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert result.task_graph is None and result.observation_request is None
    assert result.attempts[-1].operation == "answer_operator"
    assert "mission-old" in result.message and "frame.jpg" in result.message
    assert "9 条记录未读取" in result.message
    assert reader.call_count == 1
    dispatcher.execute.assert_not_called()


def test_non_cooperative_history_policy_is_bounded_and_does_not_repeat_io():
    reader = MagicMock(side_effect=_history_page)
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old")] * 4)
    result = _history_run(policy, reader=reader, limits=MissionDeliberationLimits(max_history_queries=3))
    assert result.status == "answered" and len(policy.requests) == 4
    assert reader.call_count == 1
    assert [attempt.reason_code for attempt in result.attempts[1:3]] == ["repeated_history_read"] * 2
    assert policy.requests[-1].answer_only is True


def test_history_queries_do_not_reset_the_physical_planning_budget():
    policy = _SequencePolicy([
        MissionDeliberationDecision.history("mission-old"),
        MissionDeliberationDecision.propose(_planning_result(floor=0)),
        MissionDeliberationDecision.propose(_planning_result(floor=0)),
    ])
    result = _history_run(policy, limits=MissionDeliberationLimits(max_iterations=2))
    assert result.status == "blocked" and result.reason_code == "iteration_limit"
    assert len(policy.requests) == 3 and result.task_graph is None


def test_history_allowance_survives_checkpoint_resume(tmp_path):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "history-loop.jsonl")
    reader = MagicMock(side_effect=_history_page)

    class ReadThenLoseProcess:
        def decide(self, request):
            if request.iteration == 1:
                return MissionDeliberationDecision.history("mission-old")
            raise SystemExit("process loss")

    limits = MissionDeliberationLimits(max_history_queries=2)
    with pytest.raises(SystemExit):
        _history_run(ReadThenLoseProcess(), reader=reader, limits=limits, checkpoint_store=store)
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old", 1),
                              MissionDeliberationDecision.answer("已根据已有记录回答。")])
    result = _history_run(policy, reader=reader, limits=limits, checkpoint_store=store)
    assert result.status == "answered" and len(result.attempts) == 3
    assert policy.requests[0].iteration == 2 and policy.requests[0].history_queries_remaining == 1
    assert policy.requests[1].answer_only is True and reader.call_count == 2


def test_history_timeout_uses_evidence_without_another_model_call():
    clock = [0.0]

    def slow_reader(*args, **kwargs):
        clock[0] = 2.0
        return _history_page(*args, **kwargs)

    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old")])
    result = _history_run(policy, reader=slow_reader, limits=MissionDeliberationLimits(timeout_seconds=1),
                          monotonic=lambda: clock[0])
    assert len(policy.requests) == 1 and result.status == "answered"
    assert result.reason_code == "history_answer_incomplete" and "deliberation_timeout" in result.message
    assert "frame.jpg" in result.message


def test_final_answer_timeout_returns_partial_evidence_without_repeating_the_model():
    clock = [0.0]

    class SlowAnswer:
        calls = 0

        def decide(self, request):
            self.calls += 1
            if self.calls == 1:
                return MissionDeliberationDecision.history("mission-old")
            assert request.answer_only
            clock[0] = 2.0
            return MissionDeliberationDecision.answer("This answer arrived too late.")

    policy = SlowAnswer()
    result = _history_run(policy, limits=MissionDeliberationLimits(max_history_queries=1, timeout_seconds=1),
                          monotonic=lambda: clock[0])
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert "frame.jpg" in result.message and "deliberation_timeout" in result.message
    assert "This answer arrived too late" not in result.message
    assert policy.calls == 2


def test_history_cancellation_never_starts_finalization():
    cancelled = [False]

    def cancelling_reader(*args, **kwargs):
        cancelled[0] = True
        return _history_page(*args, **kwargs)

    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old")])
    result = _history_run(policy, reader=cancelling_reader, cancellation_requested=lambda: cancelled[0])
    assert result.status == "cancelled" and len(policy.requests) == 1


def test_context_overflow_after_history_produces_limited_evidence_without_more_calls():
    real_assembler = MissionPlanningContextAssembler()
    assembler = MagicMock()
    assembler.assemble.side_effect = [
        real_assembler.assemble(
            mission_id="mission-1", command="总结前两次任务，不移动，不拍照", state_snapshot=_snapshot(),
            planner_context=_context(_snapshot()), iteration=1,
        ),
        MissionPlanningContextAssemblyError("test critical budget exceeded"),
    ]
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old")])
    result = _history_run(policy, context_assembler=assembler)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert "context_budget_exceeded" in result.message and "frame.jpg" in result.message
    assert len(policy.requests) == 1 and result.task_graph is None


def test_history_pages_do_not_consume_current_state_observation_quota():
    policy = _SequencePolicy([
        MissionDeliberationDecision.history("mission-old", 0),
        MissionDeliberationDecision.history("mission-old", 1),
        MissionDeliberationDecision.inspect("robot_state", subject_id="robot-a"),
        MissionDeliberationDecision.answer("当前状态与两页历史分别核对。"),
    ])
    result = _history_run(policy, limits=MissionDeliberationLimits(max_observations=1))
    assert result.status == "answered"
    assert [item.kind for item in result.observations] == ["task_history", "task_history", "robot_state"]


def _truncated_decision():
    return MissionDeliberationDecision.escalate("Model output incomplete.", reason_code="provider_response_truncated")


def test_history_output_error_before_read_limit_gets_one_answer_only_turn():
    reader = MagicMock(side_effect=_history_page)
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old"), _truncated_decision(),
                              MissionDeliberationDecision.answer("已有记录显示灰色地面，图片 frame.jpg。")])
    result = _history_run(policy, reader=reader, limits=MissionDeliberationLimits(max_iterations=1))
    assert result.status == "answered" and result.reason_code == "operator_answer"
    assert [item.operation for item in result.attempts] == ["inspect_history", "finalize_history", "answer_operator"]
    assert result.attempts[1].reason_code == "provider_response_truncated"
    assert policy.requests[1].answer_only is False and policy.requests[1].history_queries_remaining == 7
    assert policy.requests[2].answer_only is True and policy.requests[2].history_queries_remaining == 0
    assert reader.call_count == 1 and result.task_graph is None


@pytest.mark.parametrize("bad_final", [
    _truncated_decision(), MissionDeliberationDecision.history("mission-old", 1),
    MissionDeliberationDecision.execute_tool("navigate_to_point", {}, tool_effect="physical"),
])
def test_early_finalization_failure_keeps_evidence_without_more_tools(bad_final):
    reader, dispatcher = MagicMock(side_effect=_history_page), MagicMock()
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old"), _truncated_decision(), bad_final])
    result = _history_run(policy, reader=reader, agent_tool_runtime=dispatcher)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert "mission-old" in result.message and "frame.jpg" in result.message
    assert len(policy.requests) == 3 and reader.call_count == 1
    dispatcher.execute.assert_not_called()


@pytest.mark.parametrize("code", ["provider_api_error", "provider_timeout", "provider_response_invalid"])
def test_history_outage_returns_evidence_without_provider_retry(code):
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old"),
                              MissionDeliberationDecision.escalate("Unavailable", reason_code=code)])
    result = _history_run(policy)
    assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
    assert "frame.jpg" in result.message and code in result.message
    assert len(policy.requests) == 2


def test_non_history_failure_does_not_get_history_answer_finalization():
    policy = _SequencePolicy([_truncated_decision()])
    result = _run(policy)
    assert result.status == "escalated" and result.reason_code == "provider_response_truncated"
    assert len(policy.requests) == 1


def test_explicit_safety_escalation_after_history_is_not_retried_or_overridden():
    policy = _SequencePolicy([MissionDeliberationDecision.history("mission-old"),
                              MissionDeliberationDecision.escalate("Unsafe target", reason_code="safety_blocked")])
    result = _history_run(policy)
    assert result.status == "escalated" and result.reason_code == "safety_blocked"
    assert len(policy.requests) == 2


def test_early_finalization_survives_checkpoint_without_another_history_read(tmp_path):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "early-finalize.jsonl")
    reader = MagicMock(side_effect=_history_page)

    class LoseProcessAtFinalization:
        def decide(self, request):
            if request.iteration == 1:
                return MissionDeliberationDecision.history("mission-old")
            if request.iteration == 2:
                return _truncated_decision()
            assert request.answer_only
            raise SystemExit("process lost after settled error")

    with pytest.raises(SystemExit):
        _history_run(LoseProcessAtFinalization(), reader=reader, checkpoint_store=store)
    policy = _SequencePolicy([MissionDeliberationDecision.answer("已查证已有记录。")])
    result = _history_run(policy, reader=reader, checkpoint_store=store)
    assert result.status == "answered" and policy.requests[0].answer_only is True
    assert policy.requests[0].iteration == 3 and reader.call_count == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_no_isolated_answer_after_deadline_or_cancellation(cancel):
    clock, cancelled = [0.0], [False]

    class Interrupted:
        calls = 0

        def decide(self, request):
            self.calls += 1
            if self.calls == 1:
                return MissionDeliberationDecision.history("mission-old")
            if cancel:
                cancelled[0] = True
            else:
                clock[0] = 2.0
            return _truncated_decision()

    policy = Interrupted()
    result = _history_run(policy, limits=MissionDeliberationLimits(timeout_seconds=1),
                          monotonic=lambda: clock[0], cancellation_requested=lambda: cancelled[0])
    assert policy.calls == 2
    if cancel:
        assert result.status == "cancelled"
    else:
        assert result.status == "answered" and result.reason_code == "history_answer_incomplete"
        assert "frame.jpg" in result.message


def test_runtime_accepts_validated_plan_proposal_without_dispatching() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ])

    result = _run(policy)

    assert result.status == "proposed"
    assert result.task_graph is not None
    assert result.task_graph.state_snapshot_id == "mission-1:state:1"
    assert result.attempts[0].outcome == "accepted"
    assert result.validation_errors == ()


def test_runtime_records_context_and_validation_stage_timings() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    events: list[tuple[str, dict]] = []
    snapshot = _snapshot()
    runtime = MissionDeliberationRuntime(
        registry=_registry(),
        policy=policy,
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
        event_sink=lambda event_type, payload: events.append(
            (event_type, dict(payload))
        ),
    )

    stages = [
        payload
        for event_type, payload in events
        if event_type == "mission_agent.stage.completed"
    ]
    assert {payload["stage"] for payload in stages} >= {
        "context_assembly",
        "plan_validation",
    }
    assert result.timing
    assert {item["stage"] for item in result.timing} >= {
        "context_assembly",
        "plan_validation",
    }
    assert all(item["duration_ms"] >= 0 for item in result.timing)


def test_runtime_can_inspect_snapshot_before_proposing() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.inspect("robot_state", subject_id="robot-a"),
        MissionDeliberationDecision.propose(_planning_result()),
    ])

    result = _run(policy)

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "observed",
        "accepted",
    ]
    assert result.observations[0].data["robot"]["battery_percent"] == 85.0
    assert len(policy.requests[1].observations) == 1


def test_runtime_resumes_after_last_committed_read(tmp_path) -> None:
    store = JsonlAgentLoopCheckpointStore(
        tmp_path / "mission-loop.jsonl"
    )

    class InspectThenLoseProcess:
        calls = 0

        def decide(self, request):
            self.calls += 1
            if self.calls == 1:
                return MissionDeliberationDecision.inspect(
                    "robot_state",
                    subject_id="robot-a",
                )
            raise SystemExit("simulated coordinator process loss")

    with pytest.raises(
        SystemExit,
        match="simulated coordinator process loss",
    ):
        _run(
            InspectThenLoseProcess(),
            checkpoint_store=store,
        )

    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    result = _run(policy, checkpoint_store=store)

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "observed",
        "accepted",
    ]
    assert policy.requests[0].iteration == 2
    assert len(policy.requests[0].observations) == 1
    assert policy.requests[0].observations[0].kind == "robot_state"


def test_runtime_rejects_repeated_snapshot_read_without_progress() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.inspect("fleet_state"),
    ])

    result = _run(policy)

    assert result.status == "blocked"
    assert result.reason_code == "repeated_state_read"
    assert [attempt.outcome for attempt in result.attempts] == [
        "observed",
        "rejected",
        "rejected",
    ]


def test_runtime_can_repair_first_duplicate_using_existing_observation():
    policy = _SequencePolicy([
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    reader = MagicMock(wraps=MissionSnapshotReader())
    result = _run(policy, snapshot_reader=reader)
    assert result.status == "proposed"
    assert len(policy.requests) == 3 and reader.read.call_count == 1
    assert len(policy.requests[2].observations) == 1
    assert policy.requests[2].observations == policy.requests[1].observations
    assert "已经查询" in policy.requests[2].validation_errors[0]
    assert result.attempts[1].reason_code == "repeated_state_read"


def test_duplicate_repair_allowance_survives_checkpoint(tmp_path):
    store = JsonlAgentLoopCheckpointStore(tmp_path / "duplicate-warning.jsonl")

    class LoseAfterWarning:
        def decide(self, request):
            if request.iteration <= 2:
                return MissionDeliberationDecision.inspect("fleet_state")
            raise SystemExit("process lost after warning")

    with pytest.raises(SystemExit, match="after warning"):
        _run(LoseAfterWarning(), checkpoint_store=store)
    reader = MagicMock(wraps=MissionSnapshotReader())
    policy = _SequencePolicy([MissionDeliberationDecision.inspect("fleet_state")])
    result = _run(policy, checkpoint_store=store, snapshot_reader=reader)
    assert result.status == "blocked" and result.reason_code == "repeated_state_read"
    assert len(policy.requests) == 1 and reader.read.call_count == 0
    assert len(result.attempts) == 3


def test_duplicate_warning_still_charges_original_iteration_limit():
    policy = _SequencePolicy([
        MissionDeliberationDecision.inspect("fleet_state"),
        MissionDeliberationDecision.inspect("fleet_state"),
    ])
    result = _run(policy, limits=MissionDeliberationLimits(max_iterations=2))
    assert result.status == "blocked" and result.reason_code == "iteration_limit"
    assert len(policy.requests) == 2


def test_runtime_can_revise_rejected_proposal_with_validator_feedback() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result(floor=0)),
        MissionDeliberationDecision.propose(_planning_result(floor=2)),
    ])

    result = _run(policy)

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "rejected",
        "accepted",
    ]
    assert "Subtask floor must be positive" in policy.requests[1].validation_errors[0]
    assert policy.requests[1].last_planning_result is not None


def test_runtime_returns_omitted_heading_feedback_then_accepts_explicit_repair() -> None:
    base = _planning_result()
    command = "前往 map 坐标 (2.0, 1.5)，目标朝向为 0。"
    subtask = replace(base.plan.subtasks[0], command=command, floor=None,
                      target={"frame_id": "map", "pose": {"x": 2.0, "y": 1.5}})
    bad = replace(base, plan=replace(base.plan, command=command, subtasks=[subtask]))
    corrected = replace(bad, plan=replace(bad.plan, subtasks=[replace(subtask,
        target={"frame_id": "map", "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0}})]))
    policy = _SequencePolicy([MissionDeliberationDecision.propose(bad),
                              MissionDeliberationDecision.propose(corrected)])
    snapshot = _snapshot()
    result = MissionDeliberationRuntime(registry=_registry(), policy=policy).deliberate(
        mission_id="mission-1", command=command, state_snapshot=snapshot,
        planner_context=_context(snapshot), proposal_validators=(validate_plan_target_binding,),
    )
    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == ["rejected", "accepted"]
    assert any("must include pose.yaw" in error for error in policy.requests[1].validation_errors)
    assert len(policy.requests) == 2


def test_runtime_blocks_after_iteration_limit() -> None:
    invalid = MissionDeliberationDecision(
        operation="unknown_operation",
        message="invalid",
    )
    policy = _SequencePolicy([invalid, invalid])

    result = _run(
        policy,
        limits=MissionDeliberationLimits(
            max_iterations=2,
            timeout_seconds=5,
            max_observations=1,
        ),
    )

    assert result.status == "blocked"
    assert result.reason_code == "iteration_limit"
    assert len(result.attempts) == 2


def test_runtime_rejects_invalid_policy_decision_type() -> None:
    class InvalidPolicy:
        def decide(self, request):
            return {"operation": "propose_plan"}

    result = _run(
        InvalidPolicy(),
        limits=MissionDeliberationLimits(max_iterations=1),
    )

    assert result.status == "blocked"
    assert result.reason_code == "iteration_limit"
    assert result.attempts[0].reason_code == "invalid_runtime_decision"


def test_runtime_fails_closed_when_proposal_cannot_be_projected() -> None:
    malformed_result = MissionPlanningResult(
        status="planned",
        message="planned",
        intent="search",
        plan="not-a-mission-plan",  # type: ignore[arg-type]
    )
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(malformed_result),
    ])

    result = _run(
        policy,
        limits=MissionDeliberationLimits(max_iterations=1),
    )

    assert result.status == "blocked"
    assert result.validation_errors == (
        "Mission plan proposal could not be projected for validation.",
    )


def test_runtime_times_out_after_policy_attempt() -> None:
    class Clock:
        value = 0.0

        def monotonic(self):
            return self.value

    clock = Clock()

    class SlowPolicy:
        def decide(self, request):
            clock.value = 2.0
            return MissionDeliberationDecision.propose(_planning_result())

    result = _run(
        SlowPolicy(),
        limits=MissionDeliberationLimits(timeout_seconds=1),
        monotonic=clock.monotonic,
    )

    assert result.status == "timed_out"
    assert result.reason_code == "deliberation_timeout"
    assert result.task_graph is None


def test_runtime_honors_cancellation_before_policy_call() -> None:
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ])

    result = _run(policy, cancellation_requested=lambda: True)

    assert result.status == "cancelled"
    assert result.attempts == ()
    assert policy.requests == []


def test_runtime_uses_shared_bounded_agent_loop(monkeypatch) -> None:
    calls = []
    original_run = BoundedAgentLoop.run

    def tracking_run(self, **kwargs):
        calls.append(kwargs["run_id"])
        return original_run(self, **kwargs)

    monkeypatch.setattr(BoundedAgentLoop, "run", tracking_run)
    result = _run(_SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ]))

    assert result.status == "proposed"
    assert calls == [result.run_id]


def test_runtime_honors_cancellation_after_policy_call() -> None:
    cancelled = False

    class CancellingPolicy:
        def decide(self, request):
            nonlocal cancelled
            cancelled = True
            return MissionDeliberationDecision.propose(_planning_result())

    result = _run(
        CancellingPolicy(),
        cancellation_requested=lambda: cancelled,
    )

    assert result.status == "cancelled"
    assert result.reason_code == "cancelled"
    assert result.attempts[0].operation == "propose_plan"
    assert result.attempts[0].outcome == "cancelled"


def test_runtime_blocks_mismatched_planner_snapshot() -> None:
    snapshot = _snapshot()
    runtime = MissionDeliberationRuntime(
        registry=_registry(),
        policy=_SequencePolicy([
            MissionDeliberationDecision.propose(_planning_result()),
        ]),
    )
    context = MissionPlannerContext(
        available_robots=_registry().enabled_entries(),
        state_snapshot={**snapshot.to_dict(), "snapshot_id": "wrong-snapshot"},
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=snapshot,
        planner_context=context,
    )

    assert result.status == "blocked"
    assert result.reason_code == "invalid_state_snapshot"
    assert "does not match" in result.validation_errors[0]


def test_runtime_builds_evidence_bound_plan_revision() -> None:
    fact = MissionEnvironmentFact(
        fact_id="route-blocked",
        kind="route_blocked",
        value="west-stair",
        source="execution_monitor",
        observed_at="2026-07-28T01:00:00+00:00",
        evidence_ids=("route-blocked-observation",),
        confidence=1.0,
        subject_id="west-stair",
    )
    snapshot = MissionStateSnapshotBuilder(
        registry=_registry()
    ).with_environment_facts(
        replace(
        _snapshot(),
        snapshot_id="mission-1:state:2",
        version=2,
        previous_snapshot_id="mission-1:state:1",
        ),
        (fact,),
        extra_evidence_ids=("route-blocked-observation",),
    )
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
        MissionDeliberationDecision.inspect(
            "environment_beliefs",
            subject_id="route_blocked",
        ),
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    runtime = MissionDeliberationRuntime(registry=_registry(), policy=policy)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
        plan_revision=2,
        supersedes_plan_id="mission-1:plan:1",
        invalidation_evidence_ids=("route-blocked-observation",),
    )

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "rejected",
        "observed",
        "accepted",
    ]
    assert "must inspect environment beliefs" in (
        policy.requests[1].validation_errors[0]
    )
    assert result.task_graph is not None
    assert result.task_graph.revision == 2
    assert result.task_graph.supersedes_plan_id == "mission-1:plan:1"
    assert result.task_graph.invalidation_evidence_ids == (
        "route-blocked-observation",
    )


def test_runtime_requires_inspection_of_unresolved_beliefs() -> None:
    fact = MissionEnvironmentFact(
        fact_id="thermal-victim-candidate",
        kind="victim_present",
        value=True,
        source="robot-a:thermal",
        observed_at="2026-07-28T01:00:00+00:00",
        evidence_ids=("thermal-frame-7",),
        confidence=0.6,
        subject_id="second-floor-west-room",
    )
    snapshot = MissionStateSnapshotBuilder(
        registry=_registry()
    ).with_environment_facts(
        _snapshot(),
        (fact,),
    )
    belief = snapshot.environment_beliefs[0]
    assert belief.status == "uncertain"
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
        MissionDeliberationDecision.inspect(
            "environment_beliefs",
            subject_id=belief.belief_id,
        ),
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    runtime = MissionDeliberationRuntime(registry=_registry(), policy=policy)

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
    )

    assert result.status == "proposed"
    assert [attempt.outcome for attempt in result.attempts] == [
        "rejected",
        "observed",
        "accepted",
    ]
    assert "must inspect unresolved environment beliefs" in (
        policy.requests[1].validation_errors[0]
    )
    assert not any(
        "must inspect unresolved environment beliefs" in err
        for err in policy.requests[2].validation_errors
    )


def test_runtime_rejects_revision_evidence_missing_from_snapshot() -> None:
    snapshot = replace(
        _snapshot(),
        snapshot_id="mission-1:state:2",
        version=2,
        previous_snapshot_id="mission-1:state:1",
    )
    policy = _SequencePolicy([
        MissionDeliberationDecision.propose(_planning_result()),
    ])
    runtime = MissionDeliberationRuntime(
        registry=_registry(),
        policy=policy,
        limits=MissionDeliberationLimits(max_iterations=1),
    )

    result = runtime.deliberate(
        mission_id="mission-1",
        command="去二楼搜索受困人员",
        state_snapshot=snapshot,
        planner_context=_context(snapshot),
        plan_revision=2,
        supersedes_plan_id="mission-1:plan:1",
        invalidation_evidence_ids=("unknown-observation",),
    )

    assert result.status == "blocked"
    assert "absent from its state snapshot" in result.validation_errors[0]
