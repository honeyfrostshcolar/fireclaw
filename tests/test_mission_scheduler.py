from types import SimpleNamespace

import pytest

from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_plan_revision import MissionPlanInvalidationPolicy
from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.mission_scheduler import MissionFailurePolicy, MissionScheduler, MissionSchedulerConfig
from fireclaw_core.mission.revision_dispatcher import (
    JsonlMissionDispatchStore,
    MissionDispatchCheckpoint,
    MissionNodeExecution,
    checkpoint_for_graph,
    execution_spec_hash,
)
from fireclaw_core.mission.task_graph import task_graph_from_mission_plan
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry


class FakeSubagentClient:
    def __init__(self):
        self.calls = []
        self.cancel_calls = []
        self.traces = {}
        self.presence_results = {}

    def submit_task(self, entry, **kwargs):
        self.calls.append((entry, kwargs))
        return {
            "status": "accepted",
            "task_id": f"task-{entry.robot_id}",
            "session_id": kwargs.get("session_id"),
            "robot_id": entry.robot_id,
        }

    def get_task_trace(self, entry, task_id):
        key = (entry.robot_id, task_id)
        if key in self.traces:
            return self.traces[key]
        return {
            "task_id": task_id,
            "robot_id": entry.robot_id,
            "status": "succeeded",
            "result": {"status": "succeeded", "message": "done"},
            "events": [{"type": "task.completed"}],
        }

    def cancel_task(self, entry, task_id, *, operator=None):
        self.cancel_calls.append((entry, task_id, operator))
        return {
            "status": "cancel_requested",
            "task_id": task_id,
            "robot_id": entry.robot_id,
        }

    def check_presence(self, entry):
        if entry.robot_id in self.presence_results:
            return self.presence_results[entry.robot_id]
        return {
            "robot_id": entry.robot_id,
            "online": True,
            "last_seen_at": "2026-06-08T00:00:00+00:00",
            "state": {},
        }


def test_direct_robot_task_cancellation_is_not_mission_success(tmp_path):
    class ChildCancelledClient(FakeSubagentClient):
        def get_task_trace(self, entry, task_id):
            return {
                'task_id': task_id, 'robot_id': entry.robot_id, 'status': 'cancelled',
                'queue_record': {'status': 'cancelled'},
                'result': {'status': 'cancelled', 'runtime_stopped': True,
                           'cancellation_acknowledged': True, 'resource_release_safe': True},
                'events': [{'type': 'action.cancelled'}, {'type': 'task.cancelled'}],
            }
    client = ChildCancelledClient()
    registry = RobotRegistry([RobotRegistryEntry(robot_id='r1', base_url='http://r1', capabilities=('navigation',))])
    mission = MissionAgent(registry=registry, subagent_client=client,
                           mission_registry=JsonlMissionRegistry(tmp_path / 'missions.jsonl'))
    plan = MissionPlan(intent='navigate', command='Visit the entrance', subtasks=[
        MissionSubtask(robot_id='r1', command='Visit the entrance', floor=1, capability_required='navigation')])
    output = MissionScheduler(mission_agent=mission,
        config=MissionSchedulerConfig(poll_interval_seconds=.001)).schedule(plan, mission_id='child-cancel')
    assert output['status'] == 'cancelled'


@pytest.mark.parametrize('event_type', ['transient_failure', 'progress_update', 'route_blocked'])
@pytest.mark.parametrize('terminal_status', ['failed', 'completed', None])
def test_execution_events_preserve_terminal_wait_or_plan_invalidation(
    tmp_path, event_type, terminal_status,
):
    class EventBeforeTerminalClient(FakeSubagentClient):
        def __init__(self):
            super().__init__()
            self.reads = 0

        def get_task_trace(self, entry, task_id):
            self.reads += 1
            status = terminal_status if self.reads >= 4 and terminal_status else 'running'
            return {
                'robot_id': entry.robot_id, 'task_id': task_id, 'status': status,
                'queue_record': {'status': status},
                'result': {'status': status},
                'invalidation_event': {
                    'event_id': 'early-runtime-event', 'mission_id': 'event-before-terminal',
                    'event_type': event_type, 'evidence_id': 'runtime-evidence',
                    'source_type': 'execution_monitor',
                    'observed_at': '2026-11-03T00:00:00+00:00',
                    'robot_id': entry.robot_id, 'task_id': task_id,
                },
            }

    client = EventBeforeTerminalClient()
    registry = RobotRegistry([RobotRegistryEntry(
        robot_id='r1', base_url='http://r1', capabilities=('navigation',),
    )])
    mission = MissionAgent(
        registry=registry, subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / 'missions.jsonl'),
    )
    mission.mission_plan_revision_coordinator = SimpleNamespace(
        invalidation_policy=MissionPlanInvalidationPolicy(),
    )
    mission.handle_execution_event = lambda event: {
        'status': {'transient_failure': 'retry_allowed', 'progress_update': 'retained',
                   'route_blocked': 'blocked'}[event.event_type],
    }
    plan = MissionPlan(intent='navigate', command='Visit the entrance', subtasks=[
        MissionSubtask(robot_id='r1', command='Visit the entrance', floor=1,
                       capability_required='navigation'),
        MissionSubtask(robot_id='r1', command='Report at the entrance', floor=1,
                       capability_required='navigation', execution_group=1),
    ])
    output = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=.001, group_timeout_seconds=.03,
            failure_policy=MissionFailurePolicy(on_failed='abort'),
        ),
    ).schedule(plan, mission_id='event-before-terminal')
    expected = {None: 'timed_out', 'failed': 'failed', 'completed': 'succeeded'}
    assert output['status'] == ('blocked' if event_type == 'route_blocked' else expected[terminal_status])
    if event_type == 'route_blocked':
        # Actual plan invalidation must still interrupt active siblings promptly.
        assert client.reads < 4
        assert len(client.calls) == 1
    else:
        assert client.reads >= 4
        assert len(client.calls) == (2 if terminal_status == 'completed' else 1)
    if event_type != 'route_blocked' and terminal_status == 'failed':
        assert output['failure_decisions'][0]['decision'] == 'abort'


