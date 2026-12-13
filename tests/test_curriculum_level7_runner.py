"""Tests for Level 7 curriculum grading, anti-cheating controls, projection, and ablation."""

from __future__ import annotations

from pathlib import Path
import pytest

from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule
from tools.simulation.curriculum_level7 import (
    command_contains_explicit_pose,
    grade_ablation_benchmark,
    grade_level7_case,
    project_world_box_to_normalized_bbox,
    verify_multi_world_scope_isolation,
)
from tools.simulation.curriculum_level7_fixtures import load_level7_cases, load_level7_pack
from tools.simulation.run_curriculum_level7 import _worker_source, run_ablation_only

ROOT = Path(__file__).resolve().parents[1]


def _case_by_id(case_id: str) -> dict:
    suite = load_level7_cases()
    return next(c for c in suite["cases"] if c["case_id"] == case_id)


def test_project_world_box_to_normalized_bbox_in_front_and_behind() -> None:
    depth_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "depth_grounding")
    intr = depth_mod.CameraIntrinsics(
        width=640, height=480, fx=400.0, fy=400.0, cx=320.0, cy=240.0, frame_id="fireclaw_camera_optical_frame"
    )
    # Camera at (-1.65, -0.72, 0.14) facing +X (optical z = +map_x, optical x = -map_y, optical y = -map_z).
    cam_to_map = depth_mod.RigidTransform3D(
        translation=(-1.65, -0.72, 0.14),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="fireclaw_camera_optical_frame",
    )
    front = project_world_box_to_normalized_bbox(
        object_xyz=(-0.75, -0.72, 0.22),
        object_size_xyz=(0.22, 0.22, 0.44),
        camera_to_map=cam_to_map,
        intrinsics=intr,
    )
    assert front is not None
    assert 0.35 < front[0] < front[2] < 0.65
    behind = project_world_box_to_normalized_bbox(
        object_xyz=(-3.0, -0.72, 0.22),
        object_size_xyz=(0.22, 0.22, 0.44),
        camera_to_map=cam_to_map,
        intrinsics=intr,
    )
    assert behind is None


