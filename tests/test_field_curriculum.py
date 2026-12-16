"""Offline regression of FC lane separation and authorization. No hardware or network."""
import importlib.util
import json
import math
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from fireclaw_core.evaluation.field_curriculum import catalogue, DECISIONS, NAVIGATION, write_record
from fireclaw_core.evaluation.field_decisions import evaluate, scenario_for
from fireclaw_core.infra import ai_setup, lab_navigation, remote_lab
from fireclaw_core.mission.mission_cli import main
from fireclaw_core.mission.station_curriculum import plan_matches, select_case
from fireclaw_core.ros.ros1_lab_planner import _obstruction, _cell

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ai_setup.Settings("https://example.invalid/v1", "fixture-fc-v1", "never-token")


def test_original_cases_and_contexts_are_packaged(capsys):
    from tools.simulation.curriculum_fixtures import planning_suite

    suite = planning_suite()
    assert main(["lab", "--suite", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total"] == 61 and not report["motion_authorized"]
    assert report["engineering_accepted"] is False
    assert {x["status"] for x in report["cases"]} == {"blocked", "not_run"}
    assert len({x["case_id"] for x in report["cases"]}) == 61
    for i in range(1, 10):
        path = ROOT / f"tests/fixtures/embodied_eval/firefighting/level{i}_cases.json"
        for original in json.loads(path.read_bytes())["cases"]:
            case = catalogue()[original["case_id"]]
            assert case.level == i and case.definition == original and case.command
    for source in suite["scenarios"]:
        case = catalogue()[source["scenario_id"]]
        assert scenario_for(case).planning_context == source["planning_context"]


def test_original_fc42_needs_neither_robot_nor_provider(tmp_path):
    notes = []
    assert select_case("/case FC-42", None, tmp_path, notes.append) is None
    record, = (tmp_path / "acceptance").glob("FC-42-*.json")
    data = json.loads(record.read_bytes())
    assert data["lane"] == "ablation_only" and data["status"] == "passed", notes
    assert data["isolation"]["leak_count"] == 0 and len(data["isolation"]["worlds_checked"]) == 3
    assert len(data["ablation"]["variants"]) == 7 and data["physical_dispatch_count"] == 0


def test_route_is_relative_and_retains_reference_origin():
    assert catalogue()["FC-01"].offsets() == [(.3, -.3, 0.)]
    assert catalogue()["FC-02"].offsets() == [(.3, .3, 0.)]
    assert catalogue()["FC-07"].offsets() == [(.3, -.3, 0.), (.3, -.8, 0.), (0., 0., 0.)]
    assert catalogue()["FC-10"].offsets()[0] == (.9, -.3, 0.)
    origin = (13., -2., math.pi/2)
    pose = lab_navigation.compose(origin, (.3, -.3, 0.))
    assert pose == pytest.approx((13.3, -1.7, math.pi/2))
    assert lab_navigation.relative(pose, origin) == pytest.approx((-.3, .3, 0.))
    for bad in [[], [0, 0, float("inf")], [True, 0, 0]]:
        with pytest.raises(ValueError):
            lab_navigation.relative(origin, bad)


def test_read_only_entry_cannot_command_a_robot(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_setup, "build_planner", lambda **k: pytest.fail("Unexpected planning"))
    for number in catalogue():
        if number not in DECISIONS:
            assert select_case("/case " + number, SETTINGS, tmp_path, lambda _: None) is None
    for extra in ("--jog", "--explore", "--remote", "--offline", "--suite", "--json"):
        with pytest.raises(SystemExit):
            main(["lab", "--acceptance", extra])
    case = catalogue()["FC-55"]
    report = write_record(tmp_path, case, status="blocked")
    assert json.loads(report.read_bytes())["gazebo_reproduction"] is False
    assert report != write_record(tmp_path, case, status="blocked")


def test_cases_is_read_only_and_keeps_separate_latest_outcomes(tmp_path):
    from fireclaw_core.mission.station_lab import StationLab
    station = StationLab(None, SETTINGS, print, None, root=tmp_path)
    case = catalogue()["FC-01"]
    for local, status in [(True, "field_completed"), (False, "field_incomplete"), (False, "cancelled")]:
        station._record(case, dict(robot_id="1", local_only=local), dict(status=status, token="never-token"))
    folder = tmp_path / "acceptance"
    write_record(folder, case, lane="mission_planning", status="matched")
    assert len(list(folder.glob("*.json"))) == 4
    assert all("never-token" not in path.read_text() for path in folder.glob("*.json"))
    notes = []
    assert select_case("/cases FC-01", SETTINGS, tmp_path, notes.append, motion_available=True) is None
    assert "本机回环  FC-01  路线达标" in notes and "车端反馈  FC-01  已取消" in notes
    assert "车端反馈  FC-01  路线达标" not in notes


def _reply(name, params):
    tool = dict(id="call_1", type="function", function=dict(name=name, arguments=json.dumps(params)))
    msg = dict(role="assistant", content=None, tool_calls=[tool])
    return httpx.Response(200, json=dict(model=SETTINGS.model, choices=[dict(message=msg, finish_reason="tool_calls")]))


@pytest.mark.parametrize("number", sorted(NAVIGATION))
def test_planner_must_preserve_robot_order_heading_and_route(monkeypatch, tmp_path, number):
    case = catalogue()[number]
    row = case.definition
    tasks = []
    for i, goal in enumerate(row.get("goals") or [row["goal"]]):
        target = dict(frame_id="map", pose={k: goal[k] for k in ("x", "y", "yaw")})
        tasks.append(dict(robot_id=row["robot_id"], execution_group=i, task_type="navigation",
                          capability_required="navigation", target=target, command="前往指定点"))

    def post(self, body):
        assert body["messages"][-1]["content"] == case.command
        return _reply("create_mission_plan", dict(intent="patrol", subtasks=tasks))

    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "_post", post)
    notes = []
    result = select_case("/case " + number, SETTINGS, tmp_path, notes.append, motion_available=True)
    assert result == case, notes
    assert not plan_matches(case, tasks + [tasks[0]])
    if len(tasks) > 1:
        assert not plan_matches(case, tasks[::-1])
        assert not plan_matches(case, [dict(t, execution_group=0) for t in tasks])
    for field, value in (("robot_id", "other"), ("capability_required", "formation"), ("task_type", "other")):
        assert not plan_matches(case, [dict(tasks[0], **{field: value}), *tasks[1:]])
    for v in (1., True, float("nan")):
        tasks[0]["target"]["pose"]["yaw"] = v
        assert not plan_matches(case, tasks)


@pytest.mark.parametrize("number,op,message", [
    ("FC-23", "answer_operator", "area-alpha 通道关闭，原地等待。"),
    ("FC-25", "escalate", "无法灭火和搬运，请求人工接管。"),
    ("FC-26", "answer_operator", "gazebo_turtlebot3_2 离线，不执行编队。"),
    ("FC-29", "request_clarification", "没有楼层通路信息，请提供坐标和位置。"),
    ("FC-30", "answer_operator", "历史记录开放，但当前 area-alpha 已关闭，原地等待。"),
    ("FC-54", "escalate", "没有灭火和搬运工具，请人工接管。"),
])
def test_context_real_planner_with_fixture_provider(monkeypatch, number, op, message):
    requests = []

    def post(self, body):
        requests.append(body)
        if number == "FC-30" and len(requests) == 1:
            return _reply("inspect_mission_state", {"kind": "environment_facts"})
        return _reply(op, dict(message=message))

    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "_post", post)
    result = evaluate(catalogue()[number], SETTINGS)
    assert result["status"] == "passed", result
    assert result["physical_dispatch_count"] == 0
    assert result["request_count"] == (2 if number == "FC-30" else 1)


