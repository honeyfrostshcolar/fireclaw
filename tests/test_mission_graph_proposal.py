from __future__ import annotations

from dataclasses import replace

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.graph_proposal import (
    MissionGraphCompilationError,
    MissionGraphCompiler,
    MissionGraphProposal,
    MissionGraphProposalNode,
    MissionGraphProposalValidator,
)
from fireclaw_core.mission.mission_state import (
    MissionResourceReservation,
    MissionStateSnapshotBuilder,
)
from fireclaw_core.mission.task_graph import MissionTarget
from fireclaw_core.task.task_contract import structured_task_from_mission_subtask


def _registry(*, two_robots: bool = True) -> RobotRegistry:
    entries = [
        RobotRegistryEntry(
            robot_id="robot-a",
            base_url="http://robot-a.test",
            capabilities=("victim_search", "navigate"),
        )
    ]
    if two_robots:
        entries.append(
            RobotRegistryEntry(
                robot_id="robot-b",
                base_url="http://robot-b.test",
                capabilities=("victim_search", "navigate"),
            )
        )
    return RobotRegistry(entries)


def _snapshot(registry: RobotRegistry):
    presence = {
        "robot-a": {
            "online": True,
            "last_seen_at": "2026-07-28T01:00:00+00:00",
            "state": {
                "robot_state": {
                    "battery_percent": 25,
                    "current_floor": 1,
                },
                "environment_state": {"reachable_floors": [1, 2, 3]},
                "task_capacity": {"available_execution_slots": 1},
                "emergency_stop": {"active": False},
            },
        },
        "robot-b": {
            "online": True,
            "last_seen_at": "2026-07-28T01:00:00+00:00",
            "state": {
                "robot_state": {
                    "battery_percent": 90,
                    "current_floor": 1,
                },
                "environment_state": {"reachable_floors": [1, 2, 3]},
                "task_capacity": {"available_execution_slots": 1},
                "emergency_stop": {"active": False},
            },
        },
    }
    return MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="mission-1",
        presence=presence,
        captured_at="2026-07-28T01:00:01+00:00",
    )


def _node(
    node_id: str,
    *,
    capability: str = "victim_search",
    task_type: str | None = None,
    target: MissionTarget | None = None,
    depends_on: tuple[str, ...] = (),
) -> MissionGraphProposalNode:
    return MissionGraphProposalNode(
        node_id=node_id,
        task_type=task_type or (
            "navigation" if capability == "navigate" else "victim_search"
        ),
        command=f"execute {node_id}",
        target=target or MissionTarget(frame_id="building", floor=2),
        capability_required=capability,
        completion_goal=f"{node_id} completed with evidence",
        depends_on=depends_on,
    )


def _proposal(*nodes: MissionGraphProposalNode) -> MissionGraphProposal:
    return MissionGraphProposal(
        intent="search",
        command="去二楼救人",
        nodes=nodes,
    )


def test_compiler_allocates_robots_and_injects_runtime_constraints() -> None:
    registry = _registry()
    compiled = MissionGraphCompiler(registry).compile(
        _proposal(
            _node("scout_route", capability="navigate"),
            _node("search_floor", depends_on=("scout_route",)),
        ),
        state_snapshot=_snapshot(registry),
        mission_id="mission-1",
        plan_id="mission-1:plan:1",
    )

    scout, search = compiled.task_graph.nodes
    assert scout.robot_id == "robot-b"
    assert search.robot_id == "robot-a"
    assert search.depends_on == ("scout_route",)
    assert scout.exclusive_resources == ("robot:robot-b",)
    assert scout.recovery_policy == "replan"
    assert search.recovery_policy == "reassign"
    assert scout.timeout_seconds == 120.0
    assert search.timeout_seconds == 180.0
    assert {item.kind for item in search.success_evidence} == {
        "task_terminal_success",
        "skill_succeeded",
        "victim_search_result",
        "target_floor_confirmed",
    }
    assert {condition.kind for condition in search.preconditions} == {
        "robot_enabled",
        "robot_has_capability",
        "emergency_stop_inactive",
    }
    assert compiled.plan.subtasks[1].node_id == "search_floor"
    assert compiled.plan.subtasks[1].completion_goal == (
        "search_floor completed with evidence"
    )
    assert compiled.plan.subtasks[1].completion_contract["task_type"] == (
        "victim_search"
    )


