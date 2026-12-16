"""Tool requirements must narrow live eligibility, never grant robot permission."""

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot, compare_vehicle_profile
from fireclaw_core.plugin.extension_loader import discover_fireclaw_extensions
from fireclaw_core.sensors.discovery import SensorMappingRule
from fireclaw_core.sensors.tool_matching import HardwareBindings, HardwareMatcher, SIGNALS, map_file_status

ROOT = Path(__file__).resolve().parents[1]
NAV = "fireclaw.navigation.move-base"
EXPLORE = "fireclaw.exploration.explore-lite"
VISION = "fireclaw.perception.rgb-vlm"
CONFIGS = {key: {"enabled": True} for key in (NAV, EXPLORE, VISION)}
TOOLS = ("navigate_to_point", "explore_unknown_area", "capture_scene")


@pytest.fixture
def profile():
    value = load_robot_capability_profile(ROOT / "examples/robot_profiles/gazebo_turtlebot3.toml")
    return replace(value, enabled_skills=TOOLS, llm_exposed_skills=TOOLS)


def matcher(profile, mode="simulation", configs=CONFIGS, active=None):
    discovery = discover_fireclaw_extensions([ROOT / "extensions"])
    return HardwareMatcher.bind(
        [item.manifest for item in discovery.candidates], mode=mode,
        profile=profile, configs=configs, active=active,
    )


def evidence(*, prefix="", publisher="/slam_gmapping", depth=False):
    roles = ["laser_scan", "odometry", "navigation_status", "rgb_image"]
    if depth:
        roles += ["depth_image", "camera_info"]
    rows = [
        {"topic": prefix + SIGNALS[role].topic, "message_type": SIGNALS[role].message_type,
         "sensor": SIGNALS[role].sensor, "status": "verified", "health_status": "healthy",
         "encoding": "32FC1" if role == "depth_image" else "rgb8", "frame_id": "laser"}
        for role in roles
    ]
    return dict(
        observations=rows,
        publishers={**{row["topic"]: [prefix + "/driver"] for row in rows}, "/map": [publisher]},
        subscribers=[prefix + "/cmd_vel"],
        types={"/map": "nav_msgs/OccupancyGrid", prefix + "/cmd_vel": "geometry_msgs/Twist"},
        pose={"x": 1.0, "y": 2.0, "yaw": 0.0, "frame_id": "map"},
    )


def tool(report, name):
    return next(item for item in report["tools"] if item["tool"] == name)


def test_live_mapping_and_static_navigation_use_different_requirements(profile):
    model = matcher(profile)
    live = model.evaluate(**evidence())
    assert set(live["matched_tools"]) == set(TOOLS)
    assert not live["motion_authorized"]
    static = model.evaluate(**evidence(publisher="/map_server"))
    assert set(static["matched_tools"]) == {"navigate_to_point", "capture_scene"}
    assert "map_source_mismatch" in tool(static, "explore_unknown_area")["reasons"]
    real = matcher(profile, mode="real").evaluate(**evidence())
    assert set(real["matched_tools"]) == {"navigate_to_point", "explore_unknown_area"}
    assert "real_mode_not_enabled" in tool(real, "capture_scene")["reasons"]
    real_static = matcher(profile, mode="real").evaluate(**evidence(publisher="/map_server"))
    assert real_static["matched_tools"] == ["navigate_to_point"]
    real_vision = matcher(
        profile,
        mode="real",
        configs={**CONFIGS, VISION: {"enabled": True, "real_observation_enabled": True, "depth_grounding_enabled": True}},
    )
    assert "capture_scene" not in real_vision.evaluate(**evidence())["matched_tools"]
    assert set(tool(real_vision.evaluate(**evidence()), "capture_scene")["missing_signals"]) == {
        "depth_image", "camera_info",
    }
    assert "capture_scene" in real_vision.evaluate(**evidence(depth=True))["matched_tools"]