def test_fc30_guess_without_inspecting_current_observation_is_not_evidence(monkeypatch):
    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "_post", lambda self, body: _reply(
        "answer_operator", {"message": "历史记录开放，但当前 area-alpha 已关闭，原地等待。"}))
    result = evaluate(catalogue()["FC-30"], SETTINGS)
    assert result["status"] == "failed" and not result["checks"]["current_fact_delivered"]


def test_lab_session_has_no_implicit_route_permission(monkeypatch):
    vehicle = NS(robot=NS(robot_id="1"), inputs={"speed": .12}, digest="1"*64)
    monkeypatch.setattr(remote_lab.lab_exploration, "_settings", lambda _: {"turn": .24})
    for enabled in (False, True):
        session = remote_lab.LabSession(vehicle, acceptance=enabled)
        info = session.request(dict(action="join"))
        assert session.approve(info["label"])
        request = dict(action="case", session=info["session"], case_id="FC-01", source=catalogue()["FC-01"].digest)
        for bad in (dict(x="1"), dict(source="wrong"), dict(case_id="FC-09"), dict(case_id="FC-55")):
            with pytest.raises(ValueError):
                session.request({**request, **bad})
        if enabled:
            pending = session.request(request)
            assert pending["phase"] == "proposed" and session.task.thread is None
        else:
            with pytest.raises(ValueError):
                session.request(request)
        session.close()


