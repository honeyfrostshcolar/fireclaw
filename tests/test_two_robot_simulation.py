from __future__ import annotations

import importlib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.execution.runtime_config import create_robot_adapter
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.ros.ros1_config import parse_ros1_adapter_config

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ID = "fireclaw.navigation.move-base"
SECOND_ADAPTER = ROOT / "examples/ros1_configs/gazebo_turtlebot3_2_move_base.yaml"


def _navigation_backend(config):
    host = FireClawPluginHost()
    load_fireclaw_extensions(
        host, (ROOT / "extensions/navigation-move-base",),
        mode="simulation", role="robot_agent",
        services={"adapter": "ros1"},
        plugin_configs={PLUGIN_ID: config}, strict=True,
    )
    return next(item.value for item in host.contributions("service") if hasattr(item.value, "action_name"))


def test_navigation_namespace_scopes_motion_cancel_tuning_and_stop_evidence():
    first = _navigation_backend({})
    second = _navigation_backend({"namespace": "/robot2"})
    assert first.action_name == "/move_base"
    assert second.action_name == "/robot2/move_base"
    assert second.clear_costmaps_service == "/robot2/move_base/clear_costmaps"
    assert all(path.startswith("/robot2/move_base") for path in second.scope_namespaces.values())
    assert second.stop_evidence_odom_topic == "/robot2/odom"
    assert second.stop_evidence_cmd_vel_topic == "/robot2/cmd_vel"
    assert second.pose_map_frame == "map"
    assert second.pose_base_frame == "robot2/base_footprint"


@pytest.mark.parametrize("namespace", ["../robot1", "/robot2//robot1", "http://robot1", 17])
def test_navigation_namespace_rejects_invalid_trusted_configuration(namespace):
    with pytest.raises(Exception):
        _navigation_backend({"namespace": namespace})


def test_two_robot_profiles_have_distinct_routing_storage_and_sensors():
    first = load_robot_capability_profile(ROOT / "examples/robot_profiles/gazebo_turtlebot3.toml")
    second = load_robot_capability_profile(ROOT / "examples/robot_profiles/gazebo_turtlebot3_2.toml")
    assert first.robot_id != second.robot_id
    assert first.base_url != second.base_url
    assert first.data_dir != second.data_dir
    assert first.ros1_config != second.ros1_config
    first_topics = {rule.topic_pattern for rule in first.sensor_discovery.rules}
    second_topics = {rule.topic_pattern for rule in second.sensor_discovery.rules}
    assert first_topics.isdisjoint(second_topics)
    from fireclaw_core.sensors.backends import create_profile_sensor_discovery_backend
    discovery = create_profile_sensor_discovery_backend(second).delegate
    assert discovery.topic_namespace == "/robot2"
    adapter = create_robot_adapter("ros1", second.robot_id, config_path=second.ros1_config)
    assert adapter.pose_base_frame == "robot2/base_footprint"
    assert adapter.config.diagnostics.action_allowlist == ("/robot2/move_base",)


def test_missing_second_robot_tf_never_uses_first_robot_pose(monkeypatch):
    attempted = []

    class Buffer:
        def lookup_transform(self, target, source, stamp, timeout):
            attempted.append(source)
            if source.startswith("robot2/"):
                raise LookupError("Second robot TF unavailable")
            return SimpleNamespace(
                header=SimpleNamespace(frame_id="map"),
                transform=SimpleNamespace(
                    translation=SimpleNamespace(x=100.0, y=100.0),
                    rotation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
                ),
            )

    real_import = importlib.import_module

    def fake_import(name):
        if name == "rospy":
            return SimpleNamespace(core=SimpleNamespace(is_initialized=lambda: True), Time=lambda value: value, Duration=lambda value: value)
        if name == "tf2_ros":
            return SimpleNamespace(Buffer=Buffer, TransformListener=lambda buffer: None)
        return real_import(name)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    adapter = create_robot_adapter("ros1", "gazebo_turtlebot3_2", config_path=str(SECOND_ADAPTER))
    assert adapter._lookup_pose(timeout_seconds=0.0) is None
    assert attempted == ["robot2/base_footprint", "robot2/base_link"]


def test_second_robot_cannot_borrow_first_robot_sensor_evidence():
    from fireclaw_core.ros.ros1_sensor_discovery import (
        Ros1SensorDiscovery, StaticRos1GraphProvider, StaticRos1MessageProbe,
    )
    from fireclaw_core.sensors.health import SensorObservation

    topics = {
        "/scan": "sensor_msgs/LaserScan",
        "/camera/image_raw": "sensor_msgs/Image",
        "/robot20/scan": "sensor_msgs/LaserScan",
    }
    discovery = Ros1SensorDiscovery(
        graph_provider=StaticRos1GraphProvider(topics),
        message_probe=StaticRos1MessageProbe({topic: True for topic in topics}),
        topic_namespace="/robot2", cache_ttl_seconds=0,
    )
    assert discovery.discover().verified_sensors() == []
    topics["/robot2/scan"] = "sensor_msgs/LaserScan"
    discovery.message_probe = StaticRos1MessageProbe(
        {topic: True for topic in topics}, observations={
            "/robot2/scan": SensorObservation(observed=True, age_seconds=0, finite_range_count=360, frame_id="robot2/base_scan"),
        },
    )
    report = discovery.discover()
    assert report.verified_sensors() == ["lidar"]
    assert [finding.topic for finding in report.findings] == ["/robot2/scan"]
    from fireclaw_core.agent.profile_discovery import render_confirmed_discovery_blocks
    confirmed = render_confirmed_discovery_blocks(
        report=report, message_timeout_seconds=2, confirmed_by="simulation-test",
        confirmed_at="2026-10-27T12:00:00Z", topic_namespace="/robot2",
    )
    assert tomllib.loads(confirmed)["robot"]["sensor_discovery"]["topic_namespace"] == "/robot2"


