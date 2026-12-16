"""No ROS master, hardware or motion publishing in these tests."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from types import SimpleNamespace as NS
import sys
from unittest.mock import Mock

import pytest

from fireclaw_core import __main__
from fireclaw_core.infra import vehicle_lab as lab
from fireclaw_core.infra.real_draft import generate_real_robot_draft
from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot
from fireclaw_core.mission.mission_cli import main
from fireclaw_core.ros import ros1_lab as worker


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRECLAW_HOME", str(tmp_path))
    target = tmp_path / "real" / "test-01"
    generate_real_robot_draft(
        robot_id="test-01", output_dir=target, include_exploration=True, probe_frames=False,
        snapshot=VehicleHardwareSnapshot(report={"ros1": {"signals": []}}, discovery={}),
        adaptation={},
    )
    return target / "fireclaw.real.toml"


def test_lab_switch_is_local_and_read_only(profile, monkeypatch, capsys):
    original = profile.read_bytes()
    monkeypatch.setattr(sys, "argv", ["fireclaw", "lab", "--offline", "--json"])
    assert __main__.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "lab_profile_checked"
    assert report["engineering_accepted"] is False
    cmd = ["hardware-safety", "preflight", "--profile", str(profile), "--offline", "--json"]
    assert main([*cmd, "--lab"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert main(cmd) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert profile.read_bytes() == original
    assert not lab.load_lab_vehicle(None).state_path.exists()


@pytest.mark.parametrize("args", [["--jog", "--json"], ["--jog", "--offline"], ["--j"]])
def test_no_motion_via_scripts_or_abbreviations(profile, args):
    with pytest.raises(SystemExit) as err:
        main(["lab", *args])
    assert err.value.code == 2


def test_noninteractive_and_multiple_profiles_fail_closed(profile, monkeypatch):
    v = lab.load_lab_vehicle(None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError, match="交互终端"):
        lab._run(v, offline=False, jog=True)
    extra = profile.parents[1] / "other" / profile.name
    extra.parent.mkdir()
    extra.write_bytes(profile.read_bytes())
    with pytest.raises(ValueError, match="--profile"):
        lab.load_lab_vehicle(None)


@pytest.mark.parametrize("old,new", [
    ('mode = "real"', 'mode = "simulation"'),
    ("profile_reviewed = false", "profile_reviewed = true"),
    ("dry_run = true", "dry_run = false"),
    ("real_exploration_enabled = false", "real_exploration_enabled = true"),
    ('id = "test-01"\nmode', 'id = "other"\nmode'),
    ("max_linear_velocity = 0.3", "max_linear_velocity = nan"),
    ("[-0.25, -0.2]", "[-1.25, -0.2]"),
])
def test_field_simulation_wrong_identity_and_unsafe_profiles_rejected(profile, old, new):
    data = profile.read_text()
    assert old in data
    profile.write_text(data.replace(old, new))
    with pytest.raises(ValueError):
        lab.load_lab_vehicle(profile)


def test_confirmation_cannot_survive_profile_change(profile, monkeypatch):
    v = lab.load_lab_vehicle(profile)
    def confirm(*_):
        profile.write_bytes(profile.read_bytes() + b"\n")
        return True
    monkeypatch.setattr(lab, "_confirm", confirm)
    link = Mock()
    with pytest.raises(ValueError, match="变化"):
        lab._jog(v, link, "/driver")
    link.sendall.assert_not_called()
    assert not v.state_path.exists()


def test_frozen_admission_and_existing_leases_block_lab(profile):
    v = lab.load_lab_vehicle(profile)
    leases = lab.SqliteResourceLeaseManager(lab.SqliteAuthoritativeRuntimeStore(v.state_path))
    owner = dict(robot_id=v.robot.robot_id, owner_id="other", operation_id="test")
    leases.acquire(**owner, resource_names=("robot_motion",), ttl_seconds=60)
    with pytest.raises(ValueError, match="占用"):
        lab._run(v, offline=False, jog=False)
    leases.release(**owner)
    leases.close_admission(task_id="emergency-test", source="operator_emergency",
                           reason="test", closed_at=datetime.now(timezone.utc).isoformat())
    with pytest.raises(ValueError, match="未恢复"):
        lab._run(v, offline=False, jog=False)
    assert leases.admission_state()["source"] == "operator_emergency"


@pytest.mark.parametrize("confirmed", [True, False])
def test_stop_proof_is_not_replaced_by_lab_success(profile, monkeypatch, confirmed):
    v = lab.load_lab_vehicle(profile)
    monkeypatch.setattr(lab, "_confirm", lambda *_: True)
    monkeypatch.setattr(lab, "_supervise", lambda *_: {"status": "test", "stopped": confirmed})
    lab._jog(v, Mock(), "/driver")
    leases = lab.SqliteResourceLeaseManager(lab.SqliteAuthoritativeRuntimeStore(v.state_path))
    assert leases.admission_state()["closed"] is not confirmed
    assert not leases.active()
    assert "lab.jog.finished" in v.robot.event_path.read_text()
    assert "profile_reviewed = false" in profile.read_text()


@pytest.mark.parametrize("bad", ["sim", "clock", "publisher", "subscriber", "remote", "replay"])
def test_graph_conflicts_block(bad, monkeypatch):
    master = Mock()
    pubs = [("/s", ["/lidar"]), ("/o", ["/base"])]
    subs = [("/cmd_vel", ["/base"])]
    master.getSystemState.return_value = pubs, subs, []
    master.getTopicTypes.return_value = [
        ("/s", "sensor_msgs/LaserScan"), ("/o", "nav_msgs/Odometry"), ("/cmd_vel", "geometry_msgs/Twist")
    ]
    master.hasParam.return_value = False
    master.lookupNode.return_value = "local"
    monkeypatch.setattr(worker, "_local", lambda uri: uri != "remote")
    cfg = dict(scan_topic="/s", odom_topic="/o", cmd_vel_topic="/cmd_vel")
    assert worker.check_graph(master, cfg)[0] == "/base"
    if bad == "sim":
        master.hasParam.return_value = master.getParam.return_value = True
    elif bad == "clock":
        pubs.append(("/clock", ["/gazebo"]))
    elif bad == "publisher":
        pubs.append(("/cmd_vel", ["/teleop"]))
    elif bad == "subscriber":
        subs[0][1].append("/other")
    elif bad == "remote":
        master.lookupNode.return_value = "remote"
    else:
        pubs.append(("/original", ["/play_123"]))
    with pytest.raises(ValueError):
        worker.check_graph(master, cfg)


def test_clearance_blind_spots_obstacles_and_invalid_samples():
    pose = NS(translation=NS(x=0, y=0), rotation=NS(x=0, y=0, z=0, w=1))
    scan = NS(angle_min=-math.pi, angle_increment=math.pi / 180, range_min=0.1,
              range_max=5.0, ranges=[2.0]*360)
    assert worker._clearance(scan, pose, .3) == pytest.approx(1.7)
    scan.ranges[180] = 0.55
    assert worker._clearance(scan, pose, .3) == pytest.approx(.25)
    with pytest.raises(ValueError, match="0.3"):
        worker._clearance(scan, pose, .3, worker.EXPLORE_CLEARANCE)
    scan.ranges[180] = 0.39
    with pytest.raises(ValueError, match="不足"):
        worker._clearance(scan, pose, .3)
    scan.ranges[150:210] = [math.nan]*60
    with pytest.raises(ValueError, match="回波"):
        worker._clearance(scan, pose, .3)


@pytest.mark.parametrize("case,expected", [
    ("ok", "jog_stopped"), ("stop", "interrupted"), ("silent", "stop_unconfirmed"),
    ("no_motion", "no_motion_observed"), ("lost_connection", "interrupted"),
])
def test_jog_stops_and_never_restarts(case, expected, monkeypatch):
    now = [0.]
    def wait(delay):
        now[0] += delay
    monkeypatch.setattr(worker, "time", NS(monotonic=lambda: now[0], sleep=wait))
    messages = []
    feedback = Mock()
    feedback.stationary.side_effect = lambda after: now[0] >= after + .5 and case != "silent"
    def observe(msg):
        messages.append((now[0], msg.linear.x))
        if case != "no_motion" and msg.linear.x:
            feedback.moved = True
    publisher = Mock()
    publisher.publish.side_effect = observe
    publisher.get_num_connections.side_effect = lambda: int(case != "lost_connection" or not messages)
    result = worker._pulse(publisher, feedback, lambda: NS(linear=NS(x=0)),
                           lambda: case != "stop" or now[0] < .08, 1.0)
    assert result["status"] == expected
    first_zero = next(i for i, (_, speed) in enumerate(messages) if not speed)
    assert messages[first_zero][0] <= worker.JOG_SECONDS
    assert all(0 < speed <= worker.MAX_SPEED for _, speed in messages[:first_zero])
    assert all(speed == 0 for _, speed in messages[first_zero:])
    if case in {"lost_connection", "stop"}:
        assert messages[first_zero][0] <= .08


@pytest.mark.parametrize("args", [["--offline"], ["--jog"], ["--json"]])
def test_exploration_cannot_combine_modes(args):
    with pytest.raises(SystemExit):
        main(["lab", "--explore", *args])


def test_exploration_interactive_only(profile, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(ValueError, match="交互终端"):
        lab._run(lab.load_lab_vehicle(profile), offline=False, jog=False, explore=True)


def test_lab_private_launch_does_not_include_chassis(profile):
    from xml.etree import ElementTree
    from fireclaw_core.infra import lab_exploration as exp
    vehicle = lab.load_lab_vehicle(profile)
    settings = exp._settings(vehicle)
    root = ElementTree.fromstring(exp._launch_xml(vehicle, settings, "fixture"))
    assert len(root.findall("include")) == 1
    assert root.find("include").get("file").endswith("/fireclaw_exploration_real.launch")
    args = {a.get("name"): a.get("value") for a in root.findall("include/arg")}
    assert args["cmd_vel_topic"] == "/fireclaw_lab/proposal"
    assert args["allow_reverse"] == "false"
    assert float(args["max_linear_velocity"]) <= .12
    assert float(args["max_angular_velocity"]) <= .24
    timer = "param[@name='/move_base/oscillation_timeout']"
    assert root.find(timer) is None
    for leg in (1, 3):
        course = ElementTree.fromstring(exp._launch_xml(vehicle, dict(settings, leg=leg, return_leg=leg == 3), "fixture"))
        assert course.find(timer).get("value") == "18.0"
        distance = course.find("param[@name='/move_base/oscillation_distance']")
        assert (distance.get("value") if distance is not None else None) == ("0.10" if leg == 3 else None)
    profile.write_text(profile.read_text().replace('cmd_vel_topic = "/cmd_vel"', 'cmd_vel_topic = "/other/cmd_vel"'))
    with pytest.raises(ValueError, match="cmd_vel"):
        exp._settings(lab.load_lab_vehicle(profile))


@pytest.mark.parametrize("x,yaw,age", [
    (-.01, 0, 0), (.121, 0, 0), (.11, -.25, 0), (math.nan, 0, 0),
    (0, math.inf, 0), (.1, 0, .32), (.1, .20, -1),
])
def test_exploration_drops_invalid_proposals(x, yaw, age):
    import socket
    import time
    first, second = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with first, second, pytest.raises(ValueError):
        first.send(json.dumps([time.monotonic()-age, x, yaw]).encode())
        worker._proposal(second, dict(speed=.12, turn=.24), Mock, None)


def test_exploration_zeroes_aged_held_proposal_without_aborting():
    import socket
    import time
    first, second = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with first, second:
        held = [time.monotonic() - 0.35, 0.10, 0.15]
        next_last, msg = worker._proposal(
            second,
            dict(speed=.12, turn=.24),
            lambda: NS(linear=NS(x=0.), angular=NS(z=0.)),
            held,
        )
    assert next_last is None
    assert (msg.linear.x, msg.angular.z) == (0.0, 0.0)


def test_exploration_stops_on_planner_exit_and_does_not_resume():
    import socket
    import time
    first, second = socket.socketpair(type=socket.SOCK_SEQPACKET)
    feedback = Mock(cfg={"speed": .12, "turn": .24})
    feedback.stationary.return_value = True
    publisher = Mock()
    publisher.get_num_connections.return_value = 1
    published = []

    def observe(msg):
        published.append((msg.linear.x, msg.angular.z))
        if msg.linear.x:
            feedback.moved = True
            first.send(b"done")
            first.send(json.dumps([time.monotonic(), .11, 0]).encode())

    publisher.publish.side_effect = observe
    with first, second:
        first.send(json.dumps([time.monotonic(), .1, .2]).encode())
        result = worker._follow(publisher, feedback, lambda: NS(linear=NS(x=0.), angular=NS(z=0.)),
                                lambda: len(published) < 5, second)
    assert result["stopped"] and result["motion_observed"] and result["status"] == "explore_stopped"
    assert published == [(.1, .2), (0., 0.)]


def test_exploration_motion_stall_counts_continuous_drive_only(monkeypatch):
    import socket
    now = [0.0]

    def wait(delay):
        now[0] += delay

    monkeypatch.setattr(worker, "time", NS(monotonic=lambda: now[0], sleep=wait))
    first, second = socket.socketpair(type=socket.SOCK_SEQPACKET)
    feedback = Mock(cfg={"speed": .12, "turn": .24}, moved=False)
    feedback.stationary.return_value = True
    publisher = Mock()
    publisher.get_num_connections.return_value = 1

    ticks = [0]

    def observe(_msg):
        ticks[0] += 1
        if ticks[0] < 25 and ticks[0] % 5 == 0:
            first.send(json.dumps([now[0], 0.10, 0.0]).encode())
        elif ticks[0] == 25:
            first.send(json.dumps([now[0], 0.0, 0.0]).encode())
        elif ticks[0] >= 70 and ticks[0] % 5 == 0:
            first.send(json.dumps([now[0], 0.10, 0.0]).encode())

    publisher.publish.side_effect = observe
    with first, second:
        first.send(json.dumps([now[0], 0.10, 0.0]).encode())
        result = worker._follow(
            publisher,
            feedback,
            lambda: NS(linear=NS(x=0.), angular=NS(z=0.)),
            lambda: True,
            second,
        )
    assert result["status"] == "interrupted"
    assert "未观察到实际运动" in result["detail"]
    assert now[0] >= 5.0


def test_validate_tolerates_small_jitter_and_reports_runaway_values():
    import time
    now = time.monotonic()
    wall = time.time()
    odom_header = NS(frame_id="odom", stamp=NS(to_sec=lambda: wall))
    scan_header = NS(frame_id="laser", stamp=NS(to_sec=lambda: wall))
    scan = NS(header=scan_header, angle_min=-math.pi, angle_increment=math.pi / 180,
              range_min=0.1, range_max=5.0, ranges=[2.0] * 360)
    tf = NS(translation=NS(x=0, y=0), rotation=NS(x=0, y=0, z=0, w=1))
    fb = worker.Feedback(
        dict(odom_frame="odom", scan_frame="laser", base_frame="base_footprint", radius=0.3, explore=True),
        lambda _stamp: tf,
    )
    fb.scan = (now, scan, tf)
    fb.odom = (now, NS(header=odom_header, child_frame_id="base_footprint",
                       twist=NS(twist=NS(linear=NS(x=-0.03, y=0.03), angular=NS(z=0.40)))))
    assert fb.validate(stationary=False) == pytest.approx(1.7)
    fb.odom = (now, NS(header=odom_header, child_frame_id="base_footprint",
                       twist=NS(twist=NS(linear=NS(x=-0.10, y=0.0), angular=NS(z=0.0)))))
    with pytest.raises(ValueError, match=r"检测到异常运动 \(vx=-0\.100"):
        fb.validate(stationary=False)


@pytest.mark.parametrize("outcome", ["decline", "partial", "lost_stop"])
def test_exploration_gateway_matches_plans_confirms_and_records(profile, monkeypatch, outcome):
    from fireclaw_core.infra import lab_exploration as exp
    vehicle = lab.load_lab_vehicle(profile)
    original = profile.read_bytes()
    settings = exp._settings(vehicle)
    runtime = exp._Run(vehicle, "/fixture", Mock(), Mock())
    samples = {
        "pose": {"frame_id": "map", "x": 1., "y": 2., "yaw": 0.},
        "types": {"/scan": "sensor_msgs/LaserScan", "/odom": "nav_msgs/Odometry",
                  "/move_base/status": "actionlib_msgs/GoalStatusArray", "/map": "nav_msgs/OccupancyGrid"},
        "publishers": {"/scan": ["/laser"], "/odom": ["/fixture"],
                       "/move_base/status": ["/move_base"], "/map": ["/slam_gmapping"]},
    }
    monkeypatch.setattr(runtime, "probe", lambda: samples)
    monkeypatch.setattr(lab, "_confirm", lambda *args, **kwargs: outcome != "decline")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    def monitor(_):
        assert runtime.approved_until > 0 and runtime.used and runtime._owns_motion()
        if outcome == "lost_stop":
            raise ConnectionError("lost guard")
        return {"status": "timed_out", "error": "exploration_budget_elapsed", "data": {
            "guard": {"motion_observed": True, "stopped": True}, "resource_release_safe": True,
            "runtime_stopped": True, "cancellation_acknowledged": True,
            "map_files": {"yaml": "map.yaml", "pgm": "map.pgm"}}}

    monkeypatch.setattr(runtime, "_monitor", monitor)
    result = exp._agent_run(vehicle, settings, runtime, "lab-fixture")
    assert profile.read_bytes() == original
    events = [json.loads(line)["type"] for line in vehicle.robot.event_path.read_text().splitlines()]
    assert "robot_agent.plan_accepted" in events and "authorization.requested" in events
    assert ("lab.explore.confirmed" in events) == (outcome != "decline")
    assert runtime.used == (outcome != "decline")
    assert runtime.leases.admission_state()["closed"] == (outcome == "lost_stop")
    assert result["status"] == {"partial": "explore_partial", "decline": "cancelled",
                                "lost_stop": "explore_incomplete"}[outcome]
    if outcome == "partial":
        memory = Path(settings["memory"]).read_text()
        assert "explore_unknown_area" in memory and "map.yaml" in memory
        assert not runtime.leases.active(robot_id=vehicle.robot.robot_id)
        assert runtime.execute({"duration_seconds": 10})["error"] == "lab_permission_missing"
