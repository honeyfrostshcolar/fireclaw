"""Prepared parallel Robot tasks must be released together despite model latency."""

from threading import Barrier, Lock

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.mission_scheduler import (
    MissionScheduler,
    MissionSchedulerConfig,
)


class PreparedRobots:
    def __init__(self):
        self.reads = {"r1": 0, "r2": 0}
        self.ready = {"r1": False, "r2": False}
        self.confirmed = set()
        self.confirm_calls = []
        self.lock = Lock()
        self.release = Barrier(2)

    def submit_task(self, entry, **kwargs):
        return {"status": "accepted", "task_id": f"task-{entry.robot_id}"}

    def get_task_trace(self, entry, task_id):
        robot_id = entry.robot_id
        self.reads[robot_id] += 1
        # r2 finishes preparing while r1 is still in its local planning loop.
        self.ready[robot_id] = robot_id == "r2" or self.reads[robot_id] >= 3
        if robot_id in self.confirmed:
            status = "completed"
        else:
            status = "awaiting_confirmation" if self.ready[robot_id] else "running"
        return {
            "task_id": task_id,
            "robot_id": robot_id,
            "status": status,
            "queue_record": {"status": status},
            "result": {"status": status},
            "events": [],
        }

    def confirm_task(self, entry, task_id, *, session_id):
        assert all(self.ready.values()), "A robot moved before its peer finished preparing"
        self.release.wait(timeout=1.0)
        with self.lock:
            self.confirm_calls.append((entry.robot_id, task_id, session_id))
            self.confirmed.add(entry.robot_id)
        return {"status": "accepted"}


def make_scheduler(client, tmp_path=None):
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id=robot_id,
            base_url=f"http://{robot_id}:8765",
            capabilities=("navigation",),
        )
        for robot_id in ("r1", "r2")
    ])
    return MissionScheduler(
        mission_agent=MissionAgent(
            registry=registry,
            subagent_client=client,
            mission_registry=(
                JsonlMissionRegistry(tmp_path / "missions.jsonl")
                if tmp_path is not None else None
            ),
        ),
        config=MissionSchedulerConfig(
            poll_interval_seconds=0.001,
            group_timeout_seconds=2.0,
        ),
    )


def pending(robot_id, status="awaiting_confirmation"):
    return {"robot_id": robot_id, "task_id": f"task-{robot_id}", "status": status}


def relay(scheduler, observed, *, terminal=None, last=None, keys=None, **kwargs):
    terminal = set() if terminal is None else terminal
    last = {} if last is None else last
    scheduler._relay_confirmed_plan_authorizations(
        mission_id="mission-parallel",
        observed=observed,
        execution_keys=keys or {("r1", "task-r1"), ("r2", "task-r2")},
        terminal_relays=terminal,
        last_attempts=last,
        **kwargs,
    )
    return terminal, last


class RecordingConfirmations:
    def __init__(self):
        self.calls = []

    def confirm_task(self, entry, task_id, *, session_id):
        self.calls.append((entry.robot_id, task_id, session_id))
        return {"status": "accepted"}


def test_asymmetric_robot_preparation_releases_both_exact_tasks_concurrently(tmp_path):
    client = PreparedRobots()
    scheduler = make_scheduler(client, tmp_path)
    plan = MissionPlan(
        intent="navigation",
        command="Navigate both robots in parallel",
        subtasks=[
            MissionSubtask(
                robot_id=robot_id,
                command="Navigate to the assigned point",
                floor=None,
                capability_required="navigation",
                execution_group=0,
                target={"frame_id": "map", "pose": {"x": 1.0, "y": y, "yaw": 0.0}},
            )
            for robot_id, y in (("r1", -1.0), ("r2", 1.0))
        ],
    )

    result = scheduler.schedule(
        plan,
        mission_id="mission-parallel",
        relay_confirmed_plan_authorizations=True,
    )

    assert result["status"] == "succeeded"
    assert sorted(client.confirm_calls) == [
        ("r1", "task-r1", "mission-parallel"),
        ("r2", "task-r2", "mission-parallel"),
    ]


