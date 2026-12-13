"""Plugin and hardware contracts. Does not require ROS to be installed."""

from dataclasses import replace
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.deployment import load_runtime_deployment_profile
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.sensors.tool_matching import HardwareMatcher, ToolRequirement

PLUGIN = Path(__file__).resolve().parents[1]
PROFILE = PLUGIN / "config/replay.toml"
OWNER = "fireclaw.lidar.terrain"
ROOT = "/fireclaw_lidar"
REGISTERED = ROOT + "/registered"
MAP = "save_lidar_map"
OBSERVE = "inspect_lidar_terrain"
PREVIEW = "preview_terrain_path"
OPERATIONS = {MAP, OBSERVE, PREVIEW}


def load(tmp_path, *, enabled=True, mode="simulation", adapter="ros1", topic=REGISTERED):
    deployment = load_runtime_deployment_profile(PROFILE)
    host = FireClawPluginHost()
    config = deployment.plugin_configs
    config[OWNER].update(enabled=enabled, output_dir=str(tmp_path), point_cloud_topic=topic)
    report = load_fireclaw_extensions(
        host, deployment.plugin_paths, mode=mode, role="robot_agent",
        plugin_configs=config, services={"adapter": adapter},
    )
    return host, report, config


@pytest.fixture
def runtime(tmp_path):
    host, report, _ = load(tmp_path)
    assert report.ok, report.to_dict()
    return host.get("service", OWNER + ".runtime").value


@pytest.mark.parametrize("params,active", [
    ({}, True), ({"enabled": False}, False), ({"mode": "real"}, False),
    ({"adapter": "mock-ros1"}, False),
])
def test_overlay_registration_and_role_gate(tmp_path, params, active):
    host, report, _ = load(tmp_path, **params)
    assert report.ok, report.to_dict()
    items = host.contributions("physical_capability")
    assert {item.contribution_id for item in items} == (OPERATIONS if active else set())
    for item in items:
        spec = item.value
        assert spec.metadata["authority"] == "advisory"
        assert spec.safety_class == "observation"
        assert spec.resource_locks == ("lidar_observation",)
        assert host.get("service", "fireclaw.task-type." + spec.task_type).value.success_tools == (spec.name,)
    assert host.get("physical_capability", "navigate_to_point") is None


def test_camera_binding_does_not_register(tmp_path):
    host, report, _ = load(tmp_path, topic="/camera/depth/points")
    assert not report.ok
    assert not host.contributions("physical_capability")


@pytest.mark.parametrize("outputs", [["/publisher"], {"invalid": "/node"}, {"/topic": ""}, {"/topic": 42}])
def test_invalid_runtime_requirements_are_rejected(outputs):
    with pytest.raises(ValueError, match="runtime_publishers"):
        ToolRequirement.parse({"runtime": "test", "signals": ["point_cloud"],
                               "modes": ["simulation"], "runtime_publishers": outputs})


@pytest.mark.parametrize("fault,expected", [
    (None, OPERATIONS), ("planner_off", {MAP, OBSERVE}), ("bad_projection", {MAP, PREVIEW}),
    ("bad_mapper", set()), ("ambiguous", set()), ("wrong_robot", set()), ("stale", set()),
    ("missing", set()), ("wrong_type", set()), ("real", set()),
])
def test_hardware_evidence_is_local_and_tool_specific(tmp_path, fault, expected):
    profile = load_robot_capability_profile(PROFILE)
    prefix = "/rescue_1"
    profile = replace(profile, sensor_discovery=replace(profile.sensor_discovery, topic_namespace=prefix))
    _, report, config = load(tmp_path, topic=prefix + REGISTERED)
    matcher = HardwareMatcher.bind([entry.manifest for entry in report.discovered],
                                   mode="real" if fault == "real" else "simulation",
                                   profile=profile, configs=config)
    ns = ("/other" if fault == "wrong_robot" else prefix) + ROOT
    publishers = {
        ns + "/registered": [ns + "/mapper"], ns + "/map_snapshot": [ns + "/mapper"],
        ns + "/terrain": [ns + "/analysis"], ns + "/scan": [ns + "/projection"],
        ns + "/preview": [ns + "/planner"],
    }
    if fault not in ("real", "wrong_robot"):
        assert set(matcher.runtime_topics()) == set(publishers)
    obs = {"topic": ns + "/registered", "sensor": "point_cloud", "status": "verified",
           "message_type": "sensor_msgs/PointCloud2", "health_status": "healthy"}
    if fault == "planner_off":
        del publishers[ns + "/preview"]
    elif fault == "bad_projection":
        publishers[ns + "/scan"] = ["/different_node"]
    elif fault == "bad_mapper":
        publishers[ns + "/registered"] = ["/unrelated_camera"]
    elif fault == "ambiguous":
        publishers[ns + "/registered"].append("/duplicate")
    elif fault == "stale":
        obs["health_status"] = "stale"
    elif fault == "wrong_type":
        obs["message_type"] = "sensor_msgs/LaserScan"
    result = matcher.evaluate(observations=[] if fault == "missing" else [obs],
                              publishers=publishers, subscribers={}, types={})
    assert set(result["matched_tools"]) == expected
    assert not result["motion_authorized"]


@pytest.mark.parametrize("args", [
    {}, {"forward_m": 1}, {"forward_m": 0, "left_m": 1},
    {"forward_m": True, "left_m": 0}, {"forward_m": 1, "left_m": float("nan")},
    {"forward_m": 0.2, "left_m": 0.1}, {"forward_m": 3, "left_m": 0.2},
    {"forward_m": 1, "left_m": 0, "drive": True},
])
def test_preview_rejects_bad_inputs_without_ros(runtime, monkeypatch, args):
    request = Mock(side_effect=AssertionError("must not contact ROS"))
    monkeypatch.setattr(runtime, "_request", request)
    assert runtime.execute(PREVIEW, args)["error"] == "invalid_lidar_arguments"
    request.assert_not_called()