class WaitingThenCompletedSubagentClient(FakeSubagentClient):
    def __init__(self):
        super().__init__()
        self.trace_reads = 0

    def get_task_trace(self, entry, task_id):
        self.trace_reads += 1
        if self.trace_reads == 1:
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "awaiting_confirmation",
                "queue_record": {"status": "awaiting_confirmation"},
                "result": {"status": "awaiting_confirmation"},
                "events": [{"type": "authorization.requested"}],
            }
        return {
            "task_id": task_id,
            "robot_id": entry.robot_id,
            "status": "completed",
            "queue_record": {"status": "completed"},
            "result": {"status": "completed", "message": "done"},
            "events": [{"type": "task.completed"}],
        }


class ConfirmRequiredSubagentClient(FakeSubagentClient):
    def __init__(self):
        super().__init__()
        self.confirmed = False
        self.confirm_calls = []

    def get_task_trace(self, entry, task_id):
        if not self.confirmed:
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "awaiting_confirmation",
                "queue_record": {"status": "awaiting_confirmation"},
                "result": {"status": "awaiting_confirmation"},
                "events": [{"type": "authorization.requested"}],
            }
        return {
            "task_id": task_id,
            "robot_id": entry.robot_id,
            "status": "completed",
            "queue_record": {"status": "completed"},
            "result": {"status": "completed", "message": "done"},
            "events": [{"type": "task.completed"}],
        }

    def confirm_task(self, entry, task_id, *, session_id):
        self.confirm_calls.append((entry.robot_id, task_id, session_id))
        self.confirmed = True
        return {
            "status": "accepted",
            "robot_id": entry.robot_id,
            "task_id": task_id,
            "session_id": session_id,
        }


class _CancellationRunControl:
    def __init__(self) -> None:
        self.cancel_requested = False

    def wait_until_resumed(self) -> bool:
        return True

    def is_cancel_requested(self) -> bool:
        return self.cancel_requested


class CancellationSettlingSubagentClient(FakeSubagentClient):
    def __init__(
        self,
        control: _CancellationRunControl,
        *,
        terminal_after_reads: int | None,
    ) -> None:
        super().__init__()
        self.control = control
        self.terminal_after_reads = terminal_after_reads
        self.trace_reads = 0

    def get_task_trace(self, entry, task_id):
        self.trace_reads += 1
        if self.trace_reads == 1:
            self.control.cancel_requested = True
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "running",
                "queue_record": {"status": "running"},
                "result": {"status": "running"},
                "events": [{"type": "action.started"}],
            }
        if (
            self.terminal_after_reads is not None
            and self.trace_reads >= self.terminal_after_reads
        ):
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "cancelled",
                "queue_record": {"status": "cancelled"},
                "result": {
                    "status": "cancelled",
                    "cancellation_acknowledged": True,
                    "runtime_stopped": True,
                },
                "events": [
                    {"type": "action.cancelled"},
                    {"type": "task.cancelled"},
                ],
            }
        return {
            "task_id": task_id,
            "robot_id": entry.robot_id,
            "status": "cancel_requested",
            "queue_record": {"status": "cancel_requested"},
            "result": {"status": "cancel_requested"},
            "events": [{"type": "task.cancel_requested"}],
        }


def test_failure_policy_defaults():
    policy = MissionFailurePolicy()
    assert policy.on_failed == "reassign"
    assert policy.on_denied == "abort"
    assert policy.on_lost == "abort"
    assert policy.on_block == "escalate"
    assert policy.on_escalated == "escalate"
    assert policy.on_timed_out == "abort"
    assert policy.max_retries == 1
    assert policy.max_reassigns == 1


def test_scheduler_config_has_bounded_revision_cancellation_wait():
    config = MissionSchedulerConfig()
    assert config.revision_cancel_timeout_seconds == 5.0
    assert config.operator_cancel_settle_timeout_seconds == 5.0


def _schedule_one_navigation_with_cancellation(
    tmp_path,
    *,
    terminal_after_reads: int | None,
    settle_timeout_seconds: float,
):
    control = _CancellationRunControl()
    client = CancellationSettlingSubagentClient(
        control,
        terminal_after_reads=terminal_after_reads,
    )
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("navigation",),
        )
    ])
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.001,
            group_timeout_seconds=1.0,
            operator_cancel_settle_timeout_seconds=settle_timeout_seconds,
        ),
    )
    plan = MissionPlan(
        intent="navigate",
        command="导航到入口",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="导航到入口",
                floor=1,
                capability_required="navigation",
                execution_group=0,
            )
        ],
    )
    result = scheduler.schedule(
        plan,
        mission_id="mission-cancel-settle",
        run_control=control,
    )
    return result, mission_registry, client