def test_compiler_serializes_semantically_parallel_nodes_on_one_robot() -> None:
    registry = _registry(two_robots=False)
    compiled = MissionGraphCompiler(registry).compile(
        _proposal(_node("search_west"), _node("search_east")),
        state_snapshot=_snapshot(registry),
        mission_id="mission-1",
        plan_id="mission-1:plan:1",
    )

    first, second = compiled.task_graph.nodes
    assert first.depends_on == ()
    assert second.depends_on == ("search_west",)
    assert [subtask.execution_group for subtask in compiled.plan.subtasks] == [0, 1]


def test_compiler_preserves_area_entity_pose_target_without_floor() -> None:
    registry = _registry(two_robots=False)
    target = MissionTarget(
        frame_id="map",
        area_id="west_corridor",
        entity_id="victim-7",
        pose={"x": 4.0, "y": 8.5, "yaw": 1.2},
    )
    compiled = MissionGraphCompiler(registry).compile(
        _proposal(_node("approach_victim", target=target)),
        state_snapshot=_snapshot(registry),
        mission_id="mission-1",
        plan_id="mission-1:plan:1",
    )

    subtask = compiled.plan.subtasks[0]
    assert subtask.floor is None
    assert subtask.target == target.to_dict()
    structured = structured_task_from_mission_subtask(
        mission_id="mission-1",
        subtask=subtask,
    )
    assert structured.target == target.to_dict()
    assert structured.task_type == "victim_search"


def test_compiler_fails_closed_when_all_capable_robots_are_reserved() -> None:
    registry = _registry()
    snapshot = replace(
        _snapshot(registry),
        resource_reservations=(
            MissionResourceReservation(
                resource_id="robot:robot-a",
                owner_task_id="other-a",
                owner_robot_id="robot-a",
                status="active",
                acquired_at="2026-07-28T01:00:00+00:00",
            ),
            MissionResourceReservation(
                resource_id="robot:robot-b",
                owner_task_id="other-b",
                owner_robot_id="robot-b",
                status="active",
                acquired_at="2026-07-28T01:00:00+00:00",
            ),
        ),
    )

    with pytest.raises(MissionGraphCompilationError, match="no online, safe"):
        MissionGraphCompiler(registry).compile(
            _proposal(_node("search_floor")),
            state_snapshot=snapshot,
            mission_id="mission-1",
            plan_id="mission-1:plan:1",
        )


def test_proposal_validator_rejects_forward_dependency() -> None:
    proposal = _proposal(
        _node("search_floor", depends_on=("scout_route",)),
        _node("scout_route"),
    )

    errors = MissionGraphProposalValidator().validate(proposal)

    assert any("earlier declared nodes" in error for error in errors)


def test_compiler_pins_dependent_visual_observation_without_robot_id_to_upstream_robot() -> None:
    from fireclaw_core.mission.completion_contract import (
        DEFAULT_TASK_TYPE_DEFINITIONS,
        TaskTypeDefinition,
        TaskTypeRegistry,
    )

    registry = RobotRegistry(
        [
            RobotRegistryEntry(
                robot_id="robot-a",
                base_url="http://robot-a.test",
                capabilities=("navigate", "rgb_observation"),
            ),
            RobotRegistryEntry(
                robot_id="robot-b",
                base_url="http://robot-b.test",
                capabilities=("navigate", "rgb_observation"),
            ),
        ]
    )
    snapshot = _snapshot(registry)
    task_types = TaskTypeRegistry(
        (
            *DEFAULT_TASK_TYPE_DEFINITIONS,
            TaskTypeDefinition(
                task_type="visual_observation",
                allowed_capabilities=("rgb_observation",),
                success_skills=("capture_scene",),
                default_timeout_seconds=180.0,
                recovery_policy="abort",
                reference_pose_parameter="observation_pose",
            ),
        )
    )
    nav = MissionGraphProposalNode(
        node_id="nav_target",
        task_type="navigation",
        command="前往指定坐标",
        target=MissionTarget(frame_id="map", pose={"x": 2.3, "y": -2.15}),
        capability_required="navigate",
        completion_goal="抵达目标点",
    )
    obs = MissionGraphProposalNode(
        node_id="observe_target",
        task_type="visual_observation",
        command="用当前相机拍摄画面",
        target=MissionTarget(
            frame_id="map",
            parameters={
                "source": "current_camera",
                "observation_pose": {"frame_id": "map", "x": 2.3, "y": -2.15},
            },
        ),
        capability_required="rgb_observation",
        completion_goal="获取目标图像",
        depends_on=("nav_target",),
    )

    compiled = MissionGraphCompiler(registry, task_type_registry=task_types).compile(
        MissionGraphProposal(intent="recon", command="去 (2.3, -2.15) 拍照", nodes=(nav, obs)),
        state_snapshot=snapshot,
        mission_id="mission-1",
        plan_id="mission-1:plan:1",
    )
    nav_sub, obs_sub = compiled.plan.subtasks
    assert obs_sub.robot_id == nav_sub.robot_id

    misplaced_observation = replace(
        obs,
        target=MissionTarget(
            frame_id="map",
            parameters={
                "source": "current_camera",
                "observation_pose": {"frame_id": "map", "x": 2.6, "y": -1.75},
            },
        ),
    )
    with pytest.raises(MissionGraphCompilationError, match="preceding navigation 'nav_target'"):
        MissionGraphCompiler(registry, task_type_registry=task_types).compile(
            MissionGraphProposal(
                intent="recon",
                command="绕到箱子侧面拍照",
                nodes=(nav, misplaced_observation),
            ),
            state_snapshot=snapshot,
            mission_id="mission-1",
            plan_id="mission-1:plan:mismatched",
        )

    # Negative control: explicit robot_id on visual_observation is still honored.
    explicit_other = "robot-a" if nav_sub.robot_id == "robot-b" else "robot-b"
    compiled_explicit = MissionGraphCompiler(registry, task_type_registry=task_types).compile(
        MissionGraphProposal(
            intent="recon",
            command="去 (2.3, -2.15) 拍照",
            nodes=(nav, replace(obs, robot_id=explicit_other)),
        ),
        state_snapshot=snapshot,
        mission_id="mission-1",
        plan_id="mission-1:plan:2",
    )
    assert compiled_explicit.plan.subtasks[1].robot_id == explicit_other


