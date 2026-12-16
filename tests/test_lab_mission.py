"""Supervised Mission integration. In-process vehicle, no physical ROS traffic."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from fireclaw_core.infra import ai_setup, lab_exploration, lab_navigation, remote_lab, vehicle_lab
from fireclaw_core.mission import lab_contract as contract, lab_mission, station_lab
from fireclaw_core.mission.mission_scheduler import MissionScheduler

SETTINGS = ai_setup.Settings("https://example.invalid/v1", "fixture-mission-v1", "not-a-real-token")
COURSE = ((.50, 0., 0.), (.50, .4, 0.))
REQUEST = "依次去 (0.5,0) 和 (0.5,0.4)"


class Client:
    def __init__(self, session):
        self.session = session
        self.actions = []
        self.info = self.call("join")
        self.secret = self.info.pop("session")
        assert session.approve(self.info["label"])

    def call(self, action, **data):
        self.actions.append((action, data))
        if action != "join":
            data["session"] = self.secret
        # Exercise JSON conversion including tuples and the actual request budget.
        message = json.dumps(dict(action=action, **data), ensure_ascii=False).encode()
        assert len(message) <= 512
        return json.loads(json.dumps(self.session.request(json.loads(message))))


@pytest.fixture
def client(tmp_path, monkeypatch):
    vehicle = SimpleNamespace(robot=SimpleNamespace(robot_id="lab-car-01", data_dir=tmp_path),
                              inputs={"speed": .12}, path=tmp_path / "locked.toml", digest="a"*64)
    monkeypatch.setattr(lab_exploration, "_settings", lambda _: {"turn": .24})
    monkeypatch.setattr(vehicle_lab, "load_lab_vehicle", lambda _: vehicle)
    pair = Client(remote_lab.LabSession(vehicle, mission=True))
    yield pair
    pair.session.close()
    if pair.session.task and pair.session.task.thread:
        pair.session.task.thread.join(3)
        assert not pair.session.task.thread.is_alive()


def model_reply(monkeypatch, points=(), *, modify=None):
    nodes = []
    for i, step in enumerate(contract.mission_plan("lab_robot", "", points).subtasks):
        nodes.append(dict(node_id=f"point_{i}", command=step.command, task_type=step.task_type,
                          capability_required=step.capability_required, target=step.target,
                          depends_on=[f"point_{i-1}"] if i else [], belief_assumptions=[],
                          completion_goal="完成指定行动并确认停止"))
    if modify:
        modify(nodes)
    requests = []

    def post(self, body):
        requests.append(body)
        assert "lab-car-01" not in json.dumps(body)
        tools = {t["function"]["name"]: t["function"] for t in body["tools"]}
        assert "frontier_exploration" in json.dumps(tools["propose_task_graph"])
        arguments = json.dumps(dict(intent="patrol", nodes=nodes, knowledge_refs=[]))
        tool = dict(id="call_1", type="function", function=dict(name="propose_task_graph", arguments=arguments))
        msg = dict(role="assistant", content=None, tool_calls=[tool])
        return httpx.Response(200, json=dict(model=SETTINGS.model, choices=[dict(message=msg, finish_reason="tool_calls")]))

    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "_post", post)
    return requests


@pytest.mark.parametrize("points,text", [((), "自主探索建图"), (COURSE, REQUEST)])
def test_real_mission_planner_preview_without_dispatch(monkeypatch, client, points, text):
    requests = model_reply(monkeypatch, points)
    notes = []
    result = lab_mission.plan_request(text, SETTINGS, client.info, client, notes.append)
    assert result == points, notes
    assert len(requests) == 1
    assert client.session.task is None


def mission_for(client, tmp_path, route=(), *, stop=None, case=None):
    if case:
        proposal = client.call("case", case_id=case.number, source=case.digest)
        route = tuple(case.offsets())
    elif route:
        proposal = client.call("route", points=json.dumps(route))
    else:
        proposal = client.call("propose", command="自主探索建图")
    link = lab_mission.LabSubagentClient(client, client.info, proposal, route, case,
                                          stop or threading.Event(), lambda *args: None)
    return lab_mission.LabMission(tmp_path, link, REQUEST if route else "自主探索建图")


def run_course(remote):
    for i, point in enumerate(remote.route, 1):
        assert remote.structured_task.target["pose"] == dict(zip(("x", "y", "yaw"), point))
        assert remote.authorize(remote.vehicle, f"gateway-{i}")
        remote.record(dict(guard=dict(stopped=True, motion_observed=True), goals_sent=1))
        if i < len(remote.route):
            remote.next_leg(remote.task_id)
            if not remote.permitted():
                return {"status": "cancelled"}
    remote.result.update(passed_legs=i)
    return {"status": "field_completed"}


def test_scheduled_course(client, tmp_path, monkeypatch):
    monkeypatch.setattr(lab_navigation, "run_case", run_course)
    mission = mission_for(client, tmp_path, COURSE)
    outcome = mission.execute_confirmed()
    assert outcome["status"] == "succeeded", outcome
    assert [data["leg"] for action, data in client.actions if action == "dispatch"] == ["1", "2"]
    trace = mission.agent.mission_trace(mission.link.mission_id)
    assert [task["result"]["gateway_task_id"] for task in trace["subtasks"]] == ["gateway-1", "gateway-2"]
    assert all(t["status"] == "completed" for t in trace["subtasks"])



@pytest.mark.parametrize("scenario", ["explore", "partial", "route", "first_miss", "fc07", "fc10"])
def test_station_to_robot_gateway(tmp_path, monkeypatch, scenario):
    """Use the actual Robot Gateway, planning, approval, leases, plugins and memory.

    Only the model service, transport, ROS worker and physical measurements are fixtures.
    """
    from contextlib import nullcontext
    from pathlib import Path
    import sys

    from fireclaw_core.evaluation.field_curriculum import catalogue
    from fireclaw_core.evaluation.field_exploration import check_exploration
    from fireclaw_core.infra.real_draft import generate_real_robot_draft
    from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot

    monkeypatch.setenv("FIRECLAW_HOME", str(tmp_path))
    target = tmp_path / "real" / "test-01"
    generate_real_robot_draft(
        robot_id="test-01", output_dir=target, include_exploration=True, probe_frames=False,
        snapshot=VehicleHardwareSnapshot(report={"ros1": {"signals": []}}, discovery={}),
        adaptation={})
    vehicle = vehicle_lab.load_lab_vehicle(target / "fireclaw.real.toml")
    settings = lab_exploration._settings(vehicle)
    assert tmp_path in settings["output"].parents
    case = catalogue()["FC-" + scenario[2:]] if scenario.startswith("fc") else None
    points = tuple(case.offsets()) if case else (() if scenario in ("explore", "partial") else COURSE)
    client = Client(remote_lab.LabSession(vehicle, mission=case is None, acceptance=case is not None, local_only=True))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fixture = SimpleNamespace(SOCK_SEQPACKET=1, socketpair=lambda **kw: (nullcontext(), nullcontext()))
    monkeypatch.setattr(lab_exploration, "socket", fixture)
    monkeypatch.setattr(lab_navigation, "socket", fixture)
    monkeypatch.setattr(vehicle_lab, "_worker", lambda *a, **kw: nullcontext(Mock()))
    monkeypatch.setattr(lab_exploration, "_planner", lambda *a: nullcontext(Mock()))
    origin = (1., 2., .3)
    pose = [origin]
    calls = []

    def receive(_):
        return dict(status="lab_inputs_ready", driver="/fixture", detail="fixture", odom_pose=pose[0])

    def probe(_):
        return dict(pose=dict(frame_id="map", x=0., y=0., yaw=0.),
                    types={"/scan": "sensor_msgs/LaserScan", "/odom": "nav_msgs/Odometry",
                           "/move_base/status": "actionlib_msgs/GoalStatusArray", "/map": "nav_msgs/OccupancyGrid"},
                    publishers={"/scan": ["/laser"], "/odom": ["/fixture"],
                                "/move_base/status": ["/move_base"], "/map": ["/slam_gmapping"]})

    def monitor(runtime, _):
        assert runtime._owns_motion() and runtime.used and runtime.remote.permitted()
        calls.append(runtime.task_id)
        result = "timed_out" if scenario == "partial" else "succeeded"
        data = dict(status=result, resource_release_safe=True, runtime_stopped=True, goals_sent=1,
                    guard=dict(status="explore_stopped", motion_observed=True, motion_requested=True, stopped=True))
        if scenario == "fc10":
            return dict(status="failed", error="occupied",
                        data=dict(goals_sent=0, guard=dict(status="not_started", command_sent=False,
                                                           motion_requested=False, motion_observed=False),
                                  resource_release_safe=True, runtime_stopped=True, obstruction={"occupancy": 100}))
        if points:
            i = len(calls) - 1
            expected = lab_navigation.compose(origin, points[i])
            delta = lab_navigation.relative(pose[0], expected)
            assert [runtime.inputs[k] for k in ("x", "y", "yaw")] == pytest.approx(delta)
            pose[0] = expected if scenario != "first_miss" else origin
            data.update(goal_state=3, goal_reached=True, position_error=0., yaw_error=0.)
            data["guard"]["odom_pose"] = pose[0]
        else:
            folder = settings["output"] / runtime.remote.mission_id
            folder.mkdir(parents=True)
            (folder / "map.yaml").write_text("image: map.pgm\nresolution: 0.05\n")
            (folder / "map.pgm").write_bytes(b"P5\n2 2\n255\n1234")
            data.update(map_files={"yaml": str(folder / "map.yaml"), "pgm": str(folder / "map.pgm")},
                        cancellation_acknowledged=True, initial_map={"known_area_m2": 1.},
                        final_map={"known_area_m2": 2.})
        return dict(status=result, data=data)

    monkeypatch.setattr(vehicle_lab, "_receive", receive)
    monkeypatch.setattr(lab_exploration._Run, "probe", probe)
    monkeypatch.setattr(lab_exploration._Run, "_monitor", monitor)
    monkeypatch.setattr(lab_navigation._NavigationRun, "_monitor", monitor)
    notes = []
    if case:
        mission = mission_for(client, tmp_path, case=case)
        status = mission.execute_confirmed()["status"]
        assert status == "succeeded" if scenario == "fc07" else status != "succeeded"
        assert mission.link.result["status"] == ("field_completed" if scenario == "fc07" else "field_rejected")
    else:
        requests = model_reply(monkeypatch, points)
        original_call = client.call
        client.call = lambda action, **kw: client.info if action == "join" else original_call(action, **kw)
        def inputs():
            yield REQUEST if points else "自主探索建图"
            assert not calls and client.session.task.phase == "proposed"
            yield "确认执行"
            station.worker.join(10)
            assert not station.worker.is_alive() and not station.disconnected.is_set(), notes
            yield "/back"
        values = inputs()
        station = station_lab.StationLab(client, SETTINGS, notes.append, lambda _: next(values), root=tmp_path)
        station.run()
        assert len(requests) == 1
    task = client.session.task
    assert task.phase == "finished", notes
    expected = 1 if scenario in ("first_miss", "fc10") else max(1, len(points))
    assert len(calls) == expected, (notes, task.result)
    assert len({c for c in calls}) == expected
    folder = tmp_path / "lab-missions" / task.mission_id
    plan = json.loads((folder / "plan.jsonl").read_text().splitlines()[-1])
    assert (plan["execution_status"] == "succeeded") == (scenario in ("explore", "route", "fc07")), (notes, plan)
    history = (folder / "mission.jsonl").read_text()
    assert all(task_id in history for task_id in calls)
    assert client.secret not in history and task.ticket not in history
    if not points:
        report = check_exploration(vehicle.robot, memory=Path(settings["memory"]), maps=settings["output"])
        assert report["status"] == "evidence_linked", report
        assert report["session_id"] == task.mission_id
        assert report["task_id"] == calls[0]
        if scenario == "partial":
            assert "timed_out" in history and task.result["status"] == "explore_partial"
    if scenario == "first_miss":
        assert task.result["status"] == "field_incomplete"


def test_plan_expiry_and_cancel_block_dispatch(client, tmp_path):
    from datetime import datetime, timedelta, timezone

    now = [datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)]
    proposal = client.call("propose", command="自主探索建图")
    link = lab_mission.LabSubagentClient(client, client.info, proposal, (), None, threading.Event(), lambda *_: None)
    expired = lab_mission.LabMission(tmp_path / "exp", link, "自主探索建图", clock=lambda: now[0])
    now[0] += timedelta(seconds=46)
    with pytest.raises(lab_mission.PlanArtifactError):
        expired.execute_confirmed()
    assert not any(action == "dispatch" for action, _ in client.actions)
    assert json.loads((expired.path / "plan.jsonl").read_text().splitlines()[-1])["status"] == "expired"
    client.call("stop", ticket=proposal["ticket"])

    proposal2 = client.call("propose", command="自主探索建图")
    link2 = lab_mission.LabSubagentClient(client, client.info, proposal2, (), None, threading.Event(), lambda *_: None)
    cancelled = lab_mission.LabMission(tmp_path / "can", link2, "自主探索建图")
    cancelled.cancel_preview()
    with pytest.raises(lab_mission.PlanArtifactError):
        cancelled.execute_confirmed()
    assert not any(action == "dispatch" for action, _ in client.actions)
    assert json.loads((cancelled.path / "plan.jsonl").read_text().splitlines()[-1])["status"] == "invalidated"
    assert client.session.task.phase == "finished" and client.session.task.result["status"] == "cancelled"


def test_one_use_plan_cannot_replay(client, tmp_path, monkeypatch):
    monkeypatch.setattr(lab_navigation, "run_case", run_course)
    mission = mission_for(client, tmp_path, COURSE)
    assert mission.execute_confirmed()["status"] == "succeeded"
    dispatches = [d for a, d in client.actions if a == "dispatch"]
    assert len(dispatches) == 2
    with pytest.raises(lab_mission.PlanArtifactError):
        mission.execute_confirmed()
    assert len([d for a, d in client.actions if a == "dispatch"]) == 2


def test_station_lab_expired_preview_stays_connected(client, tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = [datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)]
    orig_cls = lab_mission.LabMission
    monkeypatch.setattr(lab_mission, "LabMission",
                        lambda root, link, cmd: orig_cls(root, link, cmd, clock=lambda: now[0]))
    monkeypatch.setattr(station_lab.lab_mission, "plan_request", lambda *a: ())
    original_call = client.call
    client.call = lambda action, **kw: client.info if action == "join" else original_call(action, **kw)
    notes = []

    def inputs():
        yield "自主探索建图"
        now[0] += timedelta(seconds=46)
        yield "确认执行"
        station.worker.join(5)
        assert not station.worker.is_alive() and not station.disconnected.is_set()
        yield "/back"

    values = inputs()
    station = station_lab.StationLab(client, SETTINGS, notes.append, lambda _: next(values), root=tmp_path)
    station.run()
    assert not any(action == "dispatch" for action, _ in client.actions)
    assert any("失效" in note for note in notes), notes
    assert client.session.closed


def test_out_of_order_and_tampered_dispatch_rejected(client, tmp_path):
    proposal = client.call("route", points=json.dumps(COURSE))
    link = lab_mission.LabSubagentClient(client, client.info, proposal, COURSE, None, threading.Event(), lambda *_: None)
    entry = SimpleNamespace(robot_id="lab-car-01")

    leg1 = contract.leg_task("lab-car-01", link.mission_id, COURSE, 1, client.info["label"]).to_dict()
    leg2 = contract.leg_task("lab-car-01", link.mission_id, COURSE, 2, client.info["label"]).to_dict()
    tampered = json.loads(json.dumps(leg1))
    tampered["target"]["pose"]["x"] = 0.99

    with pytest.raises(ValueError, match="Mission dispatch rejected"):
        link.submit_task(entry, structured_task=tampered)
    with pytest.raises(ValueError, match="Mission dispatch rejected"):
        link.submit_task(entry, structured_task=leg2)
    with pytest.raises(ValueError, match="Unexpected mission dispatch"):
        client.call("dispatch", ticket=proposal["ticket"], leg="2",
                    signature=contract.dispatch_digest(
                        contract.leg_task("lab-car-01", link.mission_id, COURSE, 2, client.info["label"]),
                        COURSE, ""))
    with pytest.raises(ValueError, match="Mission task mismatch"):
        client.call("dispatch", ticket=proposal["ticket"], leg="1", signature="sha256:" + "0" * 64)

    assert link.submit_task(entry, structured_task=leg1)["status"] == "accepted"
    # Out-of-order heartbeat sequence must not advance sequence or extend deadline.
    client.call("heartbeat", ticket=proposal["ticket"], sequence="2")
    assert client.session.task.sequence == 0
    with pytest.raises(ValueError, match="Wrong robot"):
        link.get_task_trace(SimpleNamespace(robot_id="other"), "leg-1")
    with pytest.raises(ValueError, match="Unexpected task trace"):
        link.get_task_trace(entry, "leg-2")
    assert not link.stop.is_set()
    client.call("stop", ticket=proposal["ticket"])


def test_station_to_robot_gateway_mid_run_stop(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import sys

    from fireclaw_core.infra.real_draft import generate_real_robot_draft
    from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot

    monkeypatch.setenv("FIRECLAW_HOME", str(tmp_path))
    target = tmp_path / "real" / "test-02"
    generate_real_robot_draft(
        robot_id="test-02", output_dir=target, include_exploration=True, probe_frames=False,
        snapshot=VehicleHardwareSnapshot(report={"ros1": {"signals": []}}, discovery={}),
        adaptation={})
    vehicle = vehicle_lab.load_lab_vehicle(target / "fireclaw.real.toml")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fixture = SimpleNamespace(SOCK_SEQPACKET=1, socketpair=lambda **kw: (nullcontext(), nullcontext()))
    monkeypatch.setattr(lab_exploration, "socket", fixture)
    monkeypatch.setattr(vehicle_lab, "_worker", lambda *a, **kw: nullcontext(Mock()))
    monkeypatch.setattr(lab_exploration, "_planner", lambda *a: nullcontext(Mock()))
    monkeypatch.setattr(vehicle_lab, "_receive", lambda _: dict(
        status="lab_inputs_ready", driver="/fixture", detail="fixture", odom_pose=(0., 0., 0.)))
    monkeypatch.setattr(lab_exploration._Run, "probe", lambda _: dict(
        pose=dict(frame_id="map", x=0., y=0., yaw=0.),
        types={"/scan": "sensor_msgs/LaserScan", "/odom": "nav_msgs/Odometry",
               "/move_base/status": "actionlib_msgs/GoalStatusArray", "/map": "nav_msgs/OccupancyGrid"},
        publishers={"/scan": ["/laser"], "/odom": ["/fixture"],
                    "/move_base/status": ["/move_base"], "/map": ["/slam_gmapping"]}))

    entered, cancelled_seen = threading.Event(), threading.Event()

    def stop_monitor(runtime, cancellation_requested):
        entered.set()
        deadline = threading.Event()
        while not deadline.wait(0.02):
            if runtime.cancel.is_set() or (cancellation_requested and cancellation_requested()) or not runtime.remote.permitted():
                cancelled_seen.set()
                return dict(status="cancelled", data=dict(
                    status="cancelled", resource_release_safe=True, runtime_stopped=True, goals_sent=1,
                    guard=dict(status="explore_stopped", motion_observed=True, motion_requested=True, stopped=True)))

    monkeypatch.setattr(lab_exploration._Run, "_monitor", stop_monitor)
    client1 = Client(remote_lab.LabSession(vehicle, mission=True, local_only=True))
    orig_call = client1.call
    client1.call = lambda action, **kw: client1.info if action == "join" else orig_call(action, **kw)
    model_reply(monkeypatch, ())
    notes1 = []

    def stop_inputs():
        yield "自主探索建图"
        yield "确认执行"
        assert entered.wait(5)
        yield "停车"
        station1.worker.join(8)
        assert not station1.worker.is_alive() and not station1.disconnected.is_set(), notes1
        yield "/back"

    v1 = stop_inputs()
    station1 = station_lab.StationLab(client1, SETTINGS, notes1.append, lambda _: next(v1), root=tmp_path / "s1")
    station1.run()
    assert cancelled_seen.is_set()
    assert client1.session.task.result["status"] == "explore_incomplete"
    plan1 = json.loads((tmp_path / "s1" / "lab-missions" / client1.session.task.mission_id / "plan.jsonl").read_text().splitlines()[-1])
    assert plan1["status"] == "execution_failed" and plan1["execution_status"] != "succeeded"


def test_station_to_robot_gateway_second_leg_miss(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import sys

    from fireclaw_core.infra.real_draft import generate_real_robot_draft
    from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot

    monkeypatch.setenv("FIRECLAW_HOME", str(tmp_path))
    target = tmp_path / "real" / "test-03"
    generate_real_robot_draft(
        robot_id="test-03", output_dir=target, include_exploration=True, probe_frames=False,
        snapshot=VehicleHardwareSnapshot(report={"ros1": {"signals": []}}, discovery={}),
        adaptation={})
    vehicle = vehicle_lab.load_lab_vehicle(target / "fireclaw.real.toml")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    fixture = SimpleNamespace(SOCK_SEQPACKET=1, socketpair=lambda **kw: (nullcontext(), nullcontext()))
    monkeypatch.setattr(lab_exploration, "socket", fixture)
    monkeypatch.setattr(lab_navigation, "socket", fixture)
    monkeypatch.setattr(vehicle_lab, "_worker", lambda *a, **kw: nullcontext(Mock()))
    monkeypatch.setattr(lab_exploration, "_planner", lambda *a: nullcontext(Mock()))
    pose = [(0., 0., 0.)]
    monkeypatch.setattr(vehicle_lab, "_receive", lambda _: dict(
        status="lab_inputs_ready", driver="/fixture", detail="fixture", odom_pose=pose[0]))
    monkeypatch.setattr(lab_exploration._Run, "probe", lambda _: dict(
        pose=dict(frame_id="map", x=0., y=0., yaw=0.),
        types={"/scan": "sensor_msgs/LaserScan", "/odom": "nav_msgs/Odometry",
               "/move_base/status": "actionlib_msgs/GoalStatusArray", "/map": "nav_msgs/OccupancyGrid"},
        publishers={"/scan": ["/laser"], "/odom": ["/fixture"],
                    "/move_base/status": ["/move_base"], "/map": ["/slam_gmapping"]}))

    three_legs = ((0.4, 0.0, 0.0), (0.8, 0.0, 0.0), (0.0, 0.0, 0.0))
    leg_calls = []

    def nav_monitor(runtime, _):
        leg_calls.append(runtime.task_id)
        if len(leg_calls) == 1:
            pose[0] = (0.4, 0.0, 0.0)
        return dict(status="succeeded", data=dict(
            status="succeeded", resource_release_safe=True, runtime_stopped=True, goals_sent=1,
            goal_state=3, goal_reached=True, position_error=0., yaw_error=0.,
            guard=dict(status="explore_stopped", motion_observed=True, motion_requested=True, stopped=True,
                       odom_pose=pose[0])))

    monkeypatch.setattr(lab_navigation._NavigationRun, "_monitor", nav_monitor)
    client2 = Client(remote_lab.LabSession(vehicle, mission=True, local_only=True))
    proposal = client2.call("route", points=json.dumps(three_legs))
    link2 = lab_mission.LabSubagentClient(client2, client2.info, proposal, three_legs, None, threading.Event(), lambda *_: None)
    mission2 = lab_mission.LabMission(tmp_path / "s2", link2, "三段巡检")
    outcome2 = mission2.execute_confirmed()
    assert outcome2["status"] != "succeeded"
    assert len(leg_calls) == 2
    assert link2.result["status"] == "field_incomplete" and link2.result["passed_legs"] == 1
    plan2 = json.loads((mission2.path / "plan.jsonl").read_text().splitlines()[-1])
    assert plan2["status"] == "execution_failed" and plan2["execution_status"] == "failed"


@pytest.mark.parametrize("case_kind", ["reordered", "out_of_bounds", "fabricated_pose", "digits_in_explore", "mission_disabled"])
def test_plan_request_rejects_invalid_model_plans(monkeypatch, client, tmp_path, case_kind):
    if case_kind == "mission_disabled":
        vehicle = SimpleNamespace(robot=SimpleNamespace(robot_id="lab-car-02", data_dir=tmp_path),
                                  inputs={"speed": .12}, path=tmp_path / "locked2.toml", digest="b" * 64)
        remote_only = Client(remote_lab.LabSession(vehicle, mission=False))
        try:
            notes = []
            model_reply(monkeypatch, COURSE)
            assert lab_mission.plan_request(REQUEST, SETTINGS, remote_only.info, remote_only, notes.append) is None
            assert notes
            with pytest.raises(ValueError, match="Task mismatch"):
                remote_only.call("route", points=json.dumps(COURSE))
            assert remote_only.session.task is None
        finally:
            remote_only.session.close()
        return
    if case_kind == "digits_in_explore":
        model_reply(monkeypatch, ())
        with pytest.raises(ValueError):
            lab_mission.plan_request("探索 2 次", SETTINGS, client.info, client, lambda _: None)
        assert client.session.task is None
        return
    if case_kind == "reordered":
        def swap_targets(nodes):
            nodes[0]["target"], nodes[1]["target"] = nodes[1]["target"], nodes[0]["target"]
        model_reply(monkeypatch, COURSE, modify=swap_targets)
        with pytest.raises(ValueError):
            lab_mission.plan_request(REQUEST, SETTINGS, client.info, client, lambda _: None)
    elif case_kind == "out_of_bounds":
        model_reply(monkeypatch, ((0.5, 0.0, 0.0),), modify=lambda nodes: nodes[0]["target"]["pose"].update(x=1.5))
        with pytest.raises(ValueError):
            lab_mission.plan_request("去 (1.5,0)", SETTINGS, client.info, client, lambda _: None)
    elif case_kind == "fabricated_pose":
        notes = []
        model_reply(monkeypatch, ((0.5, 0.0, 0.0),), modify=lambda nodes: nodes[0]["target"]["pose"].update(y=0.3))
        assert lab_mission.plan_request("去 (0.5,0)", SETTINGS, client.info, client, notes.append) is None
        assert notes
    assert client.session.task is None


