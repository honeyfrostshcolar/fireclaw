"""End-user vehicle setup reads live inputs without creating execution authority."""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
import time

import pytest

from fireclaw_core.config.discovery import DiscoveryReport, RosGraphDiscoverer
from fireclaw_core.infra import vehicle_adaptation as auto
from fireclaw_core.infra.user_setup import handle_setup, write_active_profile
from fireclaw_core.mission.mission_cli import build_parser
from fireclaw_core.ros.ros1_diagnostics import Ros1DiagnosticsBackend


SCAN = "sensor_msgs/LaserScan"
CLOUD = "sensor_msgs/PointCloud2"
IMAGE = "sensor_msgs/Image"
ODOM = "nav_msgs/Odometry"
BATTERY = "sensor_msgs/BatteryState"


def graph(**topics) -> DiscoveryReport:
    return DiscoveryReport(
        True, "http://u:secret@localhost:11311", active_topics=list(topics.items()),
        published_topics=list(topics), publishers={key: ["/driver"] for key in topics},
    )


def pair(*, offset=0, **values):
    start = time.time_ns() - 200_000_000 + offset * 10**9
    samples = []
    for stamp in (start, start + 100_000_000):
        header = {"stamp": {"secs": stamp // 10**9, "nsecs": stamp % 10**9}, "frame_id": "private"}
        samples.append({"header": header, **values})
    return {"status": "ok", "samples": samples, "bounded": {"exit_code": 0}}


@pytest.fixture
def inputs(monkeypatch, tmp_path):
    monkeypatch.delenv("ROS_VERSION", raising=False)
    monkeypatch.setattr(auto.shutil, "which", lambda name: "/fake/rostopic")
    fixture = {"graph": graph(), "pairs": {}, "requests": []}

    def read(self, topic, **kwargs):
        assert self.policy.action_allowlist == () and topic in self.policy.topic_allowlist
        assert kwargs == {"sample_count": 2, "timeout_seconds": 3.0}
        fixture["requests"].append(topic)
        return fixture["pairs"].get(topic, pair())

    monkeypatch.setattr(RosGraphDiscoverer, "probe_ros_master", lambda self: fixture["graph"])
    monkeypatch.setattr(Ros1DiagnosticsBackend, "sample_topic", read)
    monkeypatch.setattr("fireclaw_core.infra.user_setup.setup_fireclaw",
                        lambda **kw: pytest.fail("must never activate or deploy"))
    return fixture


def run_setup(root: Path, *args):
    options = build_parser().parse_args(
        ["setup", "--auto-vehicle", "--json", "--runtime-root", str(root), *args],
    )
    out = StringIO()
    code = handle_setup(options, out=out, stdin_is_tty=False)
    return code, json.loads(out.getvalue())


def test_menu_needs_one_choice_and_no_owner_supplied_paths(inputs, tmp_path):
    root = tmp_path / "home"
    inputs["graph"] = graph(**{"/r/wheel_feedback": ODOM, "/r/front": SCAN,
                               "/r/charge": BATTERY, "/r/head": IMAGE,
                               "/r/depth": IMAGE, "/r/raw": CLOUD, "/r/debug_scan": "std_msgs/String"})
    inputs["graph"].subscribed_topics = ["/r/cmd_vel", "/r/fake"]
    inputs["pairs"] = {
        "/r/charge": pair(percentage=0.72), "/r/head": pair(encoding="bgr8", height=4, width=6),
        "/r/depth": pair(encoding="16UC1", height=6, width=2),
        "/r/raw": pair(height=1, width=345), "/r/front": pair(range_max=8.5),
    }
    options = build_parser().parse_args(["setup", "--runtime-root", str(root)])
    out = StringIO()
    answers = iter(["2"])
    assert handle_setup(options, out=out, stdin_is_tty=True, input_fn=lambda _: next(answers)) == 0
    text = out.getvalue()
    assert "配置文件路径" not in text and "/r/" not in text and "secret" not in text
    assert "电量 72%" in text and "普通图像" in text and "深度图像" in text
    assert "345 个点" in text and "8.5 米" in text and "未启动行驶" in text
    cache = root / "state/vehicle-observer.json"
    assert cache.stat().st_mode & 0o777 == 0o600
    state = json.loads(cache.read_text())
    assert state["read_only"] and not state["motion_authorized"]
    assert set(state["bindings"]) == {"battery", "rgb_image", "depth_image",
                                      "point_cloud", "odometry", "laser_scan"}
    assert set(inputs["requests"]) == {binding["topic"] for binding in state["bindings"].values()}
    assert all(field not in cache.read_text() for field in ("secret", "private", "readings", "72%"))
    assert not (root / "state/active-profile.json").exists()


def test_restart_rebinds_live_sources_and_invalidates_stale_cache(inputs, tmp_path):
    inputs["graph"] = graph(**{"/range": SCAN})
    cache = tmp_path / "state/vehicle-observer.json"
    code, result = run_setup(tmp_path)
    assert code == 0 and result["status"] == "observing"
    inputs["graph"] = graph(**{"/replacement": SCAN})
    _, result = run_setup(tmp_path)
    assert result["vehicle_adaptation"]["changed"] == ["laser_scan"]
    assert json.loads(cache.read_text())["bindings"]["laser_scan"]["topic"] == "/replacement"
    inputs["graph"] = DiscoveryReport(False, "offline")
    _, result = run_setup(tmp_path)
    assert result["status"] == "waiting_for_vehicle"
    assert result["vehicle_adaptation"]["removed"] == ["laser_scan"]
    assert not json.loads(cache.read_text())["bindings"]
    assert inputs["requests"] == ["/range", "/replacement"]
    assert not result["real_robot_motion_authorized"] and not result["robot_action_started"]


@pytest.mark.parametrize("issue", ["frozen", "stale", "future", "missing_stamp", "frame_change",
                                   "timeout", "nonzero_exit", "truncated", "single"])
def test_bad_data_excluded_without_interrupting_others(inputs, issue):
    inputs["graph"] = graph(**{"/range": SCAN, "/odom": ODOM})
    bad = pair(offset={"stale": -20, "future": 30}.get(issue, 0))
    a, b = bad["samples"]
    if issue == "frozen":
        b["header"] = a["header"]
    elif issue == "missing_stamp":
        del a["header"]["stamp"]
    elif issue == "frame_change":
        b["header"]["frame_id"] = "another"
    elif issue == "timeout":
        bad["bounded"]["timed_out"] = True
    elif issue == "truncated":
        bad["bounded"]["output_truncated"] = True
    elif issue == "nonzero_exit":
        bad["bounded"]["exit_code"] = 1
    elif issue == "single":
        bad["samples"].pop()
    inputs["pairs"]["/range"] = bad
    report = auto.adapt_vehicle_inputs()
    assert set(report["bindings"]) == {"odometry"}
    assert report["pending"] == {"laser_scan": "unconfirmed"}


@pytest.mark.parametrize("reason,topics", [
    ("mixed", {"/a/odom": ODOM, "/b/odom": ODOM}),
    ("mixed", {"/a/sensor": SCAN, "/b/device": CLOUD}),
    ("simulation", {"/clock": "rosgraph_msgs/Clock", "/scan": SCAN}),
    ("simulation", {"/gazebo/model_states": "gazebo_msgs/ModelStates", "/scan": SCAN}),
    ("no_inputs", {"/laser": "std_msgs/String"}),
])
def test_untrusted_graphs_do_not_sample(inputs, tmp_path, reason, topics):
    inputs["graph"] = graph(**topics)
    code, value = run_setup(tmp_path / "vehicle")
    assert code == 0 and value["status"] == "waiting_for_vehicle"
    assert value["vehicle_adaptation"]["reason"] == reason
    assert not inputs["requests"] and not (tmp_path / "vehicle").exists()


def test_ambiguous_inputs_do_not_use_first_or_search_for_live_alternative(inputs):
    inputs["graph"] = graph(**{"/front": SCAN, "/rear": SCAN, "/points": CLOUD, "/odom": ODOM})
    inputs["graph"].publishers["/points"].append("/other")
    report = auto.adapt_vehicle_inputs()
    assert inputs["requests"] == ["/odom"]
    assert report["pending"] == {"laser_scan": "ambiguous", "point_cloud": "ambiguous"}


def test_camera_roles_do_not_trust_topic_names_or_initial_frames(inputs):
    inputs["graph"] = graph(**{"/rgb": IMAGE, "/depth": IMAGE, "/odom": ODOM})
    inputs["pairs"] = {name: pair(encoding="rgb8", height=2, width=1) for name in ("/rgb", "/depth")}
    report = auto.adapt_vehicle_inputs()
    assert report["pending"] == {"rgb_image": "ambiguous"}
    assert set(report["bindings"]) == {"odometry"}
    inputs["pairs"]["/rgb"]["samples"][1]["encoding"] = "32FC1"
    report = auto.adapt_vehicle_inputs()
    assert set(report["bindings"]) == {"odometry"}


def test_registration_changed_mid_read(inputs, monkeypatch):
    before = graph(**{"/range": SCAN, "/odom": ODOM})
    after = graph(**{"/range": SCAN, "/odom": ODOM})
    after.publishers["/range"] = ["/different"]
    reports = iter([before, after])
    monkeypatch.setattr(RosGraphDiscoverer, "probe_ros_master", lambda self: next(reports))
    report = auto.adapt_vehicle_inputs()
    assert set(report["bindings"]) == {"odometry"}
    assert report["pending"] == {"laser_scan": "changed"}


def test_ros2_never_probes_a_ros1_master(inputs, monkeypatch):
    monkeypatch.setenv("ROS_VERSION", "2")
    monkeypatch.setattr(RosGraphDiscoverer, "probe_ros_master", lambda self: pytest.fail("probe"))
    assert auto.adapt_vehicle_inputs()["reason"] == "ros2"


@pytest.mark.parametrize("args", [
    ("--mode", "station"), ("--mode", "simulation"), ("--hardware-only",),
    ("--profile", "never-open.toml"), ("--simulation-bundle", "example.tar.gz"),
])
def test_rejects_conflicting_paths_before_inspection(inputs, args, tmp_path):
    code, value = run_setup(tmp_path, *args)
    assert code == 2 and value["code"] == "auto_vehicle_mode_invalid"
    assert not inputs["requests"] and not value["robot_action_started"]


def test_existing_real_profile_limits_to_vehicle_and_fixed_bindings(inputs, tmp_path):
    profile = tmp_path / "fixture.toml"
    profile.write_text(f"""
[robot]
id = "vehicle"
adapter = "ros1"
base_url = "http://127.0.0.1"
data_dir = "data"
capabilities = ["navigation"]
enabled_skills = ["navigate_to_point"]
llm_exposed_skills = ["navigate_to_point"]
[robot.sensor_discovery]
topic_namespace = "/a"
[deployment]
mode = "real"
[deployment.ros1]
distro = "noetic"
[deployment.bindings.navigation]
scan_topic = "/a/prior"
odom_topic = "/a/odom"
cmd_vel_topic = "/a/cmd_vel"
[plugins]
paths = ["{Path("extensions").resolve()}"]
selected = ["fireclaw.navigation.move-base"]
[plugins.config."fireclaw.navigation.move-base"]
enabled = true
namespace = "a"
""")
    state = write_active_profile(profile, mode="real", template_id="fixture", runtime_root=tmp_path)
    old = state.state_path.read_bytes()
    inputs["graph"] = graph(**{"/a/other": SCAN, "/a/odom": ODOM, "/b/odom": ODOM, "/b/prior": SCAN})
    code, result = run_setup(tmp_path)
    assert code == 0, result
    report = result["vehicle_adaptation"]
    assert report["profile_used"] and inputs["requests"] == ["/a/odom"]
    assert report["pending"] == {"laser_scan": "missing"}
    assert not report["tool_matching"]["motion_authorized"]
    assert state.state_path.read_bytes() == old


def test_observer_state_link_does_not_escape(inputs, tmp_path):
    (tmp_path / "state").mkdir()
    target = tmp_path / "unrelated"
    target.write_text("keep")
    (tmp_path / "state/vehicle-observer.json").symlink_to(target)
    code, result = run_setup(tmp_path)
    assert code == 2 and result["code"] == "setup_path_unsafe"
    assert target.read_text() == "keep" and not inputs["requests"]


def test_image_transports_do_not_count_as_extra_cameras(inputs):
    raw = "/camera/color/image_raw"
    inputs["graph"] = graph(**{raw: IMAGE, raw + "/compressed": "sensor_msgs/CompressedImage",
                               raw + "/compressedDepth": "sensor_msgs/CompressedImage"})
    inputs["pairs"][raw] = pair(encoding="rgb8", width=12, height=4)
    report = auto.adapt_vehicle_inputs()
    assert inputs["requests"] == [raw]
    assert set(report["bindings"]) == {"rgb_image"}
    assert not report["pending"]
    inputs["graph"] = graph(**{raw + "/compressed": "sensor_msgs/CompressedImage"})
    report = auto.adapt_vehicle_inputs()
    assert set(report["bindings"]) == {"compressed_image"}


def test_simulation_profile_never_becomes_real_configuration(inputs, tmp_path):
    fixture = Path("fireclaw.sim.example.toml")
    state = write_active_profile(fixture, mode="simulation", template_id="simulation", runtime_root=tmp_path)
    old = state.state_path.read_bytes()
    inputs["graph"] = graph(**{"/fixture/laser": SCAN})
    code, result = run_setup(tmp_path)
    assert code == 0 and not result["vehicle_adaptation"]["profile_used"]
    assert not result["real_robot_motion_authorized"]
    assert state.state_path.read_bytes() == old


def test_broken_existing_profile_does_not_switch_to_unrestricted_detection(inputs, tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state/active-profile.json").write_text("{}")
    inputs["graph"] = graph(**{"/scan": SCAN})
    code, result = run_setup(tmp_path)
    assert code == 2 and result["code"] == "active_profile_state_invalid"
    assert not inputs["requests"] and not result["robot_action_started"]


def test_noetic_fallback_is_limited_to_reader(monkeypatch, inputs):
    monkeypatch.setattr(auto.shutil, "which", lambda name: None)
    monkeypatch.setattr(auto.os, "access", lambda *args: False)
    inputs["graph"] = graph(**{"/scan": SCAN})
    assert auto.adapt_vehicle_inputs()["reason"] == "no_reader"
    monkeypatch.setattr(auto.os, "access", lambda *args: True)
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    reader = auto._reader(("/scan",))
    assert reader.rostopic_executable == "/opt/ros/noetic/bin/rostopic"
    assert reader.runner._environment_overlay["ROS_DISTRO"] == "noetic"
    assert "ROS_DISTRO" not in auto.os.environ