@pytest.mark.parametrize("failure", [
    "missing_scan", "wrong_type", "stale", "no_grid", "no_pose", "bad_pose", "no_odom",
    "no_command", "wrong_command_type", "ambiguous_map", "ambiguous_scan", "no_status",
])
def test_incomplete_navigation_evidence_preserves_only_independent_vision(profile, failure):
    facts = evidence()
    scan, odom, status, _ = facts["observations"]
    if failure == "missing_scan":
        facts["observations"].remove(scan)
    elif failure == "wrong_type":
        scan["message_type"] = "sensor_msgs/PointCloud2"
    elif failure == "stale":
        scan["health_status"] = "stale"
    elif failure == "no_grid":
        facts["publishers"].pop("/map")
    elif failure == "no_pose":
        facts["pose"] = None
    elif failure == "bad_pose":
        facts["pose"]["x"] = float("nan")
    elif failure == "no_odom":
        facts["observations"].remove(odom)
    elif failure == "no_command":
        facts["subscribers"].clear()
    elif failure == "wrong_command_type":
        facts["types"]["/cmd_vel"] = "std_msgs/String"
    elif failure == "ambiguous_map":
        facts["publishers"]["/map"].append("/map_server")
    elif failure == "ambiguous_scan":
        facts["publishers"]["/scan"].append("/other_robot")
    elif failure == "no_status":
        facts["observations"].remove(status)
    assert matcher(profile).evaluate(**facts)["matched_tools"] == ["capture_scene"]


def test_required_depth_and_rgb_cannot_substitute_for_each_other(profile):
    model = matcher(profile, configs={**CONFIGS, VISION: {"enabled": True, "depth_grounding_enabled": True}})
    assert set(tool(model.evaluate(**evidence()), "capture_scene")["missing_signals"]) == {
        "depth_image", "camera_info",
    }
    facts = evidence(depth=True)
    assert "capture_scene" in model.evaluate(**facts)["matched_tools"]
    facts["observations"][3]["encoding"] = "32FC1"
    assert "capture_scene" not in model.evaluate(**facts)["matched_tools"]


def test_namespace_and_sensor_frame_are_enforced_even_if_another_scan_is_healthy(profile):
    second = replace(
        profile, sensor_discovery=replace(profile.sensor_discovery, topic_namespace="/robot2"),
        hardware=HardwareBindings(navigation={"scan_frame": "laser"}),
    )
    model = matcher(second, configs={**CONFIGS, NAV: {"enabled": True, "namespace": "robot2"}})
    assert model.evaluate(**evidence())["matched_tools"] == []
    facts = evidence(prefix="/robot2")
    assert "navigate_to_point" in model.evaluate(**facts)["matched_tools"]
    assert "explore_unknown_area" not in model.evaluate(**facts)["matched_tools"]
    facts["observations"][0]["frame_id"] = "wrong_laser"
    assert "navigate_to_point" not in model.evaluate(**facts)["matched_tools"]


def test_installer_does_not_treat_cloud_as_lidar_or_assume_a_projection(profile):
    cloud = {"topic": "/camera/points", "message_type": "sensor_msgs/PointCloud2",
             "kind": "point_cloud", "evidence": "message_received"}
    snapshot = VehicleHardwareSnapshot(
        discovery={"publishers": {"/scan": ["/laser"], "/camera/points": ["/camera"]}},
        report={"ros1": {"graph_available": True, "signals": [cloud]}},
    )
    deployment = SimpleNamespace(
        mode="real", plugin_paths=(ROOT / "extensions",), plugin_configs=CONFIGS,
        selected_plugin_ids=(NAV, "example.not-installed"),
    )

    def inspect(robot):
        return compare_vehicle_profile(snapshot, bindings={}, declared_capabilities=("navigation",),
                                       robot=robot, deployment=deployment)

    first = inspect(profile)
    assert first["navigation_input"]["status"] == "cloud_only"
    assert first["navigation_input"]["profile_lidar_3d_topics"] == []
    assert first["tool_matching"]["missing_plugins"] == ["example.not-installed"]
    assert "laser_scan" in tool(first["tool_matching"], "navigate_to_point")["missing_signals"]
    confirmed = SensorMappingRule("/camera/points", "sensor_msgs/PointCloud2", "lidar_3d",
                                  source="profile", confirmed=True)
    robot = replace(profile, sensor_discovery=replace(profile.sensor_discovery, rules=(confirmed,)))
    second = inspect(robot)
    assert second["navigation_input"]["profile_lidar_3d_topics"] == ["/camera/points"]
    assert second["tool_matching"]["matched_tools"] == []
    snapshot.report["ros1"]["signals"].append({
        "topic": "/scan", "message_type": "sensor_msgs/LaserScan", "kind": "laser_scan",
        "evidence": "message_received",
    })
    both = inspect(robot)
    assert both["navigation_input"]["status"] == "planar_scan"
    assert both["navigation_input"]["cloud_topics"] == ["/camera/points"]
    assert "laser_scan" not in tool(both["tool_matching"], "navigate_to_point")["missing_signals"]


