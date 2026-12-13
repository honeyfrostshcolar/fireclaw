"""Contracts for the simulated survey. These tests do not start Gazebo or ROS."""
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace as Obj
from unittest.mock import Mock
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost

ROOT = Path(__file__).resolve().parents[1]
OWNER = "fireclaw.exploration.terrain-gazebo"


def module(relative):
    name = "training_" + Path(relative).stem
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


detection = module("plugin/detection.py")
frontier = module("plugin/frontier.py")
session = module("plugin/session.py")
world = module("validation/world.py")
vision = module("validation/vision.py")
metrics = module("validation/metrics.py")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    sim = session.Session("http://127.0.0.1:35565", "ba" * 16, tmp_path)
    monkeypatch.setenv("ROS_MASTER_URI", sim.master)
    monkeypatch.setenv("FIRECLAW_TERRAIN_RUN", sim.run_id)
    assert sim.isolated()
    return sim


def cloud(n=32, flat=False):
    data = np.zeros((n, 32), dtype=[("xyz", "<f4", 3), ("ring", "<u4")])
    data["xyz"][:, :, 0] = 1.0
    data["xyz"][:, :, 2] = 0 if flat else np.linspace(-.8, .3, n)[:, None]
    data["ring"][:] = np.arange(n)[:, None]
    fields = [Obj(name=name, datatype=6 if name == "ring" else 7, count=1, offset=i*4)
              for i, name in enumerate(("x", "y", "z", "ring"))]
    return Obj(header=Obj(frame_id="terrain_lidar"), width=32, height=n, fields=fields,
               _connection_header={"callerid": "/gazebo"}, is_bigendian=False, point_step=16,
               data=data.tobytes(), row_step=32 * 16)


def test_measured_rings_select_stack_without_authorizing_motion():
    result = detection.detect(cloud(), "uneven", .1)
    assert result["rings_with_returns"] == 32
    assert result["mapping"] == "small_gicp + OctoMap" and result["planner"] == "CMU"
    assert result["tool"] == "explore_lidar_terrain"
    assert not result["motion_authorized"]


@pytest.mark.parametrize("fault", ["one_ring", "flat", "stale", "unknown", "wrong_node", "fields",
                                   "frame", "bad_ring", "short", "empty"])
def test_invalid_input_cannot_enable_motion(fault):
    msg = cloud(n=1 if fault == "one_ring" else 32, flat=fault == "flat")
    if fault == "wrong_node":
        msg._connection_header["callerid"] = "/camera"
    if fault == "frame":
        msg.header.frame_id = "map"
    if fault == "short":
        msg.data = msg.data[:-1]
    if fault == "fields":
        msg.fields.pop()
    if fault == "bad_ring":
        msg.data = msg.data[:-4] + bytes(4)
    if fault == "empty":
        msg.data = bytes(len(msg.data))
    with pytest.raises(ValueError):
        detection.detect(msg, "unknown" if fault == "unknown" else "uneven", 1 if fault == "stale" else .01)


@pytest.mark.parametrize("address", ["http://127.0.0.1:11311", "http://localhost:30001",
                                     "http://127.0.0.1:77777", "http://192.0.2.3:3456"])
def test_private_session_only(isolated, address, monkeypatch):
    monkeypatch.setenv("ROS_MASTER_URI", address)
    assert not isolated.isolated() and not replace(isolated, master=address).isolated()


def load(sim, mode="simulation", role="robot_agent", adapter="ros1", enabled=True):
    host = FireClawPluginHost()
    report = load_fireclaw_extensions(host, [ROOT], mode=mode, role=role,
                                      plugin_configs={OWNER: {"enabled": enabled}},
                                      services={"adapter": adapter, OWNER + ".session": sim})
    assert report.ok, report.to_dict()
    return host.get("physical_capability", "explore_lidar_terrain"), host


@pytest.mark.parametrize("options", [{"mode": "real"}, {"enabled": False}, {"adapter": "mock-ros1"},
                                     {"role": "mission_agent"}])
def test_no_motion_plugin_on_unsupported_hosts(isolated, options):
    assert load(isolated, **options)[0] is None


def test_motion_contract_and_missing_stack(isolated):
    assert load(None)[0] is None
    assert load(replace(isolated, run_id="ff" * 16))[0] is None
    tool, host = load(isolated)
    assert "robot_motion" in tool.value.resource_locks
    assert tool.value.safety_class == "motion"
    args = {"distance_m": 1, "duration_seconds": 10}
    assert tool.value.action_handler(args)["error"] == "missing_simulation_stack"
    control = host.get("service", OWNER + ".control").value
    assert control.execute(args, Mock(), lambda: True)["data"]["termination"] == "before_motion"
    control.close()
    assert control.execute(args, Mock(), None)["status"] == "cancelled"