@pytest.mark.parametrize("frame", ["", "/", "robot2//base_link", "robot2/../base_link", "robot 2/base_link"])
def test_adapter_rejects_ambiguous_tf_frames(frame):
    with pytest.raises(ValueError):
        parse_ros1_adapter_config({"robot_id": "r2", "pose_base_frame": frame})


@pytest.mark.parametrize("operation", ["discover", "diff-discovery", "confirm-discovery"])
def test_profile_cli_keeps_sensor_namespace_when_inspecting_and_confirming(tmp_path, monkeypatch, operation):
    from fireclaw_core.mission.mission_cli import main
    from fireclaw_core.ros import ros1_sensor_discovery
    from fireclaw_core.sensors.health import SensorObservation

    path = tmp_path / "robot.toml"
    path.write_text((ROOT / "examples/robot_profiles/gazebo_turtlebot3_2.toml").read_text())
    sampled = []
    monkeypatch.setattr(ros1_sensor_discovery.Ros1CliGraphProvider, "topic_types", lambda self: {
        "/scan": "sensor_msgs/LaserScan", "/robot20/scan": "sensor_msgs/LaserScan",
        "/robot2/scan": "sensor_msgs/LaserScan",
    })

    def observe(self, topic, sensor, timeout_seconds):
        sampled.append(topic)
        return SensorObservation(observed=True, age_seconds=0, frame_id="robot2/base_scan", finite_range_count=360)

    monkeypatch.setattr(ros1_sensor_discovery.Ros1CliMessageProbe, "observe", observe)
    command = ["fireclaw", "robot-profile", operation, "--profile", str(path)]
    output = tmp_path / "suggested.toml"
    if operation == "discover":
        command += ["--output", str(output)]
    if operation == "confirm-discovery":
        command += ["--confirmed-by", "simulation-test"]
    monkeypatch.setattr(sys, "argv", command)
    assert main() == 0
    assert sampled == ["/robot2/scan"]
    artifact = output if operation == "discover" else path
    assert tomllib.loads(artifact.read_text())["robot"]["sensor_discovery"]["topic_namespace"] == "/robot2"


def test_config_generation_preserves_provider_and_separates_robot_state():
    spec = spec_from_file_location("fireclaw_two_robot_prepare", ROOT / "tools/simulation/prepare_two_robot_config.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = {
        "robot": {"id": "gazebo_turtlebot3"},
        "deployment": {"mode": "simulation", "sandbox": {"robot_agent": {"enabled": False}}},
        "provider": {"model": "test-model", "api_key": "synthetic-test-key"},
        "robot_gateway": {"port": 8765, "embodied_memory_path": "original-memory.jsonl"},
        "mission": {"robot_profiles": ["old.toml"]},
    }
    primary, second = module.prepare_configs(raw)
    assert raw["mission"]["robot_profiles"] == ["old.toml"]
    assert primary["provider"] == second["provider"] == raw["provider"]
    assert primary["robot_gateway"] == raw["robot_gateway"]
    assert len(primary["mission"]["robot_profiles"]) == 2
    assert second["robot_gateway"]["port"] == 8767
    assert "gazebo_turtlebot3_2" in second["robot_gateway"]["embodied_memory_path"]
    assert "gazebo_turtlebot3_2" in second["robot_gateway"]["runtime_state_path"]
    assert second["plugins"]["config"][PLUGIN_ID]["namespace"] == "/robot2"
    assert second["plugins"]["config"]["fireclaw.perception.rgb-vlm"]["topic"] == "/robot2/camera/image_raw"
    assert tomllib.loads(module.toml_text(second)) == second
    raw["deployment"]["mode"] = "real"
    with pytest.raises(ValueError, match="simulated"):
        module.prepare_configs(raw)


def test_prepare_cli_is_private_repeatable_and_requires_force_for_replacement(tmp_path):
    source = tmp_path / "sim.toml"
    output = tmp_path / "robot2.toml"
    source.write_text(
        '# Keep this operator comment.\n[robot]\nid="gazebo_turtlebot3"\n'
        '[deployment]\nmode="simulation"\n[mission]\nrobot_profiles=[]\n'
        '[provider]\napi_key="synthetic-private-test-key"\n'
    )
    command = [sys.executable, str(ROOT / "tools/simulation/prepare_two_robot_config.py"),
               "--config", str(source), "--output", str(output)]
    first = subprocess.run(command, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    assert "synthetic-private-test-key" not in first.stdout + first.stderr
    assert output.stat().st_mode & 0o777 == 0o600
    assert source.read_text().startswith("# Keep this operator comment.")
    original = output.read_text()
    assert subprocess.run(command, capture_output=True).returncode != 0
    assert output.read_text() == original
    forced = subprocess.run([*command, "--force"], capture_output=True, text=True)
    assert forced.returncode == 0, forced.stderr
    assert output.read_text() == original
    assert output.stat().st_mode & 0o777 == 0o600
