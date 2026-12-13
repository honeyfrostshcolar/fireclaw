"""Tests for auditable semantic zone/portal/anchor standoff target binding."""

from __future__ import annotations

from types import SimpleNamespace

from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding


def _nav_subtask(
    *,
    node_id: str,
    command: str,
    target: dict,
    completion_goal: str = "抵达目标停靠点",
) -> MissionSubtask:
    return MissionSubtask(
        node_id=node_id,
        robot_id="gazebo_turtlebot3",
        task_type="navigation",
        command=command,
        floor=None,
        target=target,
        capability_required="navigation",
        completion_goal=completion_goal,
    )


def _portal_snapshot() -> SimpleNamespace:
    return SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=[
            {
                "entity_id": "portal_east_south",
                "zone_id": "room_east_storage",
                "portal_id": "portal_east_south",
                "canonical_name": "东屋南门",
                "aliases": ["东屋", "南门"],
                "anchor_entity_id": None,
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.85, "y": -1.2, "yaw": 0.0},
            },
            {
                "entity_id": "portal_east_north",
                "zone_id": "room_east_storage",
                "portal_id": "portal_east_north",
                "canonical_name": "东屋北门",
                "aliases": ["东屋北门", "北门口"],
                "anchor_entity_id": None,
                "entity_status": "blocked",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.85, "y": 1.2, "yaw": 0.0},
            },
            {
                "entity_id": "portal_west_stale",
                "zone_id": "room_west_lab",
                "portal_id": "portal_west_stale",
                "canonical_name": "西屋旧门",
                "aliases": ["西屋旧门"],
                "anchor_entity_id": None,
                "entity_status": "stale",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -2.1, "y": 0.6, "yaw": 0.0},
            },
        ],
    )