@pytest.mark.parametrize("params", [None, {}, {"distance_m": False}, {"distance_m": float("nan")},
                                    {"distance_m": 13}, {"duration_seconds": 0}, {"target": "truth"}])
def test_budget_validation_precedes_ros_calls(isolated, params):
    tool, host = load(isolated)
    if params is None:
        # The SDK bridge accepts mappings. Exercise the runtime guard separately.
        control = host.get("service", OWNER + ".control").value
        assert control.execute(None, Mock(), None)["error"] == "invalid_survey_budget"
        return
    if params:
        params = {"distance_m": 1, "duration_seconds": 10, **params}
    assert tool.value.action_handler(params)["error"] == "invalid_survey_budget"


def test_ground_support_excludes_stale_data_and_unknown_costs():
    x, y = np.mgrid[-2:3:.06, -2:2:.06]
    points = np.column_stack((x.ravel(), y.ravel(), (x*0-.60).ravel(), (x*0).ravel()))
    grid = frontier.FrontierMap()
    pose = (0, 0, 0, 0)
    assert grid.rank(points, pose)[0]["angle"] == pytest.approx(0)
    area = grid.area
    assert area > 0
    for cost in (1.5, .16, .09):
        points[:, 3] = cost
        assert not grid.rank(points, pose)
        assert grid.area == area
    points[:, 3] = 0.
    points[:, 2] = -1.3
    assert not grid.rank(points, pose)


def test_no_driving_after_graph_or_time_changes(isolated):
    sim = session.Simulator.__new__(session.Simulator)
    sim.session, sim.rospy = isolated, Mock()
    sim.rospy.get_master.return_value.getSystemState.return_value = [1, "", [[], [], []]]
    with pytest.raises(RuntimeError, match="unexpected_simulator_subscriber"):
        sim.check_graph()
    sim.rospy.get_master.return_value.getSystemState.return_value[2][1] = [[isolated.channel, ["/gazebo"]]]
    with pytest.raises(RuntimeError, match="simulation_pipeline_changed"):
        sim.check_graph()
    sim.rospy.Time.now.return_value.to_sec.return_value = 15.
    for stamp, age in [(14., 0), (15., 1), (15.5, 0)]:
        sim.packet = (stamp, time.monotonic()-age, (0.,)*4, None)
        with pytest.raises(RuntimeError, match="stale_terrain_or_pose"):
            sim.read()
    sim.pub = Mock()
    sim.pub.get_num_connections.return_value = 2
    with pytest.raises(RuntimeError, match="simulator_link_lost"):
        sim.command(0.25, 0.0)
    sim.pub.publish.assert_not_called()


def test_generated_world_has_physical_drop_and_mirrored_props(tmp_path):
    labels = world.generate(tmp_path / "bay.world")
    opposite = world.generate(tmp_path / "mirror.world", mirror=True)
    assert len(labels) == 3
    assert all(opposite[n] == [x, -y] for n, (x, y) in labels.items())
    model = ET.parse(tmp_path / "bay.world")
    collisions = {box.get("name"): box for box in model.findall(".//collision")}
    assert "ramp" in collisions and "pit_floor" in collisions
    assert len([k for k in collisions if k.startswith("step_")]) == 4
    assert len([k for k in collisions if k.startswith("debris_")]) == 5
    assert not model.findall(".//plane")
    assert not any("ground_plane" in u.text for u in model.findall(".//uri"))
    assert model.findtext(".//vertical/samples") == "32"
    assert len(model.findall(".//joint")) == 2


def test_truncated_props_never_replace_a_full_observation():
    boxes = [[0., .7, .15, 1.], [.3, .3, .67, .7], [.5, .4, .99, .9]]
    raw = json.dumps({"entities": [{"bbox": b} for b in boxes]})
    assert json.loads(vision.complete_props(raw))["entities"] == [{"bbox": boxes[1]}]


def test_grading_must_fail_on_foreign_map_and_unverified_stop(tmp_path):
    with pytest.raises(ValueError, match="unexpected_map_path"):
        metrics.read_map(tmp_path, None, {"map_file": "untrusted.bt"}, 1)
    summary = {"result": {}, "stopped": False}
    for scenario in ("gap", "cancel", "survey"):
        assert not metrics.passed(summary, scenario, {})
