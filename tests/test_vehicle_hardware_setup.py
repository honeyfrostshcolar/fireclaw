from __future__ import annotations

from io import StringIO
import json
from pathlib import Path

import pytest

from fireclaw_core.config.discovery import DiscoveryReport, RosGraphDiscoverer
from fireclaw_core.infra.user_setup import handle_setup
from fireclaw_core.infra.vehicle_hardware import check_vehicle_hardware, compare_vehicle_profile
from fireclaw_core.mission.mission_cli import build_parser, main
from fireclaw_core.ros.ros1_diagnostics import Ros1DiagnosticsBackend


def test_vehicle_hardware_uses_registration_direction_and_received_sensor_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Master:
        def getSystemState(self, caller):
            published = [
                ["/scan", ["/lidar"]], ["/unused", []], ["/scan_fake", ["/debug"]],
                ["/imu", ["/imu_driver"]], ["/odom", ["/offline"]],
                ["/camera/image", ["/camera"]], ["/cmd_pub", ["/planner"]],
            ]
            subscribed = [
                ["/cmd_vel", ["/vehicle"]], ["/image_only_subscribed", ["/viewer"]],
                ["/unrelated/cmd_vel", ["/debug"]],
            ]
            return [1, "ok", [published, subscribed, []]]

        def getTopicTypes(self, caller):
            return [1, "ok", [
                ["/scan", "sensor_msgs/LaserScan"], ["/unused", "sensor_msgs/LaserScan"],
                ["/scan_fake", "std_msgs/String"], ["/imu", "sensor_msgs/Imu"],
                ["/odom", "nav_msgs/Odometry"], ["/camera/image", "sensor_msgs/Image"],
                ["/image_only_subscribed", "sensor_msgs/Image"],
                ["/cmd_pub", "geometry_msgs/Twist"], ["/unrelated/cmd_vel", "std_msgs/String"],
            ]]

    monkeypatch.setattr("xmlrpc.client.ServerProxy", lambda *args, **kwargs: Master())
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ROS_MASTER_URI", "http://user:secret@localhost:11311/?token=hidden")
    monkeypatch.setenv("SAMPLE_LOG", str(tmp_path / "requests"))
    tool = tmp_path / "rostopic"
    tool.write_text(
        """#!/bin/sh
echo "$*" >> "$SAMPLE_LOG"
case "$5" in
    /scan) printf 'header:\\n  frame_id: private_frame\\n---\\n' ;;
    /camera/image) echo 'ERROR: driver failed' ;;
    /odom) printf 'header:\\n  frame_id: partial\\n'; exit 1 ;;
    /imu) exit 0 ;;
    *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    snapshot = check_vehicle_hardware(dev_root=tmp_path, sys_root=tmp_path)
    assert snapshot.discovery["master_uri"] == "http://localhost:11311/"
    assert snapshot.report["motion_authorized"] is False
    assert snapshot.report["read_only"] is True
    assert snapshot.report["ros1"]["sampler_available"] is True
    signals = snapshot.report["ros1"]["signals"]
    assert {row["topic"]: row["evidence"] for row in signals} == {
        "/scan": "message_received",
        "/imu": "sample_unconfirmed",
        "/camera/image": "sample_unconfirmed",
        "/odom": "sample_unconfirmed",
        "/cmd_vel": "subscriber_registered",
    }
    assert "private_frame" not in json.dumps(snapshot.report)
    assert sorted((tmp_path / "requests").read_text().splitlines()) == [
        f"echo -n 1 --noarr /{topic}" for topic in ("camera/image", "imu", "odom", "scan")
    ]


def test_offline_graph_still_lists_local_devices_without_assuming_sensor_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    dev = tmp_path / "dev"
    dev.mkdir()
    for name in ("ttyUSB0", "video1"):
        (dev / name).symlink_to("/dev/null")
    (dev / "video2").touch()
    for name, link_type in (("can0", "280"), ("eth0", "1")):
        interface = tmp_path / "class" / "net" / name
        interface.mkdir(parents=True)
        (interface / "type").write_text(link_type + "\n")
    monkeypatch.setenv("ROS_MASTER_URI", "http://user:secret@localhost:11311/?token=hidden")

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    snapshot = check_vehicle_hardware(dev_root=dev, sys_root=tmp_path)
    assert snapshot.report["interfaces"] == {
        "serial": [str(dev / "ttyUSB0")], "video": [str(dev / "video1")], "can": ["can0"],
    }
    assert snapshot.report["ros1"]["signals"] == []
    assert "secret" not in json.dumps(snapshot.discovery)
    assert "hidden" not in json.dumps(snapshot.discovery)
    report = compare_vehicle_profile(
        snapshot, bindings={"navigation.scan_topic": "/scan"}, declared_capabilities=("navigation",)
    )
    assert report["configured_navigation"][0]["evidence"] == "graph_unavailable"
    assert report["declared_capabilities"] == ["navigation"]


def test_sample_budget_keeps_one_slot_per_kind_and_never_samples_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    topics = [
        *[(f"/camera_{index}", "sensor_msgs/Image") for index in range(10)],
        ("/scan", "sensor_msgs/LaserScan"),
        ("/points", "sensor_msgs/PointCloud2"),
        ("/battery", "sensor_msgs/BatteryState"),
        ("/cmd_vel", "geometry_msgs/Twist"),
    ]
    discovery = DiscoveryReport(
        True, "http://localhost:11311", active_topics=topics,
        published_topics=[topic for topic, _ in topics],
        subscribed_topics=["/cmd_vel"],
    )
    calls = []

    def sample(self, topic, *, timeout_seconds):
        calls.append(topic)
        assert timeout_seconds == 2.0
        return {"status": "no_data"}

    monkeypatch.setattr(RosGraphDiscoverer, "probe_ros_master", lambda self: discovery)
    monkeypatch.setattr("fireclaw_core.infra.vehicle_hardware.shutil.which", lambda name: "rostopic")
    monkeypatch.setattr(Ros1DiagnosticsBackend, "sample_topic", sample)
    snapshot = check_vehicle_hardware(dev_root=tmp_path, sys_root=tmp_path)
    signals = {row["topic"]: row["evidence"] for row in snapshot.report["ros1"]["signals"]}
    assert len(calls) == 8
    assert {"/camera_0", "/battery", "/points", "/scan"}.issubset(calls)
    assert "/cmd_vel" not in calls
    assert signals["/cmd_vel"] == "subscriber_registered"
    assert signals["/camera_9"] == "publisher_registered"


def test_hardware_only_cli_never_writes_a_profile_or_starts_a_vehicle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "home"
    monkeypatch.setattr(
        RosGraphDiscoverer, "probe_ros_master",
        lambda self: DiscoveryReport(False, "http://localhost:11311"),
    )
    assert main(["setup", "--hardware-only", "--json", "--runtime-root", str(root)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "hardware_checked"
    assert payload["mode"] == "real"
    assert payload["hardware_check"]["ros1"]["graph_available"] is False
    assert payload["real_robot_motion_authorized"] is False
    assert payload["robot_action_started"] is False
    assert not root.exists()


@pytest.mark.parametrize("mode", ["station", "simulation"])
def test_hardware_only_rejects_other_roles_before_probe(
    mode: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        RosGraphDiscoverer, "probe_ros_master", lambda self: pytest.fail("unexpected probe"),
    )
    assert main(["setup", "--mode", mode, "--hardware-only", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "vehicle_hardware_mode_invalid"


def test_interactive_vehicle_selection_can_stop_after_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "home"
    monkeypatch.setattr(
        RosGraphDiscoverer, "probe_ros_master",
        lambda self: DiscoveryReport(False, "http://localhost:11311"),
    )
    output = StringIO()
    answers = iter(["2", ""])
    args = build_parser().parse_args(["setup", "--runtime-root", str(root)])
    assert handle_setup(
        args, out=output, input_fn=lambda prompt: next(answers), stdin_is_tty=True,
    ) == 0
    assert output.getvalue().count("车端硬件检查") == 1
    assert "暂时无法连接 ROS 1" in output.getvalue()
    assert not root.exists()
