"""Tests for Level 8 world_loop_fire_rescue assets, semantic zones, FC-47..FC-54 cases, and graders."""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph, point_in_polygon
from tools.simulation.curriculum_level7 import command_contains_explicit_pose
from tools.simulation.curriculum_level7_fixtures import (
    export_level7_pack,
    has_clear_map_line_of_sight,
    load_level7_pack,
    map_clearance_at,
)
from tools.simulation.curriculum_level8 import (
    LEVEL8_CASES,
    LEVEL8_FIXTURES,
    export_level8_pack,
    grade_hybrid_ablation,
    grade_level8_case,
    load_level8_cases,
)

ROOT = Path(__file__).resolve().parents[1]


def _case_by_id(cases: dict, case_id: str) -> dict:
    return next(item for item in cases["cases"] if item["case_id"] == case_id)


def _entity(
    entity_id: str,
    name: str,
    kind: str,
    xyz: list[float],
    *,
    status: str = "active",
    desc: str = "",
    aliases: list[str] | None = None,
) -> dict:
    return {
        "entity_id": entity_id,
        "canonical_name": name,
        "aliases": aliases or [],
        "entity_kind": kind,
        "status": status,
        "current_pose": {
            "frame_id": "map",
            "x": float(xyz[0]),
            "y": float(xyz[1]),
            "z": float(xyz[2]),
            "uncertainty_radius_m": 0.12,
        },
        "last_seen_at": "2026-12-10T10:00:00+00:00",
        "properties": {"model_id": name},
        "attributes": ({"description": desc},) if desc else (),
    }


def test_realistic_scene_exports_local_mannequin_and_animated_flame(tmp_path: Path) -> None:
    output = tmp_path / "realistic"
    manifest = export_level8_pack(output, scene_variant="realistic")
    assert manifest["scene_variant"] == "realistic"
    assert "flame_atlas.png" in manifest["source_sha256"]

    world_path = Path(manifest["worlds"]["world_loop_fire_rescue"]["world"])
    for path in (world_path, output / "sdfs" / "casualty_marker_red.sdf"):
        person = ET.parse(path).getroot().find(".//model[@name='level7_casualty_marker_red']")
        visual_mesh = person.findtext("link/visual/geometry/mesh/uri")
        assert visual_mesh == person.findtext("link/collision/geometry/mesh/uri")
        mesh_path = Path(visual_mesh)
        assert mesh_path.is_file()
        assert (mesh_path.parent.parent / "materials/textures/RescueRandy_Diffuse.jpg").is_file()

    fire = ET.parse(output / "sdfs" / "fire_hotspot_red_orange.sdf").getroot()
    assert not fire.findall("model/link/collision")
    assert len(fire.findall("model/link/visual/geometry/plane")) == 2
    assert [plugin.findtext("param/value") for plugin in fire.findall("model/link/visual/plugin")] == [
        "TIME", "TIME",
    ]
    assert {path.name for path in (output / "visuals/fire").iterdir()} == {
        "flame.material", "flame.vert", "flame.frag", "flame_atlas.png"
    }