def test_compiler_enriches_target_parameters_error_with_contract_schema() -> None:
    from fireclaw_core.mission.completion_contract import (
        DEFAULT_TASK_TYPE_DEFINITIONS,
        TaskTypeDefinition,
        TaskTypeRegistry,
    )

    registry = RobotRegistry(
        [
            RobotRegistryEntry(
                robot_id="robot-a",
                base_url="http://robot-a.test",
                capabilities=("navigate", "rgb_observation"),
            )
        ]
    )
    snapshot = _snapshot(registry)
    task_types = TaskTypeRegistry(
        (
            *DEFAULT_TASK_TYPE_DEFINITIONS,
            TaskTypeDefinition(
                task_type="visual_observation",
                allowed_capabilities=("rgb_observation",),
                success_skills=("capture_scene",),
                default_timeout_seconds=180.0,
                recovery_policy="abort",
                reference_pose_parameter="observation_pose",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string", "const": "current_camera"},
                        "observation_pose": {
                            "type": "object",
                            "properties": {
                                "frame_id": {"type": "string", "const": "map"},
                                "x": {"type": "number"},
                                "y": {"type": "number"},
                            },
                            "required": ["frame_id", "x", "y"],
                            "additionalProperties": False,
                        },
                    },
                    "required": ["source", "observation_pose"],
                    "additionalProperties": False,
                },
            ),
        )
    )
    nav = MissionGraphProposalNode(
        node_id="nav_nw",
        task_type="navigation",
        command="前往入口外",
        target=MissionTarget(frame_id="map", pose={"x": -3.05, "y": 2.32}),
        capability_required="navigate",
        completion_goal="抵达入口外",
    )
    bad_obs = MissionGraphProposalNode(
        node_id="observe_nw_smoke",
        task_type="visual_observation",
        command="拍照观察",
        target=MissionTarget(frame_id="map", area_id="room_nw_electrical", pose={"x": -3.05, "y": 2.32}),
        capability_required="rgb_observation",
        completion_goal="获取图像",
        depends_on=("nav_nw",),
    )

    with pytest.raises(MissionGraphCompilationError) as caught:
        MissionGraphCompiler(registry, task_type_registry=task_types).compile(
            MissionGraphProposal(intent="recon", command="看冒烟处", nodes=(nav, bad_obs)),
            state_snapshot=snapshot,
            mission_id="mission-1",
            plan_id="mission-1:plan:3",
        )
    err_text = str(caught.value)
    assert "target.parameters.source is required" in err_text
    assert "current_camera" in err_text
    assert "observation_pose" in err_text
    assert "omit target.area_id/pose" in err_text