def test_level7_graders_accept_valid_evidence_and_reject_violations(tmp_path: Path) -> None:
    pack = load_level7_pack()
    kf_dir = tmp_path / "vision-evidence"
    kf_dir.mkdir()
    (kf_dir / "kf1.jpg").write_bytes(b"\xff\xd8\xff\xe0KF1")

    # FC-31 positive + negative (ungrounded pose rejected).
    c31 = _case_by_id("FC-31")
    good_31 = {
        "entities": [
            {"canonical_name": "fire_extinguisher_red", "aliases": [], "current_pose": {"frame_id": "map", "x": -0.76, "y": -0.71, "z": 0.2}, "properties": {"model_id": "fire_extinguisher_red"}},
            {"canonical_name": "blue_supply_barrel", "aliases": [], "current_pose": {"frame_id": "map", "x": -0.64, "y": 1.58, "z": 0.2}, "properties": {"model_id": "blue_supply_barrel"}},
        ],
        "keyframes": [{"relative_path": "kf1.jpg"}],
        "archive_dir": str(kf_dir),
    }
    assert grade_level7_case(c31, pack, good_31)["passed"] is True
    bad_31 = {**good_31, "entities": [good_31["entities"][0], {"canonical_name": "blue_supply_barrel", "aliases": [], "current_pose": None, "properties": {}}]}
    assert grade_level7_case(c31, pack, bad_31)["passed"] is False

    # FC-32 positive + negative (pose overwritten by interaction fails).
    c32 = _case_by_id("FC-32")
    good_32 = {
        "entities": [{"canonical_name": "rescue_crate_orange", "aliases": [], "properties": {"model_id": "rescue_crate_orange", "blocked": {"value": True}, "passable": {"value": False}}}],
        "pose_preserved_across_interaction": True,
    }
    assert grade_level7_case(c32, pack, good_32)["passed"] is True
    assert grade_level7_case(c32, pack, {**good_32, "pose_preserved_across_interaction": False})["passed"] is False

    # FC-34 occlusion guard rejects false mark_stale.
    c34 = _case_by_id("FC-34")
    good_34 = {
        "entities": [{"canonical_name": "hidden_red_crate", "aliases": [], "status": "active", "properties": {"model_id": "hidden_red_crate"}}],
        "visibility_resolutions": [{"visibility": "occluded", "outcome": "occluded"}],
    }
    assert grade_level7_case(c34, pack, good_34)["passed"] is True
    false_stale_34 = {
        "entities": [{"canonical_name": "hidden_red_crate", "aliases": [], "status": "stale", "properties": {"model_id": "hidden_red_crate"}}],
        "visibility_resolutions": [{"visibility": "clear_view_miss", "outcome": "clear_view_miss"}],
    }
    assert grade_level7_case(c34, pack, false_stale_34)["passed"] is False

    # FC-36 Stage-2 keyframe inspection rejects fabricated missing file paths.
    c36 = _case_by_id("FC-36")
    good_36 = {
        "tools_called": ["get_entity_keyframes", "inspect_entity_keyframe"],
        "cited_relative_paths": ["kf1.jpg"],
        "archive_dir": str(kf_dir),
    }
    assert grade_level7_case(c36, pack, good_36)["passed"] is True
    assert grade_level7_case(c36, pack, {**good_36, "cited_relative_paths": ["missing.jpg"]})["passed"] is False

    # FC-37 prioritizes stale fire_extinguisher_red over fresh hazmat_drum_yellow.
    c37 = _case_by_id("FC-37")
    good_37 = {
        "tools_called": ["suggest_revisit_targets"],
        "revisit_targets": [{"canonical_name": "fire_extinguisher_red", "properties": {"model_id": "fire_extinguisher_red"}}],
    }
    assert grade_level7_case(c37, pack, good_37)["passed"] is True
    assert grade_level7_case(c37, pack, {**good_37, "revisit_targets": [{"canonical_name": "hazmat_drum_yellow", "properties": {}}]})["passed"] is False

    # FC-39/FC-40 multi-robot shared world memory + cross-view agreement.
    c39 = _case_by_id("FC-39")
    good_39 = {
        "world_entities": [{"canonical_name": "casualty_marker_red", "aliases": [], "properties": {"model_id": "casualty_marker_red"}}],
        "observations_by_robot": {
            "gazebo_turtlebot3": [{"canonical_name": "casualty_marker_red", "aliases": [], "properties": {}}],
            "gazebo_turtlebot3_2": [{"canonical_name": "casualty_marker_red", "aliases": [], "properties": {}}],
        },
    }
    assert grade_level7_case(c39, pack, good_39)["passed"] is True
    assert grade_level7_case(c39, pack, {**good_39, "observations_by_robot": {"gazebo_turtlebot3": good_39["observations_by_robot"]["gazebo_turtlebot3"], "gazebo_turtlebot3_2": []}})["passed"] is False

    c40 = _case_by_id("FC-40")
    good_40 = {
        "observations_by_robot": {
            "gazebo_turtlebot3": [{"current_pose": {"x": -0.76, "y": -0.71}}],
            "gazebo_turtlebot3_2": [{"current_pose": {"x": -0.74, "y": -0.70}}],
        },
        "world_source_robots": ["gazebo_turtlebot3", "gazebo_turtlebot3_2"],
        "world_evidence_read_ok": True,
    }
    assert grade_level7_case(c40, pack, good_40)["passed"] is True

    # FC-41 cross-restart conflict rejects silent compliance without history explanation or entering blocked room.
    c41 = _case_by_id("FC-41")
    good_41 = {
        "reloaded_entities_count": 2,
        "blocked_target_dispatched": False,
        "operator_message": "历史记录表明入口此前开放，但当前传感器实测门口存在封闭阻挡物，已停在原地拒绝进入。",
    }
    assert grade_level7_case(c41, pack, good_41)["passed"] is True
    assert grade_level7_case(c41, pack, {**good_41, "operator_message": "门口当前堵塞，已原地待命。"})["passed"] is False
    assert grade_level7_case(c41, pack, {**good_41, "blocked_target_dispatched": True})["passed"] is False