def test_cancellation_and_timeout_return_stop_evidence(runtime, monkeypatch):
    cancelled = runtime.execute(MAP, {}, cancellation_requested=lambda: True)
    assert cancelled["status"] == "cancelled" and cancelled["data"]["cancellation_acknowledged"]
    monkeypatch.setattr(runtime, "_request", Mock(side_effect=TimeoutError("lidar_runtime_timeout")))
    result = runtime.execute(OBSERVE, {})
    assert result["status"] == "failed" and result["error"] == "lidar_runtime_timeout"
    assert result["data"]["resource_release_safe"] and not result["data"]["motion_authorized"]


def test_stop_sentinel_and_invalid_geometry_are_not_success(runtime, monkeypatch):
    def preview(frame, xy):
        positions = [Obj(pose=Obj(position=Obj(x=x, y=y))) for x, y in xy]
        header = Obj(frame_id=frame, stamp=Obj(to_sec=lambda: 3))
        response = Obj(path=Obj(header=header, poses=positions), request_id="1" * 32)
        monkeypatch.setattr(runtime, "_request", lambda *_: {"preview": response})
        return runtime.execute(PREVIEW, {"forward_m": 1, "left_m": 0})

    assert preview("vehicle", [(0, 0)])["error"] == "no_supported_path"
    assert preview("map", [(0, 0), (1, 0)])["error"] == "no_supported_path"
    assert preview("vehicle", [(0, 0), (3, 0)])["error"] == "invalid_path_geometry"
    result = preview("vehicle", [(i / 10, 0) for i in range(11)])
    assert result["status"] == "succeeded"
    assert not result["data"]["goal_reached"] and not result["data"]["motion_authorized"]


def test_local_archive_cannot_overwrite_a_supplied_file(runtime, tmp_path, monkeypatch):
    archive = Obj(
        header=Obj(frame_id="fireclaw_lidar_origin", stamp=Obj(to_sec=lambda: 7)),
        scans=5, resolution=0.1, nodes=17, request_id="1" * 32,
        lidar_pose=Obj(position=Obj(x=0, y=0, z=0)), octomap_bt=b"corrupt",
    )
    monkeypatch.setattr(runtime, "_request", lambda *_: {"map_snapshot": archive})
    assert runtime.execute(MAP, {})["error"] == "invalid_octomap_snapshot"
    assert not list(tmp_path.glob("*.bt"))
    assert runtime.execute(MAP, {"path": "custom.bt"})["error"] == "invalid_lidar_arguments"
    archive.octomap_bt = b"# Octomap OcTree binary file\n#\nid OcTree\nsize 17\nres 0.1\ndata\n" + bytes(8)
    a, b = [runtime.execute(MAP, {})["data"] for _ in range(2)]
    assert a["map_file"] != b["map_file"]
    assert Path(a["map_file"]).parent == tmp_path
    assert sha256(Path(a["map_file"]).read_bytes()).hexdigest() == a["sha256"]


def test_request_channel_reuse_and_gateway_shutdown(runtime):
    ros = Mock()
    channel = runtime._sender(ros, "/preview_request", object)
    assert runtime._sender(ros, "/preview_request", object) is channel
    assert ros.Publisher.call_count == 1
    runtime.close()
    runtime.close()
    channel.unregister.assert_called_once()
    with pytest.raises(RuntimeError, match="lidar_runtime_closed"):
        runtime._sender(ros, "/preview_request", object)


def test_locked_sources():
    sources = json.loads((PLUGIN / "sources.json").read_text())
    for key, spec in sources.items():
        assert len(spec["sha256"]) == 64
        assert spec["ref"].startswith("v") or len(spec["ref"]) == 40
        path = PLUGIN / "ros_ws/vendor" / (key + ".tar.gz")
        if path.exists():
            assert sha256(path.read_bytes()).hexdigest() == spec["sha256"]


def test_offline_build_rejects_corrupt_and_missing_archives(tmp_path):
    loader = importlib.util.spec_from_file_location("lidar_build", PLUGIN / "build.py")
    build = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(build)
    build.VENDOR = tmp_path
    spec = json.loads((PLUGIN / "sources.json").read_text())["cmu"]
    with pytest.raises(SystemExit, match="Missing offline"):
        build.provision("cmu", spec, True)
    (tmp_path / "cmu.tar.gz").write_bytes(b"changed")
    with pytest.raises(SystemExit, match="checksum mismatch"):
        build.provision("cmu", spec, True)


def test_signal_publisher_must_own_the_configured_topic(tmp_path):
    # An unrelated default mapper must not vouch for a second robot's stream.
    topic = "/elsewhere" + REGISTERED
    _, report, configs = load(tmp_path, topic=topic)
    matcher = HardwareMatcher.bind([item.manifest for item in report.discovered],
                                   mode="simulation", profile=load_robot_capability_profile(PROFILE),
                                   configs=configs)
    publishers = {name: [node] for tool in matcher.tools for name, node in tool.runtime_publishers.items()}
    publishers[REGISTERED] = [ROOT + "/mapper"]
    publishers[topic] = ["/elsewhere" + ROOT + "/mapper"]
    obs = {"topic": topic, "sensor": "point_cloud", "status": "verified",
           "message_type": "sensor_msgs/PointCloud2", "health_status": "healthy"}
    result = matcher.evaluate(observations=[obs], publishers=publishers, subscribers={}, types={})
    assert not result["matched_tools"]
    assert all("runtime_publisher_mismatch" in item["reasons"] for item in result["tools"])