def test_operator_cancel_waits_for_confirmed_robot_terminal(tmp_path):
    result, mission_registry, client = (
        _schedule_one_navigation_with_cancellation(
            tmp_path,
            terminal_after_reads=4,
            settle_timeout_seconds=0.2,
        )
    )

    assert client.trace_reads >= 4
    assert result["status"] == "cancelled"
    terminal = result["group_results"][0]["terminal_states"][-1]
    assert terminal["status"] == "cancelled"
    assert terminal["result"]["cancellation_acknowledged"] is True
    assert terminal["result"]["runtime_stopped"] is True
    trace = mission_registry.mission_trace("mission-cancel-settle")
    assert trace["status"] == "cancelled"
    assert trace["subtasks"][0]["status"] == "cancelled"


def test_operator_cancel_without_terminal_acknowledgement_becomes_lost(
    tmp_path,
):
    result, mission_registry, client = (
        _schedule_one_navigation_with_cancellation(
            tmp_path,
            terminal_after_reads=None,
            settle_timeout_seconds=0.02,
        )
    )

    assert client.trace_reads >= 2
    assert result["status"] == "lost"
    terminal = result["group_results"][0]["terminal_states"][-1]
    assert terminal["status"] == "lost"
    assert terminal["error"] == (
        "Robot task did not confirm a terminal state after operator "
        "cancellation."
    )
    assert terminal["result"]["status"] == "lost"
    assert terminal["result"]["cancellation_acknowledged"] is False
    assert terminal["result"]["runtime_stopped"] is False
    assert terminal["result"]["resource_release_safe"] is False
    assert terminal["result"]["last_observed_status"] == "cancel_requested"
    trace = mission_registry.mission_trace("mission-cancel-settle")
    assert trace["status"] == "failed"
    assert trace["subtasks"][0]["status"] == "lost"


def test_failure_policy_decision_for():
    policy = MissionFailurePolicy(
        on_failed="retry",
        on_denied="abort",
        on_lost="skip",
        on_block="escalate",
        on_timed_out="retry",
    )
    assert policy.decision_for("failed") == "retry"
    assert policy.decision_for("denied") == "abort"
    assert policy.decision_for("lost") == "skip"
    assert policy.decision_for("block") == "escalate"
    assert policy.decision_for("blocked") == "escalate"
    assert policy.decision_for("escalated") == "escalate"
    assert policy.decision_for("timed_out") == "retry"
    assert policy.decision_for("succeeded") == "abort"  # unknown → abort


def test_scheduler_preserves_robot_timeout_without_blind_retry(tmp_path):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("navigation",),
        ),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "timed_out",
        "result": {
            "status": "timed_out",
            "cancellation_reason": "deadline_exceeded",
            "cancellation_acknowledged": True,
            "runtime_stopped": True,
            "resource_release_safe": True,
        },
        "events": [
            {"type": "action.timed_out"},
            {"type": "task.timed_out"},
        ],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="navigate",
        command="导航到入口",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="导航到入口",
                floor=1,
                capability_required="navigation",
                execution_group=0,
            ),
        ],
    )

    result = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(poll_interval_seconds=0.001),
    ).schedule(plan, mission_id="mission-timeout")

    assert result["status"] == "timed_out"
    assert len(client.calls) == 1
    assert result["failure_decisions"] == [
        {
            "robot_id": "r1",
            "task_id": "task-r1",
            "status": "timed_out",
            "decision": "abort",
        }
    ]
    terminal = result["group_results"][0]["terminal_states"][-1]
    assert terminal["status"] == "timed_out"
    trace = mission_registry.mission_trace("mission-timeout")
    assert trace["status"] == "failed"
    assert trace["subtasks"][0]["status"] == "timed_out"


def test_scheduler_submits_parallel_group(tmp_path):
    """Two robots in same execution_group both get submitted."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
        RobotRegistryEntry(robot_id="r2", base_url="http://r2:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼和三楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
            MissionSubtask(robot_id="r2", command="去3楼搜索受困人员", floor=3, capability_required="victim_search", execution_group=0),
        ],
    )
    scheduler = MissionScheduler(mission_agent=mission, config=MissionSchedulerConfig(poll_interval_seconds=0.01))

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "succeeded"
    assert len(result["group_results"]) == 1
    assert result["group_results"][0]["group_index"] == 0
    assert len(result["group_results"][0]["subtask_results"]) == 2
    assert len(client.calls) == 2


def test_scheduler_keeps_waiting_for_same_task_after_confirmation(tmp_path):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = WaitingThenCompletedSubagentClient()
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="去2楼搜索受困人员",
                floor=2,
                capability_required="victim_search",
                execution_group=0,
            ),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.001,
            group_timeout_seconds=1.0,
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "succeeded"
    assert len(client.calls) == 1
    assert client.trace_reads >= 2
    mission_record = mission_registry.get_mission("m1")
    assert mission_record is not None
    assert [subtask.task_id for subtask in mission_record.subtasks] == [
        "task-r1"
    ]
    assert mission_record.subtasks[0].status == "completed"


def test_confirmed_sealed_plan_relays_exact_robot_task_authorization(
    tmp_path,
):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("navigation",),
        ),
    ])
    client = ConfirmRequiredSubagentClient()
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / "missions.jsonl"),
    )
    plan = MissionPlan(
        intent="navigation",
        command="导航到坐标 (1.0, 2.0)",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="导航到坐标 (1.0, 2.0)",
                floor=None,
                capability_required="navigation",
                execution_group=0,
                target={
                    "frame_id": "map",
                    "pose": {"x": 1.0, "y": 2.0, "yaw": 0.0},
                },
            ),
        ],
    )

    result = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.001,
            group_timeout_seconds=1.0,
        ),
    ).schedule(
        plan,
        mission_id="mission-sealed",
        relay_confirmed_plan_authorizations=True,
    )

    assert result["status"] == "succeeded"
    assert client.confirm_calls == [
        ("r1", "task-r1", "mission-sealed")
    ]


def test_scheduler_sequential_groups(tmp_path):
    """One robot reused across two execution_groups. Group 1 starts after group 0 completes."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼和三楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
            MissionSubtask(robot_id="r1", command="去3楼搜索受困人员", floor=3, capability_required="victim_search", execution_group=1),
        ],
    )
    scheduler = MissionScheduler(mission_agent=mission, config=MissionSchedulerConfig(poll_interval_seconds=0.01))

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "succeeded"
    assert len(result["group_results"]) == 2
    assert result["group_results"][0]["group_index"] == 0
    assert result["group_results"][1]["group_index"] == 1
    assert len(client.calls) == 2


