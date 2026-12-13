"""Tests for Level 7 multi-world, multi-prop, RGB-D Gazebo assets and clearances."""

from __future__ import annotations

import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from tools.simulation.curriculum_level7_fixtures import (
    export_level7_pack,
    has_clear_map_line_of_sight,
    load_level7_cases,
    load_level7_pack,
    map_clearance_at,
    prop_sdf_xml,
    world_xml_for,
)

ROOT = Path(__file__).resolve().parents[1]


def test_level7_fixtures_export_three_worlds_with_aligned_maps_and_clear_sightlines(tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    pytest.importorskip("yaml")
    destination = tmp_path / "level7-assets"
    manifest = export_level7_pack(destination)
    assert manifest["world_count"] == 3
    assert manifest["case_count"] == 16
    assert set(manifest["worlds"]) == {
        "world_hall_rgbd",
        "world_corridor_rooms",
        "world_storage_cluttered",
        "world_corridor_rooms_blocked",
    }

    pack = load_level7_pack()
    suite = load_level7_cases()
    assert [c["case_id"] for c in suite["cases"]] == [f"FC-{i:02d}" for i in range(31, 47)]

    for world_id, world in pack["worlds"].items():
        map_yaml = Path(manifest["worlds"][world_id]["map_yaml"])
        assert map_yaml.is_file()
        for rid, pose in world["initial_robot_poses"].items():
            clr = map_clearance_at(map_yaml, {"x": pose[0], "y": pose[1]})
            assert clr["passed"], f"Initial robot clearance failed for {world_id}/{rid}"
        world_root = ET.fromstring(Path(manifest["worlds"][world_id]["world"]).read_text(encoding="utf-8"))
        plugins = world_root.findall("world/plugin")
        assert len(plugins) == 2
        assert {p.findtext("robot_model") for p in plugins} == {"turtlebot3_burger", "turtlebot3_burger_2"}

    # Validate every goal and camera sightline across all 12 cases with dynamic model tracking.
    for case in suite["cases"]:
        wid = case["world_id"]
        mpath = Path(manifest["worlds"][wid]["map_yaml"])
        live_models = {k: list(v) for k, v in pack["worlds"][wid]["default_models"].items()}
        for phase in case["phases"]:
            for mut in phase.get("gazebo_mutations") or ():
                if mut["op"] == "delete_model":
                    live_models.pop(mut["model"], None)
                elif mut["op"] in {"spawn_model", "set_model_state"}:
                    live_models[mut["model"]] = list(mut["pose"])
            if phase.get("restart_with_world_models"):
                live_models.update({k: list(v) for k, v in phase["restart_with_world_models"].items()})
            subphases = phase.get("subphases") or (
                [phase] if ("goal" in phase or "expected_standoff_goal" in phase) else []
            )
            for sp in subphases:
                goal = sp.get("goal") or sp.get("expected_standoff_goal")
                assert goal is not None
                assert map_clearance_at(mpath, goal)["passed"], f"Clearance fail in {case['case_id']}"
                obs = sp.get("observe_model") or (sp.get("target_model") if sp.get("expected_standoff_goal") else None)
                if obs and obs != "corridor_blocker_door":
                    mpose = live_models.get(obs) or pack["models"][obs]["pose"]
                    assert has_clear_map_line_of_sight(
                        mpath, (goal["x"], goal["y"]), (mpose[0], mpose[1])
                    ), f"Sightline blocked in {case['case_id']}/{phase['phase_id']}"

    # Verify blocked world contains corridor_blocker_door and all dynamic SDF files exist.
    blocked_root = ET.fromstring(
        Path(manifest["worlds"]["world_corridor_rooms_blocked"]["world"]).read_text(encoding="utf-8")
    )
    assert blocked_root.find("world/model[@name='level7_corridor_blocker_door']") is not None
    assert (destination / "sdfs" / "occlusion_screen.sdf").is_file()
    disk_sdf = ET.fromstring((destination / "sdfs" / "occlusion_screen.sdf").read_text(encoding="utf-8"))
    assert disk_sdf.findtext("model[@name='level7_occlusion_screen']/pose") == "0.0 0.0 0.0 0 0 0"
    sdf_root = ET.fromstring(prop_sdf_xml("occlusion_screen", pack["models"]["occlusion_screen"], [0, 0, 0]))
    assert sdf_root.find("model[@name='level7_occlusion_screen']") is not None


def test_level7_launch_templates_forward_depth_camera_without_mutating_frozen_v1() -> None:
    rgbd_launch = (ROOT / "extensions/navigation-move-base/launch/fireclaw_rgbd_two_robot_world.launch").read_text(
        encoding="utf-8"
    )
    assert 'name="depth_camera" default="true"' in rgbd_launch
    assert "robot_instance.launch" in rgbd_launch
    robot_inst = (
        ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/launch/robot_instance.launch"
    ).read_text(encoding="utf-8")
    assert 'name="depth_camera" default="false"' in robot_inst
    assert "depth_camera:=$(arg depth_camera)" in robot_inst
    # Verify legacy frozen acceptance launch remains completely unmodified on disk.
    legacy = (ROOT / "extensions/navigation-move-base/launch/fireclaw_acceptance_world.launch").read_text(
        encoding="utf-8"
    )
    assert '<arg name="depth_camera"' not in legacy


def test_level7_occlusion_view_satisfies_geometric_depth_separation() -> None:
    pack = load_level7_pack()
    storage_view = next(v for v in pack["rgbd_views"] if v["view_id"] == "storage_r1_crate")
    cam_x, cam_y, _ = storage_view["pose"]
    occ_x, occ_y, _ = pack["models"]["occlusion_screen"]["pose"]
    tgt_x, tgt_y, _ = pack["models"]["hidden_red_crate"]["pose"]
    assert cam_x < occ_x < tgt_x
    assert abs(cam_y - occ_y) < 0.05
    assert (tgt_x - occ_x) > 0.50
    assert pack["models"]["occlusion_screen"]["size"][1] > pack["models"]["hidden_red_crate"]["size"][1]


@pytest.mark.parametrize("fault", ["unknown_world", "invalid_wall", "duplicate_view"])
def test_level7_invalid_fixtures_fail_closed(tmp_path: Path, fault: str) -> None:
    pack = load_level7_pack()
    if fault == "unknown_world":
        pack["rgbd_views"][0]["world_id"] = "nonexistent_world"
    elif fault == "invalid_wall":
        pack["worlds"]["world_corridor_rooms"]["walls"][0]["sx"] = -1.0
    else:
        pack["rgbd_views"][1]["view_id"] = pack["rgbd_views"][0]["view_id"]
    bad = tmp_path / "bad_fixtures.json"
    bad.write_text(json.dumps(pack), encoding="utf-8")
    with pytest.raises(ValueError):
        load_level7_pack(bad)