def test_static_map_metadata_and_terrain_do_not_enable_online_exploration(profile, tmp_path):
    yaml = tmp_path / "building.yaml"
    yaml.write_text("image: floor.pgm\nresolution: 0.05\norigin: [0,0,0]\n")
    assert map_file_status(yaml) == "missing_image"
    (tmp_path / "floor.pgm").write_bytes(b"P5\n1 1\n255\n\xff")
    cfg = HardwareBindings.from_profile(
        {"robot": {}, "deployment": {"bindings": {"navigation": {"map_file": yaml.name}}}},
        tmp_path,
    )
    assert map_file_status(cfg.map_file) == "grid_files_present"
    known = matcher(replace(profile, hardware=cfg)).evaluate(**evidence())
    assert "static_map_configured" in tool(known, "explore_unknown_area")["reasons"]
    invalid = (replace(cfg, terrain="uneven"), replace(cfg, map_file=tmp_path / "cloud.pcd"))
    for hardware in invalid:
        assert matcher(replace(profile, hardware=hardware)).evaluate(**evidence())["matched_tools"] == [
            "capture_scene",
        ]


def test_authorized_plugin_and_tool_lists_only_narrow_hardware_choices(profile):
    robot = replace(profile, hardware=HardwareBindings(selected=(NAV,)))
    assert matcher(robot).evaluate(**evidence())["matched_tools"] == ["navigate_to_point"]
    assert matcher(robot, configs={NAV: {"enabled": False}}).evaluate(**evidence())["matched_tools"] == []
    assert matcher(replace(robot, enabled_skills=())).evaluate(**evidence())["matched_tools"] == []
    assert not matcher(robot, active={"navigate_to_point": "unrelated.plugin"}).tools


def test_unknown_requirements_fail_in_manifest_discovery_without_import(tmp_path):
    root = tmp_path / "test-plugin"
    root.mkdir()
    (root / "entrypoint.py").write_text("raise RuntimeError('must not import')")
    (root / "fireclaw.plugin.json").write_text(json.dumps({
        "id": "test.plugin", "api_version": "1", "entrypoint": "entrypoint.py",
        "hardware_requirements": {"action": {"runtime": "demo", "modes": ["real"], "signals": ["typo"]}},
    }))
    discovery = discover_fireclaw_extensions([root])
    assert not discovery.candidates and discovery.diagnostics


def test_projected_scan_requires_the_configured_converter_and_both_fresh_streams(profile):
    bindings = HardwareBindings(navigation={
        "projection_node": "/vehicle/projection", "projection_source_topic": "/roof/points",
    })
    model = matcher(replace(profile, hardware=bindings))
    facts = evidence()
    facts["observations"].append({
        "topic": "/roof/points", "message_type": "sensor_msgs/PointCloud2", "sensor": "lidar_3d",
        "status": "verified", "health_status": "healthy",
    })
    facts["publishers"]["/roof/points"] = ["/roof/lidar"]
    facts["subscribers"] = {"/cmd_vel": ["/driver"], "/roof/points": ["/vehicle/projection"]}
    wrong = model.evaluate(**facts)
    assert "projection_source_mismatch" in tool(wrong, "navigate_to_point")["reasons"]
    facts["publishers"]["/scan"] = ["/vehicle/projection"]
    assert set(model.evaluate(**facts)["matched_tools"]) == set(TOOLS)
    facts["observations"][-1]["health_status"] = "stale"
    assert model.evaluate(**facts)["matched_tools"] == ["capture_scene"]
    facts["observations"][-1]["health_status"] = "healthy"
    facts["subscribers"]["/roof/points"] = ["/other_vehicle"]
    assert model.evaluate(**facts)["matched_tools"] == ["capture_scene"]


@pytest.mark.parametrize("fields", [
    {"projection_source_topic": "/cloud"},
    {"projection_node": "/converter"},
    {"projection_node": "/converter", "projection_source_topic": "relative"},
])
def test_incomplete_projection_configuration_is_rejected(fields, tmp_path):
    with pytest.raises(ValueError):
        HardwareBindings.from_profile(
            {"robot": {}, "deployment": {"bindings": {"navigation": fields}}}, tmp_path,
        )