def test_scheduler_blocks_before_dispatch_when_checkpoint_fails(tmp_path):
    class FailingStore:
        def append(self, checkpoint):
            raise OSError("disk unavailable")

    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = FakeSubagentClient()
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / "missions.jsonl"),
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="去2楼搜索受困人员",
                floor=2,
                capability_required="victim_search",
            ),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        dispatch_store=FailingStore(),
    )

    result = scheduler.schedule(plan, mission_id="m1")

    assert result["status"] == "blocked"
    assert "checkpoint could not be persisted" in result["message"]
    assert client.calls == []


def test_restart_recovery_reconciles_active_task_and_dispatches_dependency(
    tmp_path,
):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
        RobotRegistryEntry(
            robot_id="r2",
            base_url="http://r2:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "existing-task")] = {
        "task_id": "existing-task",
        "robot_id": "r1",
        "status": "succeeded",
        "result": {"status": "succeeded"},
        "events": [{"type": "task.completed"}],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission_registry.create_mission(
        mission_id="m1",
        session_id="m1",
        command="search floors",
        created_at="2026-07-28T00:00:00+00:00",
    )
    mission_registry.record_subtask(
        mission_id="m1",
        robot_id="r1",
        task_id="existing-task",
        command="search floor 2",
        status="running",
        created_at="2026-07-28T00:00:01+00:00",
    )
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="search floors",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="search floor 2",
                floor=2,
                capability_required="victim_search",
                execution_group=0,
            ),
            MissionSubtask(
                robot_id="r2",
                command="search floor 3",
                floor=3,
                capability_required="victim_search",
                execution_group=1,
            ),
        ],
    )
    graph = task_graph_from_mission_plan(
        plan,
        mission_id="m1",
        plan_id="m1:plan:1",
        state_snapshot_id="m1:state:1",
    )
    store = JsonlMissionDispatchStore(tmp_path / "missions.dispatch.jsonl")
    store.append(checkpoint_for_graph(
        graph,
        (
            MissionNodeExecution(
                plan_id=graph.plan_id,
                node_id="task-1",
                robot_id="r1",
                task_id="existing-task",
                status="running",
                node_spec_hash=execution_spec_hash(graph.nodes[0]),
            ),
        ),
        memory_command_event_id="command-event",
        memory_plan_event_id="plan-event",
    ))
    scheduler = MissionScheduler(
        mission_agent=mission,
        dispatch_store=store,
        config=MissionSchedulerConfig(poll_interval_seconds=0.01),
    )

    results = scheduler.resume_pending_dispatches()

    assert results[0]["status"] == "succeeded"
    assert results[0]["recovered"] is True
    assert results[0]["resumed"] is True
    assert [call[0].robot_id for call in client.calls] == ["r2"]
    assert client.calls[0][1]["dedupe_key"] == "m1-m1:plan:1-task-2"
    latest = store.latest("m1")
    assert latest is not None
    assert latest.memory_command_event_id == "command-event"
    assert latest.memory_plan_event_id == "plan-event"
    assert mission.active_task_graph("m1") == graph


def test_restart_recovery_dispatches_pending_node_with_stable_dedupe_key(
    tmp_path,
):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = FakeSubagentClient()
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission_registry.create_mission(
        mission_id="m1",
        session_id="m1",
        command="search floor 2",
        created_at="2026-07-28T00:00:00+00:00",
    )
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="search floor 2",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="search floor 2",
                floor=2,
                capability_required="victim_search",
            ),
        ],
    )
    graph = task_graph_from_mission_plan(
        plan,
        mission_id="m1",
        plan_id="m1:plan:1",
        state_snapshot_id="m1:state:1",
    )
    store = JsonlMissionDispatchStore(tmp_path / "missions.dispatch.jsonl")
    store.append(checkpoint_for_graph(graph, ()))

    result = MissionScheduler(
        mission_agent=mission,
        dispatch_store=store,
        config=MissionSchedulerConfig(poll_interval_seconds=0.01),
    ).resume_pending_dispatches()[0]

    assert result["status"] == "succeeded"
    assert len(client.calls) == 1
    assert client.calls[0][1]["dedupe_key"] == "m1-m1:plan:1-task-1"