@pytest.mark.parametrize("peer", [None, "accepted", "running", "cancel_requested"])
def test_ready_robot_waits_for_missing_or_unprepared_peer(peer):
    client = RecordingConfirmations()
    observed = [pending("r2")]
    if peer is not None:
        observed.append(pending("r1", peer))

    terminal, last = relay(make_scheduler(client), observed)

    assert client.calls == []
    assert terminal == set()
    assert last == {}


def test_transient_error_retries_without_waiting_for_already_released_peer(monkeypatch):
    class BusyOnce(RecordingConfirmations):
        def confirm_task(self, entry, task_id, *, session_id):
            result = super().confirm_task(entry, task_id, session_id=session_id)
            if entry.robot_id == "r1" and len([c for c in self.calls if c[0] == "r1"]) == 1:
                return {"status": "busy"}
            return result

    tick = [100.0]
    monkeypatch.setattr("fireclaw_core.mission.mission_scheduler.time.monotonic", lambda: tick[0])
    client = BusyOnce()
    scheduler = make_scheduler(client)
    terminal, last = relay(scheduler, [pending("r1"), pending("r2")])
    assert terminal == {("r2", "task-r2")}

    relay(scheduler, [pending("r1"), pending("r2", "running")], terminal=terminal, last=last)
    assert len(client.calls) == 2
    tick[0] += 1.01
    relay(scheduler, [pending("r1"), pending("r2", "running")], terminal=terminal, last=last)

    assert sorted(c[0] for c in client.calls) == ["r1", "r1", "r2"]
    assert terminal == {("r1", "task-r1"), ("r2", "task-r2")}


@pytest.mark.parametrize("status", ["completed", "failed", "escalated", "cancelled"])
def test_terminal_peer_keeps_its_outcome_without_holding_independent_ready_task(status):
    client = RecordingConfirmations()

    relay(make_scheduler(client), [pending("r1", status), pending("r2")])

    assert client.calls == [("r2", "task-r2", "mission-parallel")]


def test_confirmation_transport_failure_does_not_drop_peer_or_consume_failed_relay():
    class Unreachable(RecordingConfirmations):
        def confirm_task(self, entry, task_id, *, session_id):
            if entry.robot_id == "r1":
                raise OSError("unreachable")
            return super().confirm_task(entry, task_id, session_id=session_id)

    client = Unreachable()
    terminal, last = relay(make_scheduler(client), [pending("r1"), pending("r2")])

    assert client.calls == [("r2", "task-r2", "mission-parallel")]
    assert terminal == {("r2", "task-r2")}
    assert set(last) == {("r1", "task-r1"), ("r2", "task-r2")}


def test_cancellation_prevents_releasing_prepared_tasks():
    class Cancelled:
        def is_cancel_requested(self):
            return True

    client = RecordingConfirmations()
    terminal, last = relay(
        make_scheduler(client),
        [pending("r1"), pending("r2")],
        run_control=Cancelled(),
    )

    assert client.calls == []
    assert terminal == set()
    assert last == {}


def test_cancellation_after_group_admission_is_checked_before_sending_approval():
    class CancelsBeforeSend:
        def __init__(self):
            self.checks = 0

        def is_cancel_requested(self):
            self.checks += 1
            return self.checks > 1

    client = RecordingConfirmations()
    terminal, _ = relay(
        make_scheduler(client),
        [pending("r1"), pending("r2")],
        run_control=CancelsBeforeSend(),
    )

    assert client.calls == []
    assert terminal == set()


def test_repeated_trace_rows_do_not_send_duplicate_action_approvals():
    client = RecordingConfirmations()

    terminal, _ = relay(
        make_scheduler(client),
        [pending("r1"), pending("r2"), pending("r2")],
    )

    assert sorted(client.calls) == [
        ("r1", "task-r1", "mission-parallel"),
        ("r2", "task-r2", "mission-parallel"),
    ]
    assert terminal == {("r1", "task-r1"), ("r2", "task-r2")}