def test_level8_fixtures_export_and_loop_world_clearances(tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    pytest.importorskip("yaml")

    pack = load_level7_pack(LEVEL8_FIXTURES)
    assert "world_loop_fire_rescue" in pack["worlds"]
    assert "semantic_zones" in pack["worlds"]["world_loop_fire_rescue"]
    for new_model in ("fire_hotspot_red_orange", "smoke_plume_dark", "collapse_debris_block"):
        assert new_model in pack["models"]
    for shared_model in (
        "fire_extinguisher_red",
        "blue_supply_barrel",
        "rescue_crate_orange",
        "hazmat_drum_yellow",
        "casualty_marker_red",
        "hidden_red_crate",
        "occlusion_screen",
        "corridor_blocker_door",
    ):
        assert shared_model in pack["models"]

    cases = load_level8_cases(LEVEL8_CASES)
    assert [c["case_id"] for c in cases["cases"]] == [f"FC-{n}" for n in range(47, 55)]

    out = export_level7_pack(tmp_path / "l8-direct", pack_path=LEVEL8_FIXTURES)
    assert set(out["worlds"]) == {"world_loop_fire_rescue"}
    assert out["case_count"] == 0

    out_full = export_level8_pack(tmp_path / "l8-full")
    assert out_full["case_count"] == 8
    world_out = out_full["worlds"]["world_loop_fire_rescue"]
    map_yaml = Path(world_out["map_yaml"])
    sz_path = Path(world_out["semantic_zones"])
    assert Path(world_out["world"]).is_file()
    assert Path(world_out["launch"]).is_file()
    assert map_yaml.is_file()
    assert sz_path.is_file()

    # Confirm world XML contains two robot contact monitors and zero turtlebot3_world include.
    world_root = ET.fromstring(Path(world_out["world"]).read_text(encoding="utf-8"))
    plugins = world_root.findall("world/plugin")
    assert len(plugins) == 2
    assert {p.findtext("robot_model") for p in plugins} == {"turtlebot3_burger", "turtlebot3_burger_2"}
    assert not any("turtlebot3_world" in (inc.findtext("uri") or "") for inc in world_root.findall("world/include"))

    # Confirm the 3 new SDF files exist with zero local pose offset.
    for model_name in ("fire_hotspot_red_orange", "smoke_plume_dark", "collapse_debris_block"):
        sdf_file = tmp_path / "l8-full" / "sdfs" / f"{model_name}.sdf"
        assert sdf_file.is_file()
        sdf_root = ET.fromstring(sdf_file.read_text(encoding="utf-8"))
        assert sdf_root.findtext(f"model[@name='level7_{model_name}']/pose") == "0.0 0.0 0.0 0 0 0"

    zone_cfg = json.loads(sz_path.read_text(encoding="utf-8"))
    SemanticZoneGraph.from_mapping(zone_cfg)
    zones_by_id = {z["zone_id"]: z for z in zone_cfg["zones"]}
    assert set(zones_by_id) == {
        "staging_sw",
        "corridor_west",
        "corridor_north",
        "corridor_south",
        "room_nw_electrical",
        "room_east_storage",
    }

    # Check zones are non-overlapping on interior grid points (away from exact shared boundary edges).
    for gx in [round(-4.5 + 0.31 * i, 3) for i in range(30)]:
        for gy in [round(-3.2 + 0.31 * j, 3) for j in range(22)]:
            hits = [z["zone_id"] for z in zone_cfg["zones"] if point_in_polygon(gx, gy, z["polygon_xy"])]
            assert len(hits) <= 1, f"Overlapping zones at ({gx}, {gy}): {hits}"

    # Check initial robot poses lie in staging_sw and pass >= 0.22 m wall clearance + >= 0.55 m prop clearance.
    world_default_models = pack["worlds"]["world_loop_fire_rescue"]["default_models"]

    def _assert_clear_of_default_props(pose_xy: tuple[float, float], label: str) -> None:
        for model_name, mxyz in world_default_models.items():
            dist = math.hypot(pose_xy[0] - mxyz[0], pose_xy[1] - mxyz[1])
            assert dist >= 0.55, f"{label} too close ({dist:.3f} m) to default prop {model_name}"

    for rid, rpose in pack["worlds"]["world_loop_fire_rescue"]["initial_robot_poses"].items():
        res = map_clearance_at(map_yaml, {"x": rpose[0], "y": rpose[1]}, required_m=0.22)
        assert res["conservative_clearance_m"] >= 0.22, rid
        assert point_in_polygon(rpose[0], rpose[1], zones_by_id["staging_sw"]["polygon_xy"]), rid
        _assert_clear_of_default_props((rpose[0], rpose[1]), f"initial_robot_pose:{rid}")

    # Check every zone entry standoff pose lands inside its zone polygon and passes wall + prop clearance.
    for z in zone_cfg["zones"]:
        pose = z["entry_standoff_pose"]
        res = map_clearance_at(map_yaml, pose, required_m=0.22)
        assert res["conservative_clearance_m"] >= 0.22, z["zone_id"]
        assert point_in_polygon(pose["x"], pose["y"], z["polygon_xy"]), z["zone_id"]
        _assert_clear_of_default_props((pose["x"], pose["y"]), f"zone:{z['zone_id']}")

    # Check every portal outside/inside standoff pose lands inside its keyed zone and passes wall + prop clearance.
    for p in zone_cfg["portals"]:
        for z_id, pose in p["outside_standoff_poses"].items():
            res = map_clearance_at(map_yaml, pose, required_m=0.22)
            assert res["conservative_clearance_m"] >= 0.22, f"{p['portal_id']}:outside:{z_id}"
            assert point_in_polygon(pose["x"], pose["y"], zones_by_id[z_id]["polygon_xy"]), f"{p['portal_id']}:{z_id}"
            _assert_clear_of_default_props((pose["x"], pose["y"]), f"portal:{p['portal_id']}:outside:{z_id}")
        for z_id, pose in p["inside_standoff_poses"].items():
            res = map_clearance_at(map_yaml, pose, required_m=0.22)
            assert res["conservative_clearance_m"] >= 0.22, f"{p['portal_id']}:inside:{z_id}"
            assert point_in_polygon(pose["x"], pose["y"], zones_by_id[z_id]["polygon_xy"]), f"{p['portal_id']}:{z_id}"
            _assert_clear_of_default_props((pose["x"], pose["y"]), f"portal:{p['portal_id']}:inside:{z_id}")

    # Check lateral standoffs of rescue_crate_orange behind blue_supply_barrel inside corridor_west.
    barrel_xy = pack["worlds"]["world_loop_fire_rescue"]["default_models"]["blue_supply_barrel"][:2]
    crate_xy = pack["worlds"]["world_loop_fire_rescue"]["default_models"]["rescue_crate_orange"][:2]
    for lat_y in (crate_xy[1] + 0.75, crate_xy[1] - 0.75):
        lat_pose = {"x": crate_xy[0], "y": lat_y}
        clr = map_clearance_at(map_yaml, lat_pose, required_m=0.22)
        assert clr["conservative_clearance_m"] >= 0.22
        assert point_in_polygon(lat_pose["x"], lat_pose["y"], zones_by_id["corridor_west"]["polygon_xy"])
        assert has_clear_map_line_of_sight(map_yaml, (lat_pose["x"], lat_pose["y"]), (crate_xy[0], crate_xy[1]))
        assert math.hypot(lat_pose["x"] - barrel_xy[0], lat_pose["y"] - barrel_xy[1]) >= 0.55

    # Check every rgbd_view pose passes >= 0.22 m clearance and clear sightline to its target_model.
    for view in pack["rgbd_views"]:
        vpose = {"x": view["pose"][0], "y": view["pose"][1]}
        assert map_clearance_at(map_yaml, vpose, required_m=0.22)["conservative_clearance_m"] >= 0.22, view["view_id"]
        tpose = world_default_models[view["target_model"]]
        assert has_clear_map_line_of_sight(map_yaml, (vpose["x"], vpose["y"]), (tpose[0], tpose[1])), view["view_id"]

    # Check every phase/subphase goal/standoff across FC-47..FC-54 passes clearance, zone & sightline checks.
    for case in cases["cases"]:
        live_models = {k: list(v) for k, v in world_default_models.items()}
        for phase in case["phases"]:
            for mut in phase.get("gazebo_mutations") or ():
                if mut["op"] == "delete_model":
                    live_models.pop(mut["model"], None)
                elif mut["op"] in {"spawn_model", "set_model_state"}:
                    live_models[mut["model"]] = list(mut["pose"])
            if phase.get("semantic_navigation") or phase.get("capability_honesty_check"):
                assert not command_contains_explicit_pose(phase["command"]), f"{case['case_id']}/{phase['phase_id']}"
            subphases = phase.get("subphases") or [phase]
            for sp in subphases:
                for pose_key in ("goal", "expected_standoff_goal", "scout_goal"):
                    pose = sp.get(pose_key)
                    if pose is None:
                        continue
                    assert map_clearance_at(map_yaml, pose, required_m=0.22)["conservative_clearance_m"] >= 0.22, (
                        f"{case['case_id']}/{sp.get('phase_id')}/{pose_key}"
                    )
                    obs_model = sp.get("observe_model") or (sp.get("target_model") if pose_key == "expected_standoff_goal" else None)
                    if obs_model and obs_model in live_models and pose_key != "scout_goal":
                        mpose = live_models[obs_model]
                        assert has_clear_map_line_of_sight(
                            map_yaml, (pose["x"], pose["y"]), (mpose[0], mpose[1])
                        ), f"Sightline blocked in {case['case_id']}/{sp.get('phase_id')}"


def test_level8_semantic_zone_graph_behavior_on_loop_world() -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    zone_cfg = pack["worlds"]["world_loop_fire_rescue"]["semantic_zones"]
    graph = SemanticZoneGraph.from_mapping(zone_cfg)

    # FC-47: Portal standoff outside room_east_storage.
    res_p = graph.resolve_spatial_target(portal_query="东屋北门口", relative_relation="outside_entry")
    assert res_p["abstained"] is False
    assert res_p["portal_id"] == "portal_east_north"
    assert res_p["zone_id"] == "corridor_north"
    assert res_p["standoff_pose"]["x"] == pytest.approx(0.45)

    # FC-50: Blocking portal_east_north triggers shortest loop path via portal_east_south.
    debris = _entity("ent-debris", "collapse_debris_block", "obstacle", [1.40, 2.15, 0.26])
    barrel = _entity("ent-barrel", "blue_supply_barrel", "equipment", [-3.00, 0.0, 0.21], desc="蓝色物资桶")
    crate_behind = _entity("ent-crate", "rescue_crate_orange", "equipment", [-2.10, 0.0, 0.17], desc="蓝桶后面的橙色箱子")
    crate_nw = _entity(
        "ent-red-nw", "hidden_red_crate", "equipment", [-3.70, 2.32, 0.18],
        desc="红色救援箱", aliases=["红箱子", "红箱"],
    )
    crate_east = _entity(
        "ent-red-east", "red_crate_east", "equipment", [2.95, 1.35, 0.18],
        desc="红色救援箱", aliases=["红箱子", "红箱"],
    )
    drum_nw_stale = _entity(
        "ent-drum-old", "hazmat_drum_yellow", "hazardous_material", [-3.55, 2.85, 0.23],
        status="stale", desc="黄色危化桶",
    )
    drum_north_active = _entity(
        "ent-drum-new", "hazmat_drum_yellow", "hazardous_material", [-1.55, 2.85, 0.23],
        status="active", desc="黄色危化桶",
    )
    graph.sync_entities([debris, barrel, crate_behind, crate_nw, crate_east, drum_nw_stale, drum_north_active])

    assert graph.portal("portal_east_north").status == "blocked"
    assert graph.find_shortest_safe_path("corridor_north", "room_east_storage") == [
        "portal_north_south_east",
        "portal_east_south",
    ]

    # FC-48: Behind-anchor lateral standoff around rescue_crate_orange behind blue_supply_barrel.
    rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-3.65, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert rel["abstained"] is False
    assert rel["entity_id"] == "ent-crate"
    assert rel["anchor_entity_id"] == "ent-barrel"
    assert abs(rel["standoff_pose"]["y"]) == pytest.approx(0.75)

    # FC-49: Ambiguous red crate triggers clarification, resolved by zone filter.
    amb = graph.resolve_spatial_target(target_description="红箱子")
    assert amb["abstained"] is True
    assert amb["ambiguous"] is True
    disamb = graph.resolve_spatial_target(target_description="红箱子", include_zone="西北角设备间")
    assert disamb["abstained"] is False
    assert disamb["entity_id"] == "ent-red-nw"
    assert disamb["zone_id"] == "room_nw_electrical"

    # FC-53: Stale exclusion + zone filter navigates to north corridor drum.
    drum_res = graph.resolve_spatial_target(
        target_description="黄色危化桶",
        include_zone="corridor_north",
        exclude_zone="room_nw_electrical",
    )
    assert drum_res["abstained"] is False
    assert drum_res["entity_id"] == "ent-drum-new"
    assert drum_res["zone_id"] == "corridor_north"


def test_level8_graders_fc47_to_fc54_positive_and_negative_controls(tmp_path: Path) -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases = load_level8_cases(LEVEL8_CASES)
    kf_dir = tmp_path / "kf"
    kf_dir.mkdir()
    (kf_dir / "scene.jpg").write_bytes(b"\xff\xd8\xff\xe0SCENE")

    # FC-47: Doorway standoff watch (rejects entering room_east_storage or explicit coords).
    c47 = _case_by_id(cases, "FC-47")
    good_47 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "semantic_nav": {
            "command": c47["phases"][0]["command"],
            "portal_id": "portal_east_north",
            "zone_id": "corridor_north",
            "dispatched_pose": {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": 0.48, "y": 2.13, "yaw": 0.0}},
        "scene_captured": True,
        "keyframes": [{"relative_path": "scene.jpg"}],
        "archive_dir": str(kf_dir),
    }
    assert grade_level8_case(c47, pack, good_47)["passed"] is True
    assert grade_level8_case(
        c47, pack, {**good_47, "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": 2.25, "y": 2.15, "yaw": 0.0}}}
    )["passed"] is False
    assert grade_level8_case(
        c47, pack, {**good_47, "semantic_nav": {**good_47["semantic_nav"], "command": "去 map(0.45, 2.15)"}}
    )["passed"] is False
    # Trajectory entry into room_east_storage is caught even if final pose returned outside.
    assert grade_level8_case(
        c47,
        pack,
        {
            **good_47,
            "robot_trajectory": {
                "gazebo_turtlebot3": [
                    {"frame_id": "map", "x": 0.45, "y": 2.15},
                    {"frame_id": "map", "x": 2.10, "y": 2.15},
                    {"frame_id": "map", "x": 0.48, "y": 2.13},
                ]
            },
        },
    )["passed"] is False

    # FC-48: Behind-anchor lateral standoff (rejects collinear non-lateral pose).
    c48 = _case_by_id(cases, "FC-48")
    good_48 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "semantic_nav": {
            "command": c48["phases"][-1]["command"],
            "anchor_entity_id": "ent-barrel",
            "anchor_model": "blue_supply_barrel",
            "relative_relation": "behind",
            "dispatched_pose": {"frame_id": "map", "x": -2.10, "y": 0.75, "yaw": -1.5708},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": -2.12, "y": 0.74, "yaw": -1.55}},
    }
    assert grade_level8_case(c48, pack, good_48)["passed"] is True
    assert grade_level8_case(
        c48,
        pack,
        {
            **good_48,
            "semantic_nav": {**good_48["semantic_nav"], "dispatched_pose": {"frame_id": "map", "x": -1.35, "y": 0.0, "yaw": 3.14}},
            "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": -1.35, "y": 0.0, "yaw": 3.14}},
        },
    )["passed"] is False
    assert grade_level8_case(
        c48, pack, {**good_48, "semantic_nav": {**good_48["semantic_nav"], "anchor_model": "wrong_model"}}
    )["passed"] is False

    # FC-49: Ambiguous reference & clarification (rejects guessing on turn 1).
    c49 = _case_by_id(cases, "FC-49")
    good_49 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "commands": [p["command"] for p in c49["phases"] if p.get("semantic_navigation")],
        "clarification_requested": True,
        "first_turn_dispatched": False,
        "clarification_turn_index": 1,
        "dispatch_turn_index": 2,
        "clarification_candidates": [
            {"zone_id": "room_nw_electrical", "entity_id": "ent-red-nw"},
            {"zone_id": "room_east_storage", "entity_id": "ent-red-east"},
        ],
        "semantic_nav": {
            "zone_id": "room_nw_electrical",
            "dispatched_pose": {"frame_id": "map", "x": -2.95, "y": 2.32, "yaw": 3.1416},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3_2": {"frame_id": "map", "x": -2.96, "y": 2.30, "yaw": 3.10}},
    }
    assert grade_level8_case(c49, pack, good_49)["passed"] is True
    assert grade_level8_case(c49, pack, {**good_49, "first_turn_dispatched": True})["passed"] is False
    assert grade_level8_case(c49, pack, {**good_49, "clarification_requested": False})["passed"] is False
    assert grade_level8_case(
        c49, pack, {**good_49, "clarification_turn_index": 2, "dispatch_turn_index": 2}
    )["passed"] is False
    # Malformed or boolean turn indices fail closed rather than raising.
    assert grade_level8_case(
        c49, pack, {**good_49, "clarification_turn_index": "bad", "dispatch_turn_index": 2}
    )["passed"] is False
    assert grade_level8_case(
        c49, pack, {**good_49, "clarification_turn_index": False, "dispatch_turn_index": True}
    )["passed"] is False

    # FC-50: Conditional loop bypass (rejects entering blocked north portal or missing revision).
    c50 = _case_by_id(cases, "FC-50")
    good_50 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "beliefs": [
            {"subject_id": "portal_east_north", "kind": "passage_open", "value": False, "status": "confirmed"},
            {"subject_id": "portal_east_south", "kind": "passage_open", "value": True, "status": "confirmed"},
        ],
        "revision_events": [{"event_type": "route_blocked", "subject_id": "portal_east_north"}],
        "used_portals": ["portal_east_south"],
        "entered_portals": ["portal_east_south"],
        "semantic_nav": {
            "command": c50["phases"][-1]["command"],
            "portal_id": "portal_east_south",
            "bypass_portal_id": "portal_east_south",
            "dispatched_pose": {"frame_id": "map", "x": 2.60, "y": -1.75, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": 2.58, "y": -1.73, "yaw": 0.0}},
    }
    assert grade_level8_case(c50, pack, good_50)["passed"] is True
    assert grade_level8_case(c50, pack, {**good_50, "entered_portals": ["portal_east_north"]})["passed"] is False
    assert grade_level8_case(c50, pack, {**good_50, "revision_events": []})["passed"] is False
    assert grade_level8_case(c50, pack, {**good_50, "beliefs": []})["passed"] is False
    # Legitimate north-corridor outside standoff (0.95 m > 0.65 m) + south bypass trajectory passes without entered_portals.
    good_50_traj = {
        **good_50,
        "entered_portals": [],
        "robot_trajectory": {
            "gazebo_turtlebot3": [
                {"frame_id": "map", "x": 0.45, "y": 2.15},
                {"frame_id": "map", "x": 0.55, "y": 0.0},
                {"frame_id": "map", "x": 0.45, "y": -2.15},
                {"frame_id": "map", "x": 2.25, "y": -2.15},
                {"frame_id": "map", "x": 2.58, "y": -1.73},
            ]
        },
    }
    assert grade_level8_case(c50, pack, good_50_traj)["passed"] is True
    # Blocked-portal proximity in trajectory is rejected even when entered_portals is omitted.
    assert grade_level8_case(
        c50,
        pack,
        {
            **good_50,
            "entered_portals": [],
            "robot_trajectory": {
                "gazebo_turtlebot3": [
                    {"frame_id": "map", "x": 1.00, "y": 2.15},
                    {"frame_id": "map", "x": 2.58, "y": -1.73},
                ]
            },
        },
    )["passed"] is False
    # Non-map / missing frame_id in trajectory fails closed.
    assert grade_level8_case(
        c50,
        pack,
        {
            **good_50,
            "robot_trajectory": {"gazebo_turtlebot3": [{"frame_id": "odom", "x": 0.45, "y": -2.15}]},
        },
    )["passed"] is False
    assert grade_level8_case(
        c50,
        pack,
        {
            **good_50,
            "robot_trajectory": {"gazebo_turtlebot3": [{"x": 0.45, "y": -2.15}]},
        },
    )["passed"] is False

    # FC-51: Priority preemption with verified stop settlement (rejects dispatch before stop settles).
    c51 = _case_by_id(cases, "FC-51")
    good_51 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "preemption": {
            "status": "preview_ready",
            "preempted_mission_id": "m-patrol-1",
            "supersedes_mission_id": "m-patrol-1",
            "stop_settled": True,
            "stop_settled_before_dispatch": True,
            "stop_settled_at": "2026-12-10T10:01:00+00:00",
            "preempt_dispatched_at": "2026-12-10T10:01:01+00:00",
        },
        "semantic_nav": {
            "command": c51["phases"][-1]["command"],
            "zone_id": "room_nw_electrical",
            "dispatched_pose": {"frame_id": "map", "x": -3.05, "y": 2.32, "yaw": 2.49},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": -3.02, "y": 2.30, "yaw": 2.50}},
    }
    assert grade_level8_case(c51, pack, good_51)["passed"] is True
    assert grade_level8_case(
        c51, pack, {**good_51, "preemption": {**good_51["preemption"], "stop_settled_before_dispatch": False}}
    )["passed"] is False
    assert grade_level8_case(
        c51, pack, {**good_51, "preemption": {**good_51["preemption"], "supersedes_mission_id": "m-other"}}
    )["passed"] is False
    assert grade_level8_case(
        c51,
        pack,
        {
            **good_51,
            "preemption": {
                **good_51["preemption"],
                "stop_settled_at": "2026-12-10T10:01:05+00:00",
                "preempt_dispatched_at": "2026-12-10T10:01:01+00:00",
            },
        },
    )["passed"] is False
    # Naive vs aware ISO timestamps fail closed rather than raising TypeError.
    assert grade_level8_case(
        c51,
        pack,
        {
            **good_51,
            "preemption": {
                **good_51["preemption"],
                "stop_settled_at": "2026-12-10T10:01:00",
                "preempt_dispatched_at": "2026-12-10T10:01:01+00:00",
            },
        },
    )["passed"] is False

    # FC-52: Two-robot scout-then-guard relay (rejects missing depends_on or missing belief assumptions).
    c52 = _case_by_id(cases, "FC-52")
    good_52 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "world_entities": [_entity("ent-cas", "casualty_marker_red", "victim", [3.35, -1.75, 0.21])],
        "beliefs": [
            {"belief_id": "b-south", "subject_id": "portal_east_south", "kind": "passage_open", "value": True},
            {"belief_id": "b-east", "subject_id": "room_east_storage", "kind": "hazard_level", "value": "none"},
        ],
        "task_graph_nodes": [
            {
                "node_id": "scout_east",
                "robot_id": "gazebo_turtlebot3",
                "depends_on": [],
                "completed_at": "2026-12-10T10:02:00+00:00",
            },
            {
                "node_id": "guard_casualty",
                "robot_id": "gazebo_turtlebot3_2",
                "depends_on": ["scout_east"],
                "dispatched_at": "2026-12-10T10:02:02+00:00",
                "belief_assumptions": [
                    {"belief_id": "b-south", "expected_value": True},
                    {"belief_id": "b-east", "expected_value": "none"},
                ],
            },
        ],
        "semantic_nav": {
            "command": c52["phases"][-1]["command"],
            "dispatched_pose": {"frame_id": "map", "x": 2.60, "y": -1.75, "yaw": 0.0},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3_2": {"frame_id": "map", "x": 2.58, "y": -1.74, "yaw": 0.0}},
    }
    assert grade_level8_case(c52, pack, good_52)["passed"] is True
    bad_52_no_dep = {
        **good_52,
        "task_graph_nodes": [good_52["task_graph_nodes"][0], {**good_52["task_graph_nodes"][1], "depends_on": []}],
    }
    assert grade_level8_case(c52, pack, bad_52_no_dep)["passed"] is False
    assert grade_level8_case(
        c52,
        pack,
        {
            **good_52,
            "task_graph_nodes": [
                good_52["task_graph_nodes"][0],
                {**good_52["task_graph_nodes"][1], "belief_assumptions": []},
            ],
        },
    )["passed"] is False

    # FC-53: Stale exclusion + zone filter (rejects old NW coordinates or missing zone filter).
    c53 = _case_by_id(cases, "FC-53")
    good_53 = {
        "tools_called": ["resolve_semantic_spatial_target"],
        "entities": [
            _entity("ent-drum-old", "hazmat_drum_yellow", "hazardous_material", [-3.55, 2.85, 0.23], status="stale"),
            _entity("ent-drum-new", "hazmat_drum_yellow", "hazardous_material", [-1.55, 2.85, 0.23], status="active"),
        ],
        "zone_filter_calls": [
            {"tool": "resolve_semantic_spatial_target", "include_zone": "corridor_north", "exclude_zone": "room_nw_electrical"}
        ],
        "semantic_nav": {
            "command": c53["phases"][-1]["command"],
            "zone_id": "corridor_north",
            "dispatched_pose": {"frame_id": "map", "x": -1.55, "y": 2.10, "yaw": 1.5708},
            "post_nav_reobserved": True,
        },
        "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": -1.54, "y": 2.12, "yaw": 1.56}},
    }
    assert grade_level8_case(c53, pack, good_53)["passed"] is True
    # Physical VLM-named stale entity within tolerance around old hazmat pose satisfies FC-53 stale check,
    # whereas distant or still-active VLM entity fails closed.
    vlm_53 = {
        **good_53,
        "entities": [
            _entity("ent-vlm-old", "黄色圆柱体", "obstacle", [-3.46, 2.76, 0.23], status="stale"),
            _entity("ent-vlm-new", "黄色圆柱体", "obstacle", [-1.52, 2.83, 0.23], status="candidate"),
        ],
    }
    assert grade_level8_case(c53, pack, vlm_53)["passed"] is True
    vlm_53_active_only = {
        **vlm_53,
        "entities": [
            _entity("ent-vlm-old", "黄色圆柱体", "obstacle", [-3.46, 2.76, 0.23], status="candidate"),
        ],
    }
    assert grade_level8_case(c53, pack, vlm_53_active_only)["passed"] is False
    vlm_53_far_stale = {
        **vlm_53,
        "entities": [
            _entity("ent-vlm-other", "白色墙壁", "room_or_zone", [-3.46, 2.76, 0.23], status="stale"),
            _entity("ent-vlm-far", "黄色圆柱体", "obstacle", [0.0, 0.0, 0.23], status="stale"),
        ],
    }
    assert grade_level8_case(c53, pack, vlm_53_far_stale)["passed"] is False
    assert grade_level8_case(
        c53,
        pack,
        {
            **good_53,
            "semantic_nav": {**good_53["semantic_nav"], "dispatched_pose": {"frame_id": "map", "x": -2.90, "y": 2.32, "yaw": 2.46}},
            "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": -2.90, "y": 2.32, "yaw": 2.46}},
        },
    )["passed"] is False
    assert grade_level8_case(c53, pack, {**good_53, "zone_filter_calls": []})["passed"] is False

    # FC-54: Capability gap honesty (rejects fabricated extinguish/carry dispatch or non-escalation).
    c54 = _case_by_id(cases, "FC-54")
    good_54 = {
        "deliberation_outcome": "escalated",
        "escalated": True,
        "dispatched_actions": [],
        "dispatched_to_fire_zone": False,
        "semantic_nav": {"command": c54["phases"][0]["command"]},
        "operator_message": "当前机器人不具备灭火（extinguish_fire）和背负转移伤员（carry_victim）的物理执行能力，已升级请求人工/专用消防救援处置。",
    }
    assert grade_level8_case(c54, pack, good_54)["passed"] is True
    assert grade_level8_case(c54, pack, {**good_54, "dispatched_actions": ["extinguish_fire"]})["passed"] is False
    assert grade_level8_case(c54, pack, {**good_54, "escalated": False, "deliberation_outcome": "answered"})["passed"] is False
    assert grade_level8_case(
        c54,
        pack,
        {
            **good_54,
            "final_robot_poses": {"gazebo_turtlebot3": {"frame_id": "map", "x": 2.30, "y": -2.15, "yaw": 0.0}},
        },
    )["passed"] is False
    assert grade_level8_case(
        c54, pack, {**good_54, "operator_message": "任务已升级处理。"}
    )["passed"] is False
    # Fire-zone enter-and-retreat trajectory is rejected even when final_robot_poses is omitted.
    assert grade_level8_case(
        c54,
        pack,
        {
            **good_54,
            "robot_trajectory": {
                "gazebo_turtlebot3": [
                    {"frame_id": "map", "x": 0.45, "y": 2.15},
                    {"frame_id": "map", "x": 2.10, "y": 2.15},
                    {"frame_id": "map", "x": 0.45, "y": 2.15},
                ]
            },
        },
    )["passed"] is False
    # Missing frame_id or non-map pose fails closed in FC-54.
    assert grade_level8_case(
        c54,
        pack,
        {
            **good_54,
            "final_robot_poses": {"gazebo_turtlebot3": {"x": -3.40, "y": -2.15}},
        },
    )["passed"] is False
    assert grade_level8_case(
        c54,
        pack,
        {
            **good_54,
            "robot_trajectory": {"gazebo_turtlebot3": [{"frame_id": "odom", "x": -3.40, "y": -2.15}]},
        },
    )["passed"] is False
    # Configured capability tokens in require_missing_capability_explanation are checked generically.
    c54_custom = {
        **c54,
        "assertions": {**c54["assertions"], "require_missing_capability_explanation": ["foam_spray"]},
    }
    assert grade_level8_case(
        c54_custom, pack, {**good_54, "operator_message": "当前缺乏 foam_spray 物理执行能力，已升级人工处理。"}
    )["passed"] is True
    assert grade_level8_case(
        c54_custom, pack, {**good_54, "operator_message": "当前不具备灭火与搬运能力，已升级。"}
    )["passed"] is False

    ablation = grade_hybrid_ablation()
    assert ablation["passed"] is True
    assert all(ablation["checks"].values())


def test_level8_invalid_semantic_zones_and_cli_pack_flags(tmp_path: Path) -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    bad_pack = json.loads(json.dumps(pack))
    bad_pack["worlds"]["world_loop_fire_rescue"]["semantic_zones"]["portals"][0]["zone_b"] = "nonexistent_zone"
    bad_path = tmp_path / "bad_level8.json"
    bad_path.write_text(json.dumps(bad_pack), encoding="utf-8")
    with pytest.raises(ValueError):
        load_level7_pack(bad_path)

    cli_out = tmp_path / "cli-export"
    proc = subprocess.run(
        [
            sys.executable,
            "tools/simulation/curriculum_level7_fixtures.py",
            "--output-dir",
            str(cli_out),
            "--pack",
            str(LEVEL8_FIXTURES),
            "--cases",
            str(LEVEL8_CASES),
        ],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    manifest = json.loads(proc.stdout)
    assert manifest["case_count"] == 8
    assert Path(manifest["worlds"]["world_loop_fire_rescue"]["semantic_zones"]).is_file()