def test_restart_recovery_blocks_unknown_active_robot_task_state(tmp_path):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "existing-task")] = {
        "task_id": "existing-task",
        "robot_id": "r1",
        "status": "unknown",
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission_registry.create_mission(
        mission_id="m1",
        session_id="m1",
        command="search floor 2",
        created_at="2026-07-28T00:00:00+00:00",
    )
    mission_registry.record_subtask(
        mission_id="m1",
        robot_id="r1",
        task_id="existing-task",
        command="search floor 2",
        status="running",
        created_at="2026-07-28T00:00:01+00:00",
    )
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="search floor 2",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="search floor 2",
                floor=2,
                capability_required="victim_search",
            ),
        ],
    )
    graph = task_graph_from_mission_plan(
        plan,
        mission_id="m1",
        plan_id="m1:plan:1",
    )
    store = JsonlMissionDispatchStore(tmp_path / "missions.dispatch.jsonl")
    store.append(checkpoint_for_graph(
        graph,
        (
            MissionNodeExecution(
                plan_id=graph.plan_id,
                node_id="task-1",
                robot_id="r1",
                task_id="existing-task",
                status="running",
                node_spec_hash=execution_spec_hash(graph.nodes[0]),
            ),
        ),
    ))

    result = MissionScheduler(
        mission_agent=mission,
        dispatch_store=store,
    ).resume_pending_dispatches()[0]

    assert result["status"] == "blocked"
    assert "no authoritative runtime status" in result["message"]
    assert result["recovered"] is False
    assert client.calls == []


def test_restart_recovery_blocks_legacy_checkpoint_without_task_graph(
    tmp_path,
):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = FakeSubagentClient()
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission_registry.create_mission(
        mission_id="m1",
        session_id="m1",
        command="search floor 2",
        created_at="2026-07-28T00:00:00+00:00",
    )
    store = JsonlMissionDispatchStore(tmp_path / "missions.dispatch.jsonl")
    store.append(MissionDispatchCheckpoint(
        mission_id="m1",
        active_plan_id="m1:plan:1",
        revision=1,
        node_executions=(),
    ))
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )

    result = MissionScheduler(
        mission_agent=mission,
        dispatch_store=store,
    ).resume_pending_dispatches()[0]

    assert result["status"] == "blocked"
    assert "predates restart-safe task graph" in result["message"]
    assert client.calls == []


def test_restart_recovery_finishes_superseded_cancellation_before_dispatch(
    tmp_path,
):
    class CancellationRecoveryClient(FakeSubagentClient):
        def __init__(self):
            super().__init__()
            self.call_order = []

        def submit_task(self, entry, **kwargs):
            self.call_order.append(("submit", entry.robot_id))
            return super().submit_task(entry, **kwargs)

        def cancel_task(self, entry, task_id, *, operator=None):
            self.call_order.append(("cancel", entry.robot_id))
            self.traces[(entry.robot_id, task_id)] = {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "cancelled",
                "result": {"status": "cancelled"},
                "events": [{"type": "task.cancelled"}],
            }
            return super().cancel_task(
                entry,
                task_id,
                operator=operator,
            )

    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("victim_search",),
        ),
        RobotRegistryEntry(
            robot_id="r2",
            base_url="http://r2:8765",
            capabilities=("victim_search",),
        ),
    ])
    client = CancellationRecoveryClient()
    client.traces[("r1", "old-task")] = {
        "task_id": "old-task",
        "robot_id": "r1",
        "status": "running",
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission_registry.create_mission(
        mission_id="m1",
        session_id="m1",
        command="search floor 2",
        created_at="2026-07-28T00:00:00+00:00",
    )
    mission_registry.record_subtask(
        mission_id="m1",
        robot_id="r1",
        task_id="old-task",
        command="use blocked route",
        status="running",
        created_at="2026-07-28T00:00:01+00:00",
    )
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="search floor 2",
        subtasks=[
            MissionSubtask(
                robot_id="r2",
                command="use safe route",
                floor=2,
                capability_required="victim_search",
            ),
        ],
    )
    graph = task_graph_from_mission_plan(
        plan,
        mission_id="m1",
        plan_id="m1:plan:2",
        state_snapshot_id="m1:state:2",
        revision=2,
        supersedes_plan_id="m1:plan:1",
        invalidation_evidence_ids=("route-blocked-evidence",),
    )
    superseded = MissionNodeExecution(
        plan_id="m1:plan:1",
        node_id="task-1",
        robot_id="r1",
        task_id="old-task",
        status="running",
        node_spec_hash="old-spec",
    )
    store = JsonlMissionDispatchStore(tmp_path / "missions.dispatch.jsonl")
    store.append(checkpoint_for_graph(
        graph,
        (),
        fenced_task_ids=("old-task",),
        superseded_executions=(superseded,),
        invalidation_event_id="route-blocked-event",
    ))

    result = MissionScheduler(
        mission_agent=mission,
        dispatch_store=store,
        config=MissionSchedulerConfig(poll_interval_seconds=0.01),
    ).resume_pending_dispatches()[0]

    assert result["status"] == "succeeded"
    assert client.call_order == [("cancel", "r1"), ("submit", "r2")]
    assert result["recovery_cancellation_results"][0]["status"] == (
        "cancel_requested"
    )
    latest = store.latest("m1")
    assert latest is not None
    assert latest.superseded_executions == ()