def test_validate_plan_target_binding_portal_valid_blocked_stale_and_drift() -> None:
    snapshot = _portal_snapshot()

    # 1) Valid portal_id standoff passes (even when command text omits alias strings).
    ok_plan = MissionPlan(
        intent="recon",
        command="让 gazebo_turtlebot3 前往指定门洞停靠点查看",
        subtasks=[
            _nav_subtask(
                node_id="bypass_south",
                command="前往指定通道停靠点",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
                completion_goal="抵达南门停靠位",
            )
        ],
    )
    assert validate_plan_target_binding(ok_plan, state_snapshot=snapshot) == []

    # Mismatched portal_id is rejected even if command mentions candidate aliases and pose matches.
    wrong_portal_plan = MissionPlan(
        intent="recon",
        command="去东屋南门查看",
        subtasks=[
            _nav_subtask(
                node_id="wrong_portal",
                command="前往东屋南门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_north",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(wrong_portal_plan, state_snapshot=snapshot)

    # 2) Blocked portal_id is rejected.
    blocked_plan = MissionPlan(
        intent="recon",
        command="去东屋北门口看看",
        subtasks=[
            _nav_subtask(
                node_id="blocked_north",
                command="前往东屋北门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_north",
                    "pose": {"x": -0.85, "y": 1.2, "yaw": 0.0},
                },
                completion_goal="抵达北门",
            )
        ],
    )
    assert validate_plan_target_binding(blocked_plan, state_snapshot=snapshot)

    # Blocked portal_id cannot hijack an active target even at identical coordinates.
    hijack_snapshot = SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=[
            {
                "entity_id": "portal_east_south",
                "zone_id": "room_east_storage",
                "portal_id": "portal_east_south",
                "canonical_name": "东屋南门",
                "aliases": ["东屋南门"],
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.85, "y": -1.2, "yaw": 0.0},
            },
            {
                "entity_id": "portal_east_blocked_same_pose",
                "zone_id": "room_east_storage",
                "portal_id": "portal_east_blocked_same_pose",
                "canonical_name": "东屋封堵门",
                "aliases": ["东屋封堵门"],
                "entity_status": "blocked",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.85, "y": -1.2, "yaw": 0.0},
            },
        ],
    )
    hijack_plan = MissionPlan(
        intent="recon",
        command="去东屋封堵门看看",
        subtasks=[
            _nav_subtask(
                node_id="hijack_blocked",
                command="前往东屋封堵门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_blocked_same_pose",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(hijack_plan, state_snapshot=hijack_snapshot)

    # 3) Stale target is rejected.
    stale_plan = MissionPlan(
        intent="recon",
        command="去西屋旧门查看",
        subtasks=[
            _nav_subtask(
                node_id="stale_west",
                command="前往西屋旧门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_west_stale",
                    "pose": {"x": -2.1, "y": 0.6, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(stale_plan, state_snapshot=snapshot)

    # 4) Drifted coordinates with valid portal_id are rejected.
    drift_plan = MissionPlan(
        intent="recon",
        command="让 gazebo_turtlebot3 从南门绕去东屋看看",
        subtasks=[
            _nav_subtask(
                node_id="drift_south",
                command="随意偏移坐标",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "pose": {"x": 3.0, "y": 3.0, "yaw": 0.0},
                },
                completion_goal="越权点",
            )
        ],
    )
    assert validate_plan_target_binding(drift_plan, state_snapshot=snapshot)


def test_validate_plan_target_binding_zone_and_anchor_relative_standoff() -> None:
    snapshot = SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=[
            {
                "entity_id": "room_east_storage",
                "zone_id": "room_east_storage",
                "portal_id": None,
                "canonical_name": "东侧储藏室",
                "aliases": ["东屋", "储藏室"],
                "anchor_entity_id": None,
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.45, "y": -0.35, "yaw": 0.15},
            },
            {
                "entity_id": "ent-victim-east",
                "zone_id": "room_east_storage",
                "portal_id": None,
                "canonical_name": "伤员旁安全点",
                "aliases": ["被困人员旁边", "伤员附近"],
                "anchor_entity_id": "ent-anchor-extinguisher",
                "relative_relation": "east_of",
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "entity_pose": {"frame_id": "map", "x": 1.10, "y": -0.90},
                "standoff_pose": {"frame_id": "map", "x": 0.50, "y": -0.90, "yaw": 0.0},
            },
        ],
    )

    # 5a) Valid zone_id standoff passes (even without alias text in command).
    zone_plan = MissionPlan(
        intent="recon",
        command="去指定区域入口看看情况",
        subtasks=[
            _nav_subtask(
                node_id="zone_entry",
                command="前往目标区域安全停靠点",
                target={
                    "frame_id": "map",
                    "zone_id": "room_east_storage",
                    "pose": {"x": -0.45, "y": -0.35, "yaw": 0.15},
                },
            )
        ],
    )
    assert validate_plan_target_binding(zone_plan, state_snapshot=snapshot) == []

    # Mismatched zone_id is rejected even when command mentions candidate alias.
    wrong_zone_plan = MissionPlan(
        intent="recon",
        command="去东屋入口看看情况",
        subtasks=[
            _nav_subtask(
                node_id="wrong_zone",
                command="前往东侧储藏室安全停靠点",
                target={
                    "frame_id": "map",
                    "zone_id": "room_other_zone",
                    "pose": {"x": -0.45, "y": -0.35, "yaw": 0.15},
                },
            )
        ],
    )
    errors = validate_plan_target_binding(wrong_zone_plan, state_snapshot=snapshot)
    assert any("room_other_zone" in error and "standoff_pose" in error for error in errors)

    # 5b) Valid anchor_entity_id relative standoff passes.
    anchor_plan = MissionPlan(
        intent="recon",
        command="前往灭火器东侧的被困人员附近查看",
        subtasks=[
            _nav_subtask(
                node_id="anchor_rel",
                command="前往伤员旁安全观测停靠点",
                target={
                    "frame_id": "map",
                    "anchor_entity_id": "ent-anchor-extinguisher",
                    "pose": {"x": 0.50, "y": -0.90, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(anchor_plan, state_snapshot=snapshot) == []

    # 5c) Negative control: mismatched anchor_entity_id rejected even with matching pose.
    wrong_anchor_plan = MissionPlan(
        intent="recon",
        command="前往灭火器东侧的被困人员附近查看",
        subtasks=[
            _nav_subtask(
                node_id="wrong_anchor",
                command="前往伤员旁安全观测停靠点",
                target={
                    "frame_id": "map",
                    "anchor_entity_id": "ent-other-anchor",
                    "pose": {"x": 0.50, "y": -0.90, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(wrong_anchor_plan, state_snapshot=snapshot)

    # 5d) Negative control: anchor_entity_id without entity_id cannot bind to non-anchor zone candidate.
    non_anchor_hijack_plan = MissionPlan(
        intent="recon",
        command="前往东屋锚点旁",
        subtasks=[
            _nav_subtask(
                node_id="non_anchor_hijack",
                command="前往锚点停靠点",
                target={
                    "frame_id": "map",
                    "anchor_entity_id": "room_east_storage",
                    "pose": {"x": -0.45, "y": -0.35, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(non_anchor_hijack_plan, state_snapshot=snapshot)

    # 5e) Negative control: raw entity_pose center rejected.
    raw_center_plan = MissionPlan(
        intent="recon",
        command="前往灭火器东侧的被困人员附近查看",
        subtasks=[
            _nav_subtask(
                node_id="raw_center",
                command="直接压向实体中心",
                target={
                    "frame_id": "map",
                    "anchor_entity_id": "ent-anchor-extinguisher",
                    "pose": {"x": 1.10, "y": -0.90, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(raw_center_plan, state_snapshot=snapshot)


def test_validate_plan_target_binding_alias_without_ids_and_vague_rejection() -> None:
    snapshot = _portal_snapshot()

    # 6a) Alias match without explicit IDs (matching semantic portal_id string in command) passes.
    alias_plan = MissionPlan(
        intent="recon",
        command="去前方通道确认情况",
        subtasks=[
            _nav_subtask(
                node_id="alias_south",
                command="前往 portal_east_south 停靠点",
                target={
                    "frame_id": "map",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(alias_plan, state_snapshot=snapshot) == []

    # 6b) Matching canonical_name/aliases without explicit IDs passes.
    natural_alias_plan = MissionPlan(
        intent="recon",
        command="去东屋南门确认通道",
        subtasks=[
            _nav_subtask(
                node_id="natural_alias_south",
                command="停在门口观测点",
                target={
                    "frame_id": "map",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(natural_alias_plan, state_snapshot=snapshot) == []

    # 6c) Matching semantic ID string (zone_id) without explicit target field passes via alias fallback.
    zone_id_text_plan = MissionPlan(
        intent="recon",
        command="前往 room_east_storage 入口查看",
        subtasks=[
            _nav_subtask(
                node_id="zone_text_match",
                command="停在门口观测点",
                target={
                    "frame_id": "map",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(zone_id_text_plan, state_snapshot=snapshot) == []

    # 6d) Vague command rejected even with matching portal_id and exact standoff pose.
    vague_plan = MissionPlan(
        intent="recon",
        command="随便去东屋南门附近找个地方停下",
        subtasks=[
            _nav_subtask(
                node_id="vague_south",
                command="前往东屋南门停靠点",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(vague_plan, state_snapshot=snapshot)


def test_validate_plan_target_binding_blocking_flags_combined_and_malformed_ids() -> None:
    snapshot = SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=[
            {
                "entity_id": "portal_east_south",
                "zone_id": "room_east_storage",
                "portal_id": "portal_east_south",
                "canonical_name": "东屋南门",
                "aliases": ["东屋", "南门"],
                "anchor_entity_id": None,
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.85, "y": -1.2, "yaw": 0.0},
            },
            {
                "entity_id": "room_east_storage",
                "zone_id": "room_east_storage",
                "portal_id": None,
                "canonical_name": "东侧储藏室",
                "aliases": ["东屋", "储藏室"],
                "anchor_entity_id": None,
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -0.45, "y": -0.35, "yaw": 0.15},
            },
            {
                "entity_id": "ent-victim-east",
                "zone_id": "room_east_storage",
                "portal_id": None,
                "canonical_name": "伤员旁安全点",
                "aliases": ["伤员附近"],
                "anchor_entity_id": "ent-anchor-extinguisher",
                "relative_relation": "east_of",
                "entity_status": "active",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": 0.50, "y": -0.90, "yaw": 0.0},
            },
            {
                "entity_id": "portal_flag_blocked",
                "zone_id": "room_east_storage",
                "portal_id": "portal_flag_blocked",
                "canonical_name": "标志位封堵门",
                "aliases": ["标志位封堵门"],
                "entity_status": "active",
                "blocked": True,
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": 1.40, "y": -0.50, "yaw": 0.0},
            },
            {
                "entity_id": "portal_status_blocked",
                "zone_id": "room_east_storage",
                "portal_id": "portal_status_blocked",
                "canonical_name": "状态封堵门",
                "aliases": ["状态封堵门"],
                "entity_status": "active",
                "portal_status": "blocked",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": 1.80, "y": 0.20, "yaw": 0.0},
            },
        ],
    )

    # 1) blocked=True with entity_status="active" is rejected.
    blocked_flag_plan = MissionPlan(
        intent="recon",
        command="去标志位封堵门看看",
        subtasks=[
            _nav_subtask(
                node_id="blocked_flag",
                command="前往标志位封堵门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_flag_blocked",
                    "pose": {"x": 1.40, "y": -0.50, "yaw": 0.0},
                },
            )
        ],
    )
    assert any(
        "not bound to an explicit coordinate" in err
        for err in validate_plan_target_binding(blocked_flag_plan, state_snapshot=snapshot)
    )

    # 2) portal_status="blocked" with entity_status="active" is rejected.
    portal_status_blocked_plan = MissionPlan(
        intent="recon",
        command="去状态封堵门看看",
        subtasks=[
            _nav_subtask(
                node_id="portal_status_blocked",
                command="前往状态封堵门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_status_blocked",
                    "pose": {"x": 1.80, "y": 0.20, "yaw": 0.0},
                },
            )
        ],
    )
    assert any(
        "not bound to an explicit coordinate" in err
        for err in validate_plan_target_binding(portal_status_blocked_plan, state_snapshot=snapshot)
    )

    # 3) Combined entity_id + anchor_entity_id: valid match passes, mismatched anchor rejected.
    combo_anchor_ok = MissionPlan(
        intent="recon",
        command="去指定停靠点查看",
        subtasks=[
            _nav_subtask(
                node_id="combo_anchor_ok",
                command="前往指定停靠点",
                target={
                    "frame_id": "map",
                    "entity_id": "ent-victim-east",
                    "anchor_entity_id": "ent-anchor-extinguisher",
                    "pose": {"x": 0.50, "y": -0.90, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(combo_anchor_ok, state_snapshot=snapshot) == []

    combo_anchor_mismatch = MissionPlan(
        intent="recon",
        command="去伤员附近查看",
        subtasks=[
            _nav_subtask(
                node_id="combo_anchor_mismatch",
                command="前往伤员旁安全点",
                target={
                    "frame_id": "map",
                    "entity_id": "ent-victim-east",
                    "anchor_entity_id": "ent-wrong",
                    "pose": {"x": 0.50, "y": -0.90, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(combo_anchor_mismatch, state_snapshot=snapshot)

    # Critical bypass guard: entity_id matching a zone/portal without anchor_entity_id must NOT bypass anchor verification.
    zone_anchor_bypass = MissionPlan(
        intent="recon",
        command="去东侧储藏室查看",
        subtasks=[
            _nav_subtask(
                node_id="zone_anchor_bypass",
                command="前往东屋",
                target={
                    "frame_id": "map",
                    "entity_id": "room_east_storage",
                    "anchor_entity_id": "ent-wrong",
                    "pose": {"x": -0.45, "y": -0.35, "yaw": 0.15},
                },
            )
        ],
    )
    assert validate_plan_target_binding(zone_anchor_bypass, state_snapshot=snapshot)

    portal_anchor_bypass = MissionPlan(
        intent="recon",
        command="去东屋南门查看",
        subtasks=[
            _nav_subtask(
                node_id="portal_anchor_bypass",
                command="前往东屋南门",
                target={
                    "frame_id": "map",
                    "entity_id": "portal_east_south",
                    "anchor_entity_id": "ent-wrong",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(portal_anchor_bypass, state_snapshot=snapshot)

    # 4) Combined portal_id + zone_id: valid match passes, mismatched zone_id rejected.
    combo_portal_ok = MissionPlan(
        intent="recon",
        command="前往指定通道查看",
        subtasks=[
            _nav_subtask(
                node_id="combo_portal_ok",
                command="前往指定通道",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "zone_id": "room_east_storage",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(combo_portal_ok, state_snapshot=snapshot) == []

    combo_portal_mismatch = MissionPlan(
        intent="recon",
        command="去东屋南门查看",
        subtasks=[
            _nav_subtask(
                node_id="combo_portal_mismatch",
                command="前往东屋南门",
                target={
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "zone_id": "room_wrong_zone",
                    "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(combo_portal_mismatch, state_snapshot=snapshot)

    # 5) Malformed explicit IDs rejected even when command aliases match.
    for key, bad_val in (
        ("portal_id", ""),
        ("portal_id", 123),
        ("zone_id", "   "),
        ("anchor_entity_id", True),
    ):
        malformed_plan = MissionPlan(
            intent="recon",
            command="去东屋南门查看",
            subtasks=[
                _nav_subtask(
                    node_id=f"malformed_{key}",
                    command="前往东屋南门",
                    target={
                        "frame_id": "map",
                        key: bad_val,
                        "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                    },
                )
            ],
        )
        assert validate_plan_target_binding(malformed_plan, state_snapshot=snapshot), (
            f"Expected malformed {key}={bad_val!r} to be rejected"
        )


def test_validate_plan_target_binding_shared_observation_pose_follows_validated_navigation_standoff() -> None:
    from fireclaw_core.mission.completion_contract import (
        DEFAULT_TASK_TYPE_DEFINITIONS,
        TaskTypeDefinition,
        TaskTypeRegistry,
    )

    snapshot = SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=[
            {
                "entity_id": "entity-e6f18709b4754e39a2bb0173a6fb73bb",
                "zone_id": "room_nw_electrical",
                "portal_id": None,
                "canonical_name": "红色矩形板状物体",
                "aliases": ["红色矩形板状物体"],
                "anchor_entity_id": None,
                "entity_status": "candidate",
                "source": "semantic_zone_graph",
                "standoff_pose": {"frame_id": "map", "x": -4.327, "y": 2.295, "yaw": 0.0001},
            }
        ],
    )
    registry = TaskTypeRegistry(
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

    def _obs_subtask(
        *,
        robot_id: str = "gazebo_turtlebot3_2",
        target: dict | None = None,
    ) -> MissionSubtask:
        return MissionSubtask(
            node_id="observe_red_box",
            robot_id=robot_id,
            task_type="visual_observation",
            command="在停靠点用当前相机观察红箱子附近情况并出图报告",
            floor=None,
            target=target
            or {
                "frame_id": "map",
                "parameters": {
                    "source": "current_camera",
                    "observation_pose": {"frame_id": "map", "x": -4.327, "y": 2.295, "yaw": 0.0001},
                },
            },
            capability_required="rgb_observation",
            completion_goal="获取红箱子现场画面",
        )

    nav_r2 = MissionSubtask(
        node_id="nav_nw_electrical",
        robot_id="gazebo_turtlebot3_2",
        task_type="navigation",
        command="2号车前往西北角设备间内红色矩形板状物体附近的停靠点",
        floor=None,
        target={
            "frame_id": "map",
            "entity_id": "entity-e6f18709b4754e39a2bb0173a6fb73bb",
            "pose": {"x": -4.327, "y": 2.295, "yaw": 0.0001},
        },
        capability_required="navigation",
        completion_goal="抵达红箱子附近停靠位",
    )

    valid_plan = MissionPlan(
        intent="recon",
        command="2号车去看看那个红箱子附近啥情况。",
        subtasks=[nav_r2, _obs_subtask()],
    )
    assert validate_plan_target_binding(
        valid_plan, state_snapshot=snapshot, task_type_registry=registry
    ) == []

    # Negative controls: fabricated observation_pose, wrong robot_id, or mismatched explicit entity_id stay rejected.
    fabricated_obs_plan = MissionPlan(
        intent="recon",
        command="2号车去看看那个红箱子附近啥情况。",
        subtasks=[
            nav_r2,
            _obs_subtask(
                target={
                    "frame_id": "map",
                    "parameters": {
                        "source": "current_camera",
                        "observation_pose": {"frame_id": "map", "x": 9.9, "y": 9.9, "yaw": 0.0},
                    },
                }
            ),
        ],
    )
    assert validate_plan_target_binding(
        fabricated_obs_plan, state_snapshot=snapshot, task_type_registry=registry
    )

    wrong_robot_obs_plan = MissionPlan(
        intent="recon",
        command="2号车去看看那个红箱子附近啥情况。",
        subtasks=[nav_r2, _obs_subtask(robot_id="gazebo_turtlebot3")],
    )
    assert validate_plan_target_binding(
        wrong_robot_obs_plan, state_snapshot=snapshot, task_type_registry=registry
    )

    explicit_wrong_entity_plan = MissionPlan(
        intent="recon",
        command="2号车去看看那个红箱子附近啥情况。",
        subtasks=[
            nav_r2,
            _obs_subtask(
                target={
                    "frame_id": "map",
                    "entity_id": "wrong-entity-id",
                    "parameters": {
                        "source": "current_camera",
                        "observation_pose": {"frame_id": "map", "x": -4.327, "y": 2.295, "yaw": 0.0001},
                    },
                }
            ),
        ],
    )
    assert validate_plan_target_binding(
        explicit_wrong_entity_plan, state_snapshot=snapshot, task_type_registry=registry
    )

