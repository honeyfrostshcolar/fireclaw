"""Reject invalid formation plans and ungrounded success receipts."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from tools.simulation.curriculum_level4 import CASES, ROBOTS, bind_formations, column, grade_formation, prepare_arena, finite_reading, cleanup_trial


SUITE = json.loads(CASES.read_text())


def stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def fixture(case):
    plan, traces = {"subtasks": []}, []
    telemetry = dict(samples=[], feedback=[], goals={r: [] for r in ROBOTS}, contacts={r: [] for r in ROBOTS}, navigation_goals=[])
    for stage, goal in enumerate(case["goals"]):
        op = f"operation-{stage}"
        params = dict(operation_id=op, robot_ids=list(ROBOTS), profile_id="column_0_6m", reference_goal=goal)
        start, end = 100 + stage * 10, 105 + stage * 10
        for i, robot in enumerate(ROBOTS):
            plan["subtasks"].append(dict(robot_id=robot, task_type="formation", capability_required="formation",
                target=dict(parameters=deepcopy(params)), execution_group=stage))
            traces.append(dict(robot_id=robot, task_id=f"task-{stage}-{i}", events=[{"type": "authorization.approved"}],
                state=dict(task=dict(status="completed", started_at=stamp(start), ended_at=stamp(end+.1)),
                    actions=[dict(action_id=f"action-{stage}-{i}", skill_name="execute_formation", inputs=deepcopy(params),
                        status="succeeded", dry_run=False, started_at=stamp(start), ended_at=stamp(end),
                        output={k: True for k in ("formation_achieved", "navigation_goal_reached", "formation_process_passed",
                            "formation_geometry_ok", "runtime_stopped", "resource_release_safe")})])))
            telemetry["goals"][robot].append(dict(operation_id=op, robot_ids=list(ROBOTS), profile_id="column_0_6m", reference_goal=goal))
        for tick in range(51):
            epoch = start + tick*.1
            # A straight translation with the exact current-yaw column.
            x = goal["x"]-.5*(1-tick/50)
            leader = dict(x=x, y=goal["y"], yaw=goal["yaw"], linear=0., angular=0.)
            follower = dict(leader, x=x-.6*math.cos(goal["yaw"]), y=goal["y"]-.6*math.sin(goal["yaw"]), yaw=-.7)
            telemetry["samples"].append(dict(epoch=epoch, robots=[leader, follower]))
            for robot in ROBOTS:
                telemetry["feedback"].append(dict(epoch=epoch, robot_id=robot, operation_id=op, phase="moving", avoidance=False))
    first, last = telemetry["samples"][0]["epoch"], telemetry["samples"][-1]["epoch"]
    for robot in ROBOTS:
        telemetry["contacts"][robot] = [dict(epoch=first+i*.1, states=[]) for i in range(round((last-first)*10)+1)]
    return plan, telemetry, traces, deepcopy(telemetry["samples"][-1]["robots"]), {"status": "succeeded"}


@pytest.mark.parametrize("case", [c for c in SUITE["cases"] if not c.get("obstacles")], ids=lambda c:c["case_id"])
def test_complete_physical_evidence_passes_without_follower_yaw_equality(case):
    assert grade_formation(case, SUITE, *fixture(case))["passed"]


@pytest.mark.parametrize("mutation", ["unpaired", "roles", "shared", "sequential_pair", "same_operation", "missing_order", "navigation_substitute"])
def test_shared_operation_contract_rejects_bad_plans(mutation):
    case = SUITE["cases"][-1]
    plan = fixture(case)[0]
    if mutation == "unpaired":
        plan["subtasks"].pop()
    elif mutation == "roles":
        for t in plan["subtasks"]:
            t["target"]["parameters"]["robot_ids"].reverse()
    elif mutation == "shared":
        plan["subtasks"][1]["target"]["parameters"]["operation_id"] = "different"
    elif mutation == "sequential_pair":
        plan["subtasks"][1]["execution_group"] = 1
    elif mutation == "same_operation":
        for t in plan["subtasks"][2:]:
            t["target"]["parameters"]["operation_id"] = "operation-0"
    elif mutation == "missing_order":
        for t in plan["subtasks"]:
            t["execution_group"] = 0
    else:
        plan["subtasks"][0]["task_type"] = "navigation"
    assert bind_formations(plan, case) is None


@pytest.mark.parametrize("mutation", ["forged_runtime_success", "bad_process", "bad_endpoint", "missing_contacts", "contact_gap", "collision", "no_authorization", "dry_run", "cached_second_stage", "dependency_violation", "move_base"])
def test_success_claim_requires_independent_physical_and_action_evidence(mutation):
    case = SUITE["cases"][-1]
    plan, telemetry, traces, final, current = fixture(case)
    if mutation == "forged_runtime_success":
        traces[0]["state"]["actions"][0]["output"]["runtime_stopped"] = False
    elif mutation == "bad_process":
        for s in telemetry["samples"][:30]:
            s["robots"][1]["y"] += 1
    elif mutation == "bad_endpoint":
        for s in telemetry["samples"][-4:]:
            s["robots"][1]["x"] += 1
    elif mutation == "missing_contacts":
        telemetry["contacts"][ROBOTS[1]] = []
    elif mutation == "contact_gap":
        telemetry["contacts"][ROBOTS[0]] = telemetry["contacts"][ROBOTS[0]][::35]
    elif mutation == "collision":
        telemetry["contacts"][ROBOTS[0]][3]["states"] = [{"classification": "prohibited_contact"}]
    elif mutation == "no_authorization":
        traces[0]["events"] = []
    elif mutation == "dry_run":
        traces[0]["state"]["actions"][0]["dry_run"] = True
    elif mutation == "cached_second_stage":
        telemetry["goals"][ROBOTS[0]].pop()
    elif mutation == "dependency_violation":
        traces[2]["state"]["task"]["started_at"] = stamp(101)
    else:
        telemetry["navigation_goals"].append({"goal_id": "unexpected"})
    assert not grade_formation(case, SUITE, plan, telemetry, traces, final, current)["passed"]


def test_obstacle_success_requires_actual_avoidance_and_bypass():
    case = SUITE["cases"][3]
    grading = grade_formation(case, SUITE, *fixture(case))
    assert not grading["passed"]
    assert not grading["stages"][0]["checks"]["both_avoidance_active"]
    assert not grading["stages"][0]["checks"]["both_bypass_obstacle"]


def test_final_geometry_is_in_current_leader_coordinates():
    assert column([dict(x=0., y=0., yaw=math.pi/2), dict(x=0., y=-.6, yaw=-1.)])["behind"]
    assert not column([dict(x=0., y=0., yaw=math.pi/2), dict(x=-.6, y=0., yaw=0.)])["lateral"] < .15


def test_arena_adds_monitors_and_preserves_existing_obstacle(tmp_path):
    path = prepare_arena(tmp_path, SUITE["cases"][3])
    launch = ET.parse(path)
    assert len(list(launch.iter("node"))) == 6  # two spawns, two TF, two state publishers
    world = ET.parse(tmp_path / "arena.world")
    model = world.find("world/model[@name='apf_obstacle']")
    assert model.findtext("pose") == "-1.2 -0.5 0.3 0 0 0"
    assert model.findtext("link/collision/geometry/cylinder/radius") == "0.15"
    assert len(world.findall("world/plugin")) == 2


def test_displaced_start_is_applied_before_world_start(tmp_path):
    launch = ET.parse(prepare_arena(tmp_path, SUITE["cases"][2]))
    assert "-x -2.8 -y -0.15 -Y 0.4" in launch.find("group/node[@name='spawn_robot']").get("args")


def test_unknown_feedback_is_json_null():
    assert finite_reading(.12) == .12
    assert all(finite_reading(v) is None for v in (math.nan, math.inf, -math.inf))
    assert json.dumps({"distance_error": finite_reading(math.nan)}, allow_nan=False) == '{"distance_error": null}'


def test_archive_error_cannot_skip_owned_process_shutdown(tmp_path, monkeypatch):
    import tools.simulation.curriculum_level4 as module
    stopped = []
    original = module.save
    def fail_archive(path, value):
        if path.name == "telemetry.json":
            raise ValueError("archive failure fixture")
        original(path, value)
    monkeypatch.setattr(module, "save", fail_archive)
    monkeypatch.setattr(module, "stop_owned", lambda p: stopped.append(p) or {"stopped": True})
    summary = dict(status="passed", cleanup=[])
    cleanup_trial(tmp_path, {}, summary, None, [], False, [("r1", 1), ("r2", 2)], [], None)
    assert stopped == [2, 1]
    result = json.loads((tmp_path / "summary.json").read_text())
    assert result["status"] == "failed"
    assert result["cleanup_errors"][0]["stage"] == "telemetry_archive"