def test_scheduler_reassigns_failed_subtask(tmp_path):
    """When on_failed='reassign', a failed subtask is reassigned to another capable robot."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
        RobotRegistryEntry(robot_id="r2", base_url="http://r2:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    # r1's first attempt fails
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "failed",
        "result": {"status": "failed", "message": "sensor malfunction"},
        "events": [{"type": "task.failed"}],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.01,
            failure_policy=MissionFailurePolicy(on_failed="reassign", max_reassigns=1),
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "succeeded"
    # r1 failed, then r2 was reassigned
    assert len(client.calls) == 2
    assert client.calls[0][0].robot_id == "r1"
    assert client.calls[1][0].robot_id == "r2"


def test_scheduler_aborts_failed_subtask_when_no_reassign_robot_exists(tmp_path):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="r1",
            base_url="http://r1:8765",
            capabilities=("patrol",),
        ),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "failed",
        "result": {
            "status": "failed",
            "raw_status": "aborted",
            "message": "move_base failed to find a valid plan",
        },
        "events": [{"type": "task.failed"}],
    }
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / "missions.jsonl"),
    )
    plan = MissionPlan(
        intent="navigate",
        command="导航到地图外目标",
        subtasks=[
            MissionSubtask(
                robot_id="r1",
                command="导航到坐标 (9.5, 9.5)",
                floor=1,
                capability_required="patrol",
                execution_group=0,
            ),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.01,
            failure_policy=MissionFailurePolicy(
                on_failed="reassign",
                max_reassigns=1,
            ),
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "failed"
    assert len(client.calls) == 1
    assert result["failure_decisions"] == [
        {
            "robot_id": "r1",
            "task_id": "task-r1",
            "status": "failed",
            "decision": "abort",
            "requested_decision": "reassign",
            "reason": "no_alternative_robot",
        }
    ]


def test_scheduler_escalates_legacy_denied_as_canonical_blocked(tmp_path):
    """Legacy denied is projected to blocked before failure policy handling."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "denied",
        "result": {"status": "denied", "message": "safety gate blocked"},
        "events": [{"type": "task.denied"}],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.01,
            failure_policy=MissionFailurePolicy(on_denied="abort"),
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "escalated"
    assert len(client.calls) == 1  # No retry/reassign for denied