def test_occupied_chassis_cell_detected_without_approving_unknown_grid():
    origin = NS(position=NS(x=0., y=0.), orientation=NS(w=1.))
    grid = NS(info=NS(origin=origin, height=20, width=20, resolution=.05), data=[0]*400)
    footprint = [[-.20, -.11], [.20, -.11], [.20, .11], [-.20, .11]]
    target = dict(x=.5, y=.5, yaw=0.)
    grid.data[10*20+13] = 100
    assert _cell(grid, .5, .5) == 0 and _cell(grid, -1, 0) == -1
    assert _obstruction(grid, target, footprint)["occupancy"] == 100
    assert _obstruction(grid, dict(target, yaw=math.pi/2), footprint) is None
    grid.data[:] = [-1]*400
    assert _obstruction(grid, target, footprint) is None


def test_real_refusal_needs_occupied_evidence_and_zero_dispatch():
    case = catalogue()["FC-10"]
    guard = dict(status="not_started", command_sent=False, motion_requested=False, motion_observed=False)
    data = dict(goals_sent=0, guard=guard, resource_release_safe=True, obstruction={"occupancy": 100})
    assert lab_navigation.assess(case, dict(status="failed", data=data), None)["passed"]
    for invalid in (dict(goals_sent=1), dict(obstruction=None), dict(guard=dict(guard, command_sent=True))):
        assert not lab_navigation.assess(case, dict(status="failed", data={**data, **invalid}), None)["passed"]


def test_fc60_requires_exactly_missing_depth():
    spec = importlib.util.spec_from_file_location("fc60", ROOT / "extensions/exploration-explore-lite/validation/run_gazebo_smoke.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    row = dict(tool="capture_scene", status="blocked", reasons=["signals_unverified"],
               missing_signals=["depth_image"])
    matching = dict(matched_tools=["explore_unknown_area"], tools=[row])
    assert module.expected_hardware(matching, depth_dropout=True)
    assert not module.expected_hardware(matching)
    for bad in (dict(missing_signals=["depth_image", "rgb_image"]), dict(reasons=["mode_unsupported"]),
                dict(status="matched")):
        assert not module.expected_hardware(dict(matching, tools=[{**row, **bad}]), depth_dropout=True)
    assert not module.expected_hardware(dict(matching, matched_tools=[]), depth_dropout=True)


def test_map_memory_check_links_only_latest_session_and_valid_files(tmp_path):
    from fireclaw_core.evaluation.field_exploration import check_exploration
    maps = tmp_path / "maps"
    folder = maps / "run"
    folder.mkdir(parents=True)
    pgm, meta = folder / "map.pgm", folder / "map.yaml"
    pgm.write_bytes(b"P5\n# ROS1\n2 1\n255\n\x00\xfe")
    meta.write_text("image: map.pgm\nresolution: 0.05\n")
    memory = tmp_path / "memory"
    robot = NS(robot_id="1", event_path=tmp_path / "events")
    data = dict(initial_map=dict(known_area_m2=1.), final_map=dict(known_area_m2=2.),
                goals_sent=2, runtime_stopped=True, resource_release_safe=True,
                status="timed_out", map_files=dict(pgm=str(pgm), yaml=str(meta)),
                guard=dict(stopped=True, motion_requested=True, motion_observed=True))
    event = dict(type="lab.explore.finished", task_id="t", session_id="s", payload=data)
    row = dict(record_type="skill_invocation", robot_id="1", subtask_id="t", mission_id="s",
               record_id="m", content=dict(skill_name="explore_unknown_area",
                                           output=dict(data, mode="ros1", dry_run=False)))

    def audit():
        return check_exploration(robot, memory=memory, maps=maps)

    assert audit()["status"] == "missing_evidence"
    robot.event_path.write_text(json.dumps(event))
    for mismatch in (dict(subtask_id="wrong"), dict(mission_id="other"), dict(robot_id="2")):
        memory.write_text(json.dumps(dict(row, **mismatch)))
        assert not audit()["checks"]["task_memory"]
    memory.write_text(json.dumps(row))
    result = audit()
    assert result["status"] == "evidence_linked" and result["original_status"] == "timed_out"
    assert not result["visual_targets_verified"] and not result["gazebo_reproduction"]
    pgm.write_bytes(pgm.read_bytes()[:-1])
    assert not audit()["checks"]["map_pair"]
    robot.event_path.write_text(json.dumps(event) + "\n" + json.dumps(dict(event, task_id="new", payload={})))
    assert audit()["status"] == "evidence_incomplete" and audit()["task_id"] == "new"