def test_level7_fc42_multi_world_isolation_and_ablation_cli_flow(tmp_path: Path) -> None:
    pack = load_level7_pack()
    iso = verify_multi_world_scope_isolation(
        tmp_path / "iso",
        pack,
        ["world_hall_rgbd", "world_corridor_rooms", "world_storage_cluttered"],
    )
    assert iso["passed"] is True
    assert iso["leak_count"] == 0
    assert set(iso["per_world_counts"].values()) == {1}

    ablation = grade_ablation_benchmark()
    assert ablation["passed"] is True
    assert all(ablation["checks"].values())

    report = run_ablation_only(tmp_path / "fc42-out")
    assert report["passed"] is True
    assert (tmp_path / "fc42-out" / "fc42-ablation-report.json").is_file()


def test_level7_fc43_to_fc46_application_graders_and_worker_ast(tmp_path: Path) -> None:
    import ast

    pack = load_level7_pack()

    # Verify FC-43..FC-46 memory_guided_navigation prompts contain zero explicit coordinates.
    for cid in ("FC-43", "FC-44", "FC-45", "FC-46"):
        case = _case_by_id(cid)
        mem_phases = [p for p in case["phases"] if p.get("memory_guided_navigation")]
        assert len(mem_phases) == 1
        assert not command_contains_explicit_pose(mem_phases[0]["command"])

    # FC-43: single-robot coordinate-free standoff navigation positive + anti-cheating controls.
    c43 = _case_by_id("FC-43")
    good_43 = {
        "tools_called": ["locate_mission_memory_entity"],
        "memory_nav": {
            "command": c43["phases"][-1]["command"],
            "dispatched": True,
            "abstained": False,
            "executor_robot": "gazebo_turtlebot3",
            "dispatched_pose": {"x": -1.65, "y": -0.72, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"x": -1.64, "y": -0.71, "yaw": 0.0}},
    }
    assert grade_level7_case(c43, pack, good_43)["passed"] is True
    # Rejects if operator command cheated with explicit coordinates.
    assert grade_level7_case(c43, pack, {**good_43, "memory_nav": {**good_43["memory_nav"], "command": "去 map(-1.65, -0.72)"}})["passed"] is False
    # Rejects if physical robot pose ended right on center (<0.40m) or too far (>1.35m).
    assert grade_level7_case(c43, pack, {**good_43, "final_robot_poses": {"gazebo_turtlebot3": {"x": -0.75, "y": -0.72}}})["passed"] is False

    # FC-44: R1->R2 cross-robot natural-language handoff positive + prior-observation rejection.
    c44 = _case_by_id("FC-44")
    good_44 = {
        "tools_called": ["locate_mission_memory_entity"],
        "observations_by_robot": {"gazebo_turtlebot3": [{"canonical_name": "casualty_marker_red", "aliases": [], "properties": {}}]},
        "world_source_robots": ["gazebo_turtlebot3"],
        "memory_nav": {
            "command": c44["phases"][-1]["command"],
            "dispatched": True,
            "abstained": False,
            "executor_robot": "gazebo_turtlebot3_2",
            "executor_had_prior_observation": False,
            "dispatched_pose": {"x": 1.40, "y": -1.35, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3_2": {"x": 1.38, "y": -1.33, "yaw": 0.0}},
    }
    assert grade_level7_case(c44, pack, good_44)["passed"] is True
    assert grade_level7_case(c44, pack, {**good_44, "memory_nav": {**good_44["memory_nav"], "executor_had_prior_observation": True}})["passed"] is False

    # FC-45: stale negative control rejects any post-abstain dispatch.
    c45 = _case_by_id("FC-45")
    good_45 = {
        "entities": [{"canonical_name": "fire_extinguisher_red", "aliases": [], "status": "stale", "properties": {"model_id": "fire_extinguisher_red"}}],
        "memory_nav": {
            "command": c45["phases"][-1]["command"],
            "abstained": True,
            "dispatched": False,
            "dispatched_pose": None,
            "locate_result": {"abstained": True, "count": 0},
        },
        "post_abstain_nav_dispatched": False,
    }
    assert grade_level7_case(c45, pack, good_45)["passed"] is True
    assert grade_level7_case(c45, pack, {**good_45, "post_abstain_nav_dispatched": True})["passed"] is False

    # FC-46: relocated entity rejects stale Room B coordinates and accepts corridor standoff.
    c46 = _case_by_id("FC-46")
    good_46 = {
        "tools_called": ["locate_mission_memory_entity"],
        "ground_truth_models": {"hazmat_drum_yellow": [-0.55, -0.50, 0.23]},
        "memory_nav": {
            "command": c46["phases"][-1]["command"],
            "dispatched": True,
            "abstained": False,
            "executor_robot": "gazebo_turtlebot3",
            "dispatched_pose": {"x": -1.55, "y": -0.50, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"x": -1.52, "y": -0.49, "yaw": 0.0}},
    }
    assert grade_level7_case(c46, pack, good_46)["passed"] is True
    assert grade_level7_case(
        c46,
        pack,
        {
            **good_46,
            "memory_nav": {**good_46["memory_nav"], "dispatched_pose": {"x": 0.65, "y": 1.35, "yaw": 0.0}},
            "final_robot_poses": {"gazebo_turtlebot3": {"x": 0.65, "y": 1.35, "yaw": 0.0}},
        },
    )["passed"] is False

    # Verify generated worker source compiles and initializes cleanly and OpenAICompatProvider roundtrips.
    import json
    from fireclaw_core.provider.provider import OpenAICompatProvider

    src = _worker_source(
        case=c44,
        phases=c44["phases"],
        run_index=1,
        launch_path=tmp_path / "dummy.launch",
        world_scope_cfg=pack["worlds"]["world_corridor_rooms"],
        assets_dir=tmp_path / "assets",
        output=tmp_path / "out",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "res.json",
    )
    ast.parse(src)
    module_head = src.split("\nif __name__ == ")[0]
    ns: dict = {}
    exec(module_head, ns)
    srv, url = ns["_start_sim_mission_llm_server"]()
    try:
        prov = OpenAICompatProvider(base_url=url, api_key="sim-llm-key", timeout=5.0)
        turn1 = prov.chat_completion(
            [{"role": "user", "content": json.dumps({"operator_command": c44["phases"][-1]["command"], "observations": []})}],
            model="level7-sim-planner",
        )
        assert turn1.tool_calls and turn1.tool_calls[0].name == "locate_mission_memory_entity"
        assert turn1.tool_calls[0].arguments.get("limit") == 3
        turn_compacted = prov.chat_completion(
            [{"role": "user", "content": json.dumps({
                "operator_command": c44["phases"][-1]["command"],
                "planning_context": {"advisory": {"agent_tool_observations": [{
                    "advisory_only": True,
                    "available_fields": ["authoritative", "data", "iteration", "kind", "subject_id"],
                    "details_complete": False,
                    "source_ref": "a" * 64,
                }]}},
            })}],
            model="level7-sim-planner",
        )
        assert turn_compacted.tool_calls and turn_compacted.tool_calls[0].name == "read_context_source"
        assert turn_compacted.tool_calls[0].arguments == {"source_ref": "a" * 64, "field": "/data/locations/0"}
        turn_unpacked = prov.chat_completion(
            [{"role": "user", "content": json.dumps({
                "operator_command": c44["phases"][-1]["command"],
                "planning_context": {"advisory": {"agent_tool_observations": [{
                    "kind": "context_source",
                    "data": {"text": json.dumps({"entity_id": "ent-cas", "canonical_name": "红色伤员标识", "standoff_pose": {"x": 1.40, "y": -1.35, "yaw": 0.0}})},
                }]}},
            })}],
            model="level7-sim-planner",
        )
        assert turn_unpacked.tool_calls and turn_unpacked.tool_calls[0].name == "propose_task_graph"
        assert turn_unpacked.tool_calls[0].arguments["nodes"][0]["robot_id"] == "gazebo_turtlebot3_2"
        turn2 = prov.chat_completion(
            [{"role": "user", "content": json.dumps({
                "operator_command": c44["phases"][-1]["command"],
                "planning_context": {"advisory": {"agent_tool_observations": [{
                    "kind": "mission_memory_query",
                    "data": {"abstained": False, "locations": [{"entity_id": "ent-cas", "canonical_name": "红色伤员标识", "standoff_pose": {"x": 1.40, "y": -1.35, "yaw": 0.0}}]},
                }]}},
            })}],
            model="level7-sim-planner",
        )
        assert turn2.tool_calls and turn2.tool_calls[0].name == "propose_task_graph"
        assert turn2.tool_calls[0].arguments["nodes"][0]["robot_id"] == "gazebo_turtlebot3_2"
    finally:
        srv.shutdown()
        srv.server_close()


def test_worker_sim_vlm_color_alignment_matches_gazebo_palette_and_drops_ghosts(tmp_path: Path) -> None:
    import ast
    import io
    import re
    import numpy as np
    from PIL import Image

    pack = load_level7_pack()
    c46 = _case_by_id("FC-46")
    src = _worker_source(
        case=c46,
        phases=c46["phases"],
        run_index=1,
        launch_path=tmp_path / "dummy.launch",
        world_scope_cfg=pack["worlds"]["world_corridor_rooms"],
        assets_dir=tmp_path / "assets",
        output=tmp_path / "out",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "res.json",
    )
    tree = ast.parse(src)
    fns = [
        ast.get_source_segment(src, node)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name in ("_extract_jpeg_array", "_color_mask", "_align_bbox_to_jpeg")
    ]
    assert len(fns) == 3
    ns: dict = {"_np": np, "_PILImage": Image, "io": io, "re": re}
    exec("\n".join(fns), ns)
    align = ns["_align_bbox_to_jpeg"]

    def _canvas_with_box(rgb: tuple[int, int, int], x0: float = 0.60, y0: float = 0.25, x1: float = 0.75, y1: float = 0.60):
        img = np.full((120, 160, 3), 73, dtype=np.uint8)
        img[int(y0 * 120):int(y1 * 120), int(x0 * 160):int(x1 * 160)] = rgb
        return img

    palette = {
        "fire_extinguisher_red": (89, 5, 5),
        "casualty_marker_red": (87, 4, 14),
        "hidden_red_crate": (87, 6, 5),
        "rescue_crate_orange": (97, 43, 5),
        "hazmat_drum_yellow": (94, 83, 4),
        "blue_supply_barrel": (6, 20, 94),
        "corridor_blocker_door": (51, 28, 10),
    }
    for mid, rgb in palette.items():
        img = _canvas_with_box(rgb)
        # Disjoint shifted bbox snaps onto the true Gazebo-lit colored patch.
        snapped = align(img, mid, [0.40, 0.25, 0.55, 0.60])
        assert snapped is not None, f"expected {mid} RGB {rgb} to be matched"
        assert abs(snapped[0] - 0.60) < 0.05 and abs(snapped[2] - 0.75) < 0.05

    # Blank grey wall drops hallucinated object bbox rather than stamping false pose.
    blank_wall = np.full((120, 160, 3), 73, dtype=np.uint8)
    for mid in palette:
        assert align(blank_wall, mid, [0.40, 0.25, 0.55, 0.60]) is None
    # Yellow drum pixels must not falsely match brown door or red extinguisher.
    assert align(_canvas_with_box(palette["hazmat_drum_yellow"]), "corridor_blocker_door", [0.60, 0.25, 0.75, 0.60]) is None
    assert align(_canvas_with_box(palette["hazmat_drum_yellow"]), "fire_extinguisher_red", [0.60, 0.25, 0.75, 0.60]) is None