def test_scheduler_escalates_on_block(tmp_path):
    """When on_block='escalate', subtask is marked escalated and mission continues."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "block",
        "result": {"status": "block", "message": "需要人工确认"},
        "events": [{"type": "task.blocked"}],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.01,
            failure_policy=MissionFailurePolicy(on_block="escalate"),
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    assert result["status"] == "escalated"
    assert any(d.get("decision") == "escalated" for d in result.get("failure_decisions", []))


def test_scheduler_retries_failed_subtask(tmp_path):
    """When on_failed='retry', a failed subtask is retried on the same robot."""
    registry = RobotRegistry([
        RobotRegistryEntry(robot_id="r1", base_url="http://r1:8765", capabilities=("victim_search",)),
    ])
    client = FakeSubagentClient()
    # r1's first attempt fails
    client.traces[("r1", "task-r1")] = {
        "task_id": "task-r1",
        "robot_id": "r1",
        "status": "failed",
        "result": {"status": "failed", "message": "transient error"},
        "events": [{"type": "task.failed"}],
    }
    mission_registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    mission = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=mission_registry,
    )
    plan = MissionPlan(
        intent="search",
        command="去二楼搜索",
        subtasks=[
            MissionSubtask(robot_id="r1", command="去2楼搜索受困人员", floor=2, capability_required="victim_search", execution_group=0),
        ],
    )
    scheduler = MissionScheduler(
        mission_agent=mission,
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.01,
            failure_policy=MissionFailurePolicy(on_failed="retry", max_retries=1),
        ),
    )

    result = scheduler.schedule(plan, mission_id="m1", session_id="m1")

    # After retry fails again (max_retries=1), it gets skipped
    assert result["status"] == "succeeded"
    assert len(client.calls) == 2  # Original + 1 retry
    assert any(d["decision"] == "skipped" and d["reason"] == "max_retries_exceeded"
               for d in result.get("failure_decisions", []))


def test_scheduler_relays_robot_progress_events():
    from fireclaw_core.mission.mission_run import MissionRunControl

    run_control = MissionRunControl()
    emitted = []
    run_control.set_event_sink(lambda et, p: emitted.append((et, p)))

    from unittest.mock import MagicMock
    mock_agent = MagicMock()
    mock_agent.registry = RobotRegistry([])
    mock_agent.mission_registry = None

    scheduler = MissionScheduler(
        mission_agent=mock_agent,
        registry=RobotRegistry([]),
    )
    seen_ids = set()

    observed = [
        {
            "robot_id": "gazebo_turtlebot3",
            "task_id": "task-1",
            "robot_trace": {
                "events": [
                    {
                        "event_id": "evt-1",
                        "type": "skill.started",
                        "payload": {"operator_message": "正在前往目标点 (0, 0)", "skill_name": "navigate_to_point"},
                    },
                    {
                        "event_id": "evt-2",
                        "type": "robot_agent.decision",
                        "payload": {"iteration": 2, "tool_name": "move_base_clear_costmaps", "operation": "execute_tool"},
                    },
                    {
                        "event_id": "evt-3",
                        "type": "robot_agent.decision",
                        "payload": {"iteration": 3, "tool_name": "navigation_diagnostics", "operation": "execute_tool"},
                    },
                    {
                        "event_id": "evt-4",
                        "type": "robot_agent.observation",
                        "payload": {"iteration": 3, "status": "failed", "tool_name": "navigate_to_point", "reason_code": "move_base_aborted"},
                    },
                ]
            },
        }
    ]

    scheduler._relay_robot_progress_events(
        mission_id="m-test",
        observed=observed,
        seen_event_ids=seen_ids,
        run_control=run_control,
    )

    assert len(emitted) == 4
    assert emitted[0][0] == "action.feedback"
    assert emitted[0][1]["message"] == "正在前往目标点 (0, 0)"
    assert emitted[1][1]["message"] == "自主决策调用 move_base_clear_costmaps 清理代价地图"
    assert emitted[1][1]["robot_agent_iteration"] == 2
    assert emitted[2][1]["message"] == "自主决策调用 navigation_diagnostics 进行系统自检"
    assert emitted[2][1]["robot_agent_iteration"] == 3
    assert emitted[3][1]["message"] == "导航尝试未成功（move_base 找不到可行路径），等待任务策略判定"
    assert emitted[3][1]["robot_agent_iteration"] == 3

    # Subsequent poll with same events should NOT emit duplicates
    scheduler._relay_robot_progress_events(
        mission_id="m-test",
        observed=observed,
        seen_event_ids=seen_ids,
        run_control=run_control,
    )
    assert len(emitted) == 4  # Still 4

    # Distinct event ids remain distinct even when the operator message repeats.
    observed[0]["robot_trace"]["events"].append({
        "event_id": "evt-5",
        "type": "skill.started",
        "payload": {
            "operator_message": "正在前往目标点 (0, 0)",
            "skill_name": "navigate_to_point",
        },
    })
    scheduler._relay_robot_progress_events(
        mission_id="m-test",
        observed=observed,
        seen_event_ids=seen_ids,
        run_control=run_control,
    )
    assert len(emitted) == 5


def test_task_terminal_projects_bounded_safe_policy_error():
    from fireclaw_core.mission.mission_scheduler import _task_terminal_trace_payload

    payload = _task_terminal_trace_payload({
        "status": "failed", "message": "任务执行失败。",
        "result": {"error": {
            "code": "provider_api_error", "http_status": 429,
            "message": "Rate limit sk-or-v1-dummy-secret-for-test " + "x" * 5000,
            "stage": "decision", "iteration": 1, "model": "fake-model",
            "causes": [{"frames": ["internal stack"]}],
            "request": {"sensitive": "not-for-operator"},
        }},
    })
    assert payload["error"]["code"] == "provider_api_error"
    assert payload["error"]["http_status"] == 429
    assert payload["error"]["stage"] == "decision"
    assert len(payload["error"]["message"]) <= 1000
    assert "dummy-secret-for-test" not in payload["error"]["message"]
    assert "causes" not in payload["error"]
    assert "request" not in payload["error"]


def test_scheduler_relays_bounded_success_and_task_terminal_evidence():
    from fireclaw_core.mission.mission_run import MissionRunControl
    from unittest.mock import MagicMock

    run_control = MissionRunControl()
    emitted = []
    run_control.set_event_sink(
        lambda event_type, payload: emitted.append((event_type, payload))
    )
    mock_agent = MagicMock()
    mock_agent.registry = RobotRegistry([])
    mock_agent.mission_registry = None
    scheduler = MissionScheduler(
        mission_agent=mock_agent,
        registry=RobotRegistry([]),
    )
    subtask = MissionSubtask(
        robot_id="gazebo_turtlebot3",
        command="前往第二个巡检点",
        floor=None,
        capability_required="patrol",
        execution_group=1,
    )
    attempt = scheduler._submitted_attempt(
        result={"task_id": "task-success"},
        logical_subtask_key="1:0",
        subtask=subtask,
        node_id="patrol-2",
        plan_id="mission-success:plan:1",
        plan_step_index=2,
        plan_step_total=4,
    )
    assert attempt is not None

    output = {
        "status": "succeeded",
        "elapsed_seconds": 25.3,
        "goal_reached": True,
        "goal_state": 3,
        "goal_state_name": "succeeded",
        "pose": {
            "frame_id": "map",
            "x": 1.513906,
            "y": -1.554588,
            "yaw": -0.068,
        },
        "large_runtime_snapshot": {"ignored": ["x"] * 100},
    }
    step = {
        "skill_name": "navigate_to_point",
        "status": "succeeded",
        "attempt_count": 1,
        "inputs": {"frame_id": "map", "x": 1.48, "y": -1.58},
        "output": output,
    }
    scheduler._relay_robot_progress_events(
        mission_id="mission-success",
        observed=[{
            "robot_id": "gazebo_turtlebot3",
            "task_id": "task-success",
            "robot_trace": {
                "events": [
                    {
                        "event_id": "skill-success-1",
                        "timestamp": "2026-08-26T10:00:25+00:00",
                        "type": "skill.succeeded",
                        "payload": step,
                    },
                    {
                        "event_id": "task-completed-1",
                        "timestamp": "2026-08-26T10:00:25.1+00:00",
                        "type": "task.completed",
                        "payload": {
                            "status": "completed",
                            "raw_status": "succeeded",
                            "message": "任务已完成。",
                            "terminal_outcome": {
                                "status": "completed",
                                "successful": True,
                            },
                            "result": {
                                "status": "succeeded",
                                "execution": {
                                    "status": "succeeded",
                                    "steps": [step],
                                },
                                "memory_snapshot": {"ignored": ["y"] * 100},
                            },
                        },
                    },
                ],
            },
        }],
        seen_event_ids=set(),
        run_control=run_control,
        attempts=[attempt],
    )

    assert [event_type for event_type, _ in emitted] == [
        "skill.succeeded",
        "task.completed",
    ]
    skill_payload = emitted[0][1]
    assert skill_payload["target_pose"] == {
        "frame_id": "map",
        "x": 1.48,
        "y": -1.58,
    }
    assert skill_payload["final_pose"]["x"] == 1.513906
    assert skill_payload["elapsed_seconds"] == 25.3
    assert skill_payload["source_event_type"] == "skill.succeeded"
    assert skill_payload["plan_step_index"] == 2
    assert "output" not in skill_payload
    assert "large_runtime_snapshot" not in skill_payload

    terminal_payload = emitted[1][1]
    assert terminal_payload["status"] == "completed"
    assert terminal_payload["skill_name"] == "navigate_to_point"
    assert terminal_payload["final_pose"]["y"] == -1.554588
    assert terminal_payload["source_event_type"] == "task.completed"
    assert "result" not in terminal_payload
    assert "memory_snapshot" not in terminal_payload


def test_scheduler_relays_ros_logs_with_sealed_plan_step_context():
    from fireclaw_core.mission.mission_run import MissionRunControl
    from unittest.mock import MagicMock

    run_control = MissionRunControl()
    emitted = []
    run_control.set_event_sink(lambda event_type, payload: emitted.append(
        (event_type, payload)
    ))
    mock_agent = MagicMock()
    mock_agent.registry = RobotRegistry([])
    mock_agent.mission_registry = None
    scheduler = MissionScheduler(
        mission_agent=mock_agent,
        registry=RobotRegistry([]),
    )
    subtask = MissionSubtask(
        robot_id="gazebo_turtlebot3",
        command="前往第二个巡检点 (1.0, 0.0)",
        floor=None,
        capability_required="patrol",
        execution_group=1,
    )
    attempt = scheduler._submitted_attempt(
        result={"task_id": "task-2"},
        logical_subtask_key="1:0",
        subtask=subtask,
        node_id="task-2",
        plan_id="mission-1:plan:1",
        plan_step_index=2,
        plan_step_total=4,
    )
    assert attempt is not None

    scheduler._relay_robot_progress_events(
        mission_id="mission-1",
        observed=[{
            "robot_id": "gazebo_turtlebot3",
            "task_id": "task-2",
            "robot_trace": {
                "events": [{
                    "event_id": "evt-ros-1",
                    "type": "ros.log",
                    "payload": {
                        "severity": "WARN",
                        "node": "/move_base",
                        "message": "Rotate recovery behavior started.",
                    },
                }],
            },
        }],
        seen_event_ids=set(),
        run_control=run_control,
        attempts=[attempt],
    )

    assert len(emitted) == 1
    event_type, payload = emitted[0]
    assert event_type == "ros.log"
    assert payload["plan_step_index"] == 2
    assert payload["plan_step_total"] == 4
    assert payload["plan_step_command"] == "前往第二个巡检点 (1.0, 0.0)"
    assert payload["task_id"] == "task-2"
    assert payload["message"] == "Rotate recovery behavior started."


def test_scheduler_relays_authorization_and_resume_trace_events_with_source_timing():
    from fireclaw_core.mission.mission_run import MissionRunControl
    from unittest.mock import MagicMock

    run_control = MissionRunControl()
    emitted = []
    run_control.set_event_sink(lambda event_type, payload: emitted.append(
        (event_type, payload)
    ))
    mock_agent = MagicMock()
    mock_agent.registry = RobotRegistry([])
    mock_agent.mission_registry = None
    scheduler = MissionScheduler(
        mission_agent=mock_agent,
        registry=RobotRegistry([]),
    )

    scheduler._relay_robot_progress_events(
        mission_id="mission-auth",
        observed=[{
            "robot_id": "robot-1",
            "task_id": "task-auth-1",
            "robot_trace": {
                "events": [
                    {
                        "event_id": "auth-event-1",
                        "timestamp": "2026-08-26T10:00:00+00:00",
                        "type": "authorization.requested",
                        "payload": {
                            "authorization": {
                                "request_id": "auth-request-1",
                            },
                        },
                    },
                    {
                        "event_id": "resume-event-1",
                        "timestamp": "2026-08-26T10:00:11+00:00",
                        "type": "task.authorized_plan_resumed",
                        "payload": {
                            "operation_id": "operation-1",
                            "snapshot_reused": True,
                            "robot_agent_reinvoked": False,
                            "llm_reinvoked": False,
                        },
                    },
                ],
            },
        }],
        seen_event_ids=set(),
        run_control=run_control,
    )

    assert [event_type for event_type, _ in emitted] == [
        "authorization.requested",
        "task.authorized_plan_resumed",
    ]
    auth_payload = emitted[0][1]
    assert auth_payload["source_event_type"] == "authorization.requested"
    assert auth_payload["source_timestamp"] == "2026-08-26T10:00:00+00:00"
    assert auth_payload["mission_id"] == "mission-auth"
    assert auth_payload["task_id"] == "task-auth-1"
    resume_payload = emitted[1][1]
    assert resume_payload["snapshot_reused"] is True
    assert resume_payload["robot_agent_reinvoked"] is False
    assert resume_payload["llm_reinvoked"] is False
    assert resume_payload["source_timestamp"] == "2026-08-26T10:00:11+00:00"
