"""Tests for P0-A robot pose synchronization into embodied body_state memory."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fireclaw_core.agent.agent import FireClawAgent
from fireclaw_core.agent.robot import DryRunRobotAdapter, RobotState
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
)
from fireclaw_core.memory.memory import JsonlMemoryStore
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
)
from fireclaw_core.memory.robot_memory import RobotMemoryRecorder
from fireclaw_core.planner.planner import Plan, PlanStep, PlanningResult
from fireclaw_core.task.task_contract import StructuredRobotTask


EXTENSIONS = str(Path(__file__).resolve().parents[1] / "extensions")


def test_record_snapshot_persists_valid_robot_pose_into_body_state_and_ignores_invalid(tmp_path):
    store = EmbodiedMemoryStore(
        tmp_path / "embodied.jsonl",
        index_path=tmp_path / "embodied.sqlite3",
    )
    recorder = RobotMemoryRecorder(
        robot_producer=EmbodiedMemoryProducer(
            store, producer_type="robot_adapter", producer_id="r1:robot"
        ),
        sensor_producer=EmbodiedMemoryProducer(
            store, producer_type="sensor_adapter", producer_id="r1:sensor"
        ),
        runtime_mode="simulation",
    )
    state = RobotState(
        robot_id="robot-1",
        mode="simulator",
        dry_run=True,
        online=True,
        battery_percent=95.0,
        current_floor=1,
        available_sensors=["lidar"],
        supports_real_execution=False,
        pose={"frame_id": "map", "x": 1.25, "y": -0.75, "yaw": 0.5},
    )
    snap = recorder.record_snapshot(
        mission_id="m-pose",
        robot_state=state,
        environment_state=None,
        subtask_id="t-1",
    )
    assert snap.body_state_event_id is not None
    events = store.list_events(mission_id="m-pose", event_type="body_state")
    assert len(events) == 1
    body_event = events[0]
    assert body_event.pose is not None
    assert body_event.pose.frame_id == "map"
    assert body_event.pose.x == 1.25 and body_event.pose.y == -0.75
    assert body_event.payload["pose"]["yaw"] == 0.5

    facade = MissionMemoryFacade(store=store, runtime_mode="simulation")
    status = facade.get_robot_status(
        MemoryAccessContext(
            mission_id="m-pose",
            runtime_mode="simulation",
            requester_id="operator",
            scopes=frozenset({"state.read", "memory.restricted.read"}),
        ),
        robot_id="robot-1",
    )
    assert status["robots"][0]["latest_body_state"]["pose"]["x"] == 1.25
    assert status["robots"][0]["latest_body_state"]["payload"]["pose"]["yaw"] == 0.5

    bad_state = replace(state, pose={"frame_id": "", "x": float("nan"), "y": 1.0})
    bad_snap = recorder.record_snapshot(
        mission_id="m-bad",
        robot_state=bad_state,
        environment_state=None,
    )
    assert bad_snap.body_state_event_id is not None
    bad_events = store.list_events(mission_id="m-bad", event_type="body_state")
    assert bad_events[0].pose is None
    assert "pose" not in bad_events[0].payload


def test_execute_deliberated_step_records_post_execution_robot_pose(tmp_path):
    class MovingRobotAdapter(DryRunRobotAdapter):
        def __init__(self, robot_id: str) -> None:
            super().__init__(robot_id=robot_id)
            self.pose_seq = [
                {"frame_id": "map", "x": -2.0, "y": -0.5, "yaw": 0.0},
                {"frame_id": "map", "x": 1.5, "y": 2.0, "yaw": 1.2},
            ]
            self._idx = 0

        def get_robot_state(self) -> RobotState:
            pose = self.pose_seq[min(self._idx, len(self.pose_seq) - 1)]
            self._idx += 1
            return replace(super().get_robot_state(), pose=dict(pose))

    store = EmbodiedMemoryStore(
        tmp_path / "embodied.jsonl",
        index_path=tmp_path / "embodied.sqlite3",
    )
    recorder = RobotMemoryRecorder(
        robot_producer=EmbodiedMemoryProducer(
            store, producer_type="robot_adapter", producer_id="r1:robot"
        ),
        sensor_producer=EmbodiedMemoryProducer(
            store, producer_type="sensor_adapter", producer_id="r1:sensor"
        ),
        runtime_mode="simulation",
    )
    agent = FireClawAgent(
        robot=MovingRobotAdapter("robot-1"),
        memory=JsonlMemoryStore(tmp_path / "memory.jsonl"),
        dry_run=True,
        session_id="m-step",
        task_id="t-step",
        robot_memory_recorder=recorder,
        extension_paths=(EXTENSIONS,),
        plugin_services={"adapter": "dry-run"},
    )
    task = StructuredRobotTask(
        task_id="t-step",
        mission_id="m-step",
        robot_id="robot-1",
        task_type="navigate",
        target={"frame_id": "map", "pose": {"x": 1.5, "y": 2.0, "yaw": 1.2}},
        required_skills=["navigate_to_point"],
        command="前往目标点",
    )
    planning = PlanningResult(
        status="planned",
        message="ok",
        intent="navigate",
        target_pose={"frame_id": "map", "x": 1.5, "y": 2.0, "yaw": 1.2},
        plan=Plan(
            intent="navigate",
            steps=[
                PlanStep(
                    "navigate_to_point",
                    {"x": 1.5, "y": 2.0, "yaw": 1.2, "frame_id": "map"},
                )
            ],
        ),
    )
    step = agent.execute_deliberated_step(
        command="前往目标点",
        planning_result=planning,
        structured_task=task,
        operation_id="op-1",
    )
    assert step.payload["memory_snapshot"]["post_evidence_event_ids"]
    body_events = store.list_events(mission_id="m-step", event_type="body_state")
    assert len(body_events) >= 2
    assert body_events[-1].pose is not None
    assert body_events[-1].pose.x == 1.5 and body_events[-1].pose.y == 2.0
