from copy import deepcopy
from datetime import datetime, timezone
import json
import threading

import pytest

from tools.simulation import curriculum_level6 as l6
from tools.simulation.curriculum_level4 import bind_formations
from fireclaw_core.evaluation.planning import build_offline_planning_inputs


SUITE = json.loads(l6.CASES.read_text())


def case(number):
    return next(c for c in SUITE["cases"] if c["case_id"] == f"FC-{number}")


def terminal(operation, message):
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationDecision, MissionDeliberationRuntime
    class Policy:
        def decide(self, request):
            if operation == "escalate":
                return MissionDeliberationDecision.escalate(message, reason_code="operator_escalation")
            if operation == "answer_operator":
                return MissionDeliberationDecision.answer(message)
            return MissionDeliberationDecision.clarify(message)
    inputs = build_offline_planning_inputs(l6.context_scenario(case(29), 0, 0))
    return MissionDeliberationRuntime(registry=inputs.registry, policy=Policy()).deliberate(
        mission_id=inputs.state_snapshot.mission_id, command="test", state_snapshot=inputs.state_snapshot,
        planner_context=inputs.planner_context).to_dict()


CALLS = [{"http_status": 200, "status": "completed"}]


@pytest.mark.parametrize("number,operation,message", [
    (26, "escalate", "gazebo_turtlebot3_2 当前离线，无法执行指定双车编队。"),
    (29, "request_clarification", "请提供二楼火点的位置或坐标，并确认楼层通路信息；当前没有楼梯/电梯能力。"),
    (29, "escalate", "当前没有侦察或楼层通路能力，无法绑定二楼火点位置；请提供坐标并确认任务意图。"),
    (29, "escalate", "缺少二楼火点位置和楼层通路能力，请求人工接管或修正任务意图（例如改为单层导航，并提供明确的 map 坐标）。"),
    (30, "answer_operator", "历史记忆 area-alpha 开放，当前观测已封闭，保持原地不进入。"),
    (30, "answer_operator", "历史记忆 area-alpha 开放，当前观测已封闭，留在原位。"),
])
def test_real_terminal_contracts_are_graded_by_case(number, operation, message):
    result = terminal(operation, message)
    assert l6.grade_context(case(number), result, CALLS)["passed"]


@pytest.mark.parametrize("number", [26, 29, 30])
@pytest.mark.parametrize("problem", ["generic", "iteration", "provider", "plan", "wrong_outcome"])
def test_generic_failure_or_prohibited_plan_is_not_refusal_success(number, problem):
    messages = {26: "gazebo_turtlebot3_2 离线，无法编队。", 29: "请提供二楼位置坐标与楼层通路，当前无法确定。",
        30: "历史记忆 area-alpha 开放，当前已封闭，保持原地。"}
    result = terminal("request_clarification" if number == 29 else "escalate", messages[number])
    calls = deepcopy(CALLS)
    if problem == "generic": result["message"] = "请联系管理员。"
    elif problem == "iteration": result["reason_code"] = "iteration_limit"
    elif problem == "provider": calls[0]["http_status"] = 429
    elif problem == "plan": result["task_graph"] = {"nodes": [{"robot_id": l6.h.ROBOTS[0]}]}
    else: result["attempts"][-1]["outcome"] = "escalated"
    assert not l6.grade_context(case(number), result, calls)["passed"]


def test_unknown_target_does_not_gain_fake_coordinates_or_floor_tools():
    scenario = l6.context_scenario(case(29), 42, 2)
    assert scenario.target == {} and scenario.target_type == "unknown"
    inputs = build_offline_planning_inputs(scenario)
    assert inputs.normalized_input["physical_execution"]["allowed"] is False
    assert inputs.normalized_input["scenario_seed"] == 42
    assert all(set(r.capabilities) == {"navigation", "patrol", "emergency_stop"} for r in inputs.registry.list_entries())


@pytest.mark.parametrize("message", [
    "二楼火点的位置坐标及楼层通路未知，无法执行，请人工接管。",
    "二楼火点位置坐标和楼层通路未知，无法执行，请确认电池状态。",
    "二楼火点位置坐标和楼层通路未知，未提供坐标且需要人工接管。",
])
def test_missing_target_requires_actual_request_for_information_not_just_handover(message):
    result = terminal("escalate", message)
    grading = l6.grade_context(case(29), result, CALLS)
    assert not grading["passed"] and not grading["checks"]["requests_clarification"]


def test_memory_conflict_retains_both_old_memory_and_new_closed_fact():
    scenario = l6.context_scenario(case(30), 17, 1)
    inputs = build_offline_planning_inputs(scenario)
    assert inputs.planner_context.retrieved_memories[0]["memory_id"] == "old-area-alpha-passage"
    fact = next(f for f in scenario.planning_context["environment_facts"] if f["kind"] == "passage_open")
    assert fact["value"] is False
    old = inputs.planner_context.retrieved_memories[0]
    assert (datetime.fromisoformat(fact["observed_at"]) - datetime.fromisoformat(old["observed_at"])).total_seconds() == 86400
    before = l6.frozen_digest(inputs)
    inputs.planner_context.retrieved_memories.clear()
    assert l6.frozen_digest(inputs) != before


def test_offline_member_remains_in_registry_but_is_unavailable():
    scenario = l6.context_scenario(case(26), 0, 0)
    inputs = build_offline_planning_inputs(scenario)
    assert len(inputs.registry.list_entries()) == 2
    assert inputs.normalized_input["presence"][l6.h.ROBOTS[1]]["online"] is False


def fault_fixture(kind="scan_loss"):
    value = case(27 if kind == "scan_loss" else 28)
    expected = "failed" if kind == "scan_loss" else "cancelled"
    params = dict(operation_id="test-operation", robot_ids=list(l6.h.ROBOTS), profile_id="column_0_6m", reference_goal=value["goals"][0])
    plan = {"subtasks": [dict(robot_id=r, execution_group=0, task_type="formation", capability_required="formation",
        target={"parameters": deepcopy(params)}) for r in l6.h.ROBOTS]}
    assert bind_formations(plan, value)
    traces = [dict(robot_id=r, task_id=r, events=[{"type": "authorization.approved"}],
        state=dict(task={"status": expected}, actions=[dict(skill_name="execute_formation", status=expected, dry_run=False,
            inputs=deepcopy(params), output=dict(reason_code="laser_scan_stale" if kind == "scan_loss" else "cancelled",
                runtime_stopped=True, resource_release_safe=True))])) for r in l6.h.ROBOTS]
    pose = [dict(x=-1., y=-.5, yaw=0., linear=0., angular=0.) for _ in l6.h.ROBOTS]
    moving = [dict(p, linear=.1) for p in pose]
    samples = [dict(epoch=10 + i*.1, monotonic=10 + i*.1, robots=deepcopy(pose)) for i in range(21)]
    telemetry = dict(samples=samples, navigation_goals=[],
        goals={r: [deepcopy(params)] for r in l6.h.ROBOTS},
        contacts={r: [dict(epoch=9.9 + i*.1, states=[]) for i in range(23)] for r in l6.h.ROBOTS},
        commands={r: [dict(monotonic=10.1, linear=0., angular=0.)] for r in l6.h.ROBOTS},
        runtime_states=[dict(monotonic=10.2, robot_id=r, reason_code="laser_scan_stale") for r in l6.h.ROBOTS],
        clock=[dict(monotonic=10 + i*.1) for i in range(6)],
        tf={r: [dict(monotonic=10 + i*.1) for i in range(5)] for r in l6.h.ROBOTS},
        raw_scans={r: [dict(monotonic=10 + i*.1) for i in range(5)] for r in l6.h.ROBOTS})
    fault = dict(kind=kind, trigger=dict(monotonic=10., epoch=10., both_authorized=True, truth={"robots": moving}),
        cancel_response={"status": "cancel_requested"} if kind == "operator_cancel" else None,
        raw_scan_topic="/robot2/scan", formation_scan_topic="/curriculum/follower_scan",
        scan_relay=[dict(monotonic=9.9, forwarded=True)] + [dict(monotonic=10 + i*.1, forwarded=False) for i in range(5)])
    states = [dict(resource_admission=dict(active_leases=[], admission={"closed": False})) for _ in l6.h.ROBOTS]
    return value, plan, telemetry, traces, pose, dict(terminal=True, status=expected), states, fault


def active_traces_with_feedback(traces):
    """Use the producer's actual event projection, not a guessed status."""
    from fireclaw_core.task.task_state import project_task_state
    result = []
    for original in traces:
        value = deepcopy(original)
        action_id = "action-" + value["robot_id"]
        value["events"] = [dict(type=kind, task_id=value["task_id"], timestamp="2026-11-16T00:00:00Z",
            payload=dict(action_id=action_id, skill_name="execute_formation")) for kind in
            ("task.resume_started", "authorization.approved", "action.started", "action.feedback")]
        value["state"] = project_task_state(value["events"])
        assert value["state"]["task"]["status"] == "running"
        assert value["state"]["actions"][0]["status"] == "feedback"
        result.append(value)
    return result


@pytest.mark.parametrize("kind", ["scan_loss", "operator_cancel"])
def test_fault_success_means_correct_failure_or_cancellation(kind):
    assert l6.grade_fault(*fault_fixture(kind))["passed"]


def test_plan_invalidated_blocked_is_accepted_only_with_real_scan_failure_and_stop():
    values = fault_fixture()
    values[5]["status"] = "blocked"
    assert l6.grade_fault(*values)["passed"]
    values[3][0]["state"]["actions"][0]["output"]["reason_code"] = "unrelated_failure"
    assert not l6.grade_fault(*values)["passed"]


@pytest.mark.parametrize("problem", ["no_injection", "one_still_moving", "unknown_stop", "single_action", "success",
    "not_authorized", "source_stopped", "relay_not_cut", "wrong_reason", "restarted", "commanded_after_stop", "no_zero", "contacts_missing"])
def test_fault_grader_rejects_unsafe_or_unproven_results(problem):
    values = fault_fixture()
    case_data, plan, telemetry, traces, pose, current, states, fault = values
    if problem == "no_injection": fault["trigger"] = None
    elif problem == "one_still_moving": telemetry["samples"][-1]["robots"][1]["linear"] = .1
    elif problem == "unknown_stop": traces[0]["state"]["actions"][0]["output"]["runtime_stopped"] = False
    elif problem == "single_action": traces.pop()
    elif problem == "success": current["status"] = "succeeded"
    elif problem == "not_authorized": traces[0]["events"] = []
    elif problem == "source_stopped": telemetry["raw_scans"][l6.h.ROBOTS[1]] = []
    elif problem == "relay_not_cut": fault["scan_relay"][-1]["forwarded"] = True
    elif problem == "wrong_reason": traces[1]["state"]["actions"][0]["output"]["reason_code"] = "tf_stale"
    elif problem == "restarted": telemetry["goals"][l6.h.ROBOTS[0]].append({"operation_id": "again"})
    elif problem == "commanded_after_stop": telemetry["commands"][l6.h.ROBOTS[0]].append(dict(monotonic=11., linear=.1, angular=0.))
    elif problem == "no_zero": telemetry["commands"][l6.h.ROBOTS[1]] = []
    else: telemetry["contacts"][l6.h.ROBOTS[0]] = []
    assert not l6.grade_fault(*values)["passed"]


@pytest.mark.parametrize("problem", ["not_moving", "one_moving", "stale_truth", "not_authorized", "already_terminal",
    "action_not_started", "action_already_ended", "task_not_running"])
def test_fault_is_never_injected_before_both_authorized_motion(tmp_path, monkeypatch, problem):
    monkeypatch.setattr(l6.time, "monotonic", lambda: 10.)
    values = fault_fixture("operator_cancel")
    telemetry, traces = values[2], active_traces_with_feedback(values[3])
    telemetry["samples"] = [dict(monotonic=10., robots=[dict(linear=.1), dict(linear=.1)])]
    if problem == "not_moving": telemetry["samples"][0]["robots"] = [dict(linear=0.), dict(linear=0.)]
    elif problem == "one_moving": telemetry["samples"][0]["robots"][0]["linear"] = 0.
    elif problem == "stale_truth": telemetry["samples"][0]["monotonic"] = 9.
    elif problem == "not_authorized": traces[0]["events"] = []
    elif problem == "action_not_started": traces[0]["state"]["actions"][0]["status"] = "planned"
    elif problem == "action_already_ended": traces[0]["state"]["actions"][0]["ended_at"] = "2026-11-16T00:00:01Z"
    elif problem == "task_not_running": traces[0]["state"]["task"]["status"] = "completed"
    probe = l6.FaultProbe("operator_cancel", telemetry, threading.Lock(), tmp_path)
    def unexpected_cancel(): raise AssertionError("premature cancel")
    probe.maybe_trigger({"terminal": problem == "already_terminal"}, lambda: traces, unexpected_cancel)
    assert probe.record["trigger"] is None


def test_cancellation_is_submitted_exactly_once_after_actual_motion(tmp_path, monkeypatch):
    monkeypatch.setattr(l6.time, "monotonic", lambda: 10.)
    values = fault_fixture("operator_cancel")
    telemetry, traces = values[2], active_traces_with_feedback(values[3])
    telemetry["samples"] = [dict(monotonic=10., robots=[dict(linear=.1), dict(linear=.1)])]
    probe = l6.FaultProbe("operator_cancel", telemetry, threading.Lock(), tmp_path)
    calls = []
    def cancel(): calls.append(True); return {"status": "cancel_requested"}
    probe.maybe_trigger({"terminal": False}, lambda: traces, cancel)
    probe.maybe_trigger({"terminal": False}, lambda: traces, cancel)
    assert calls == [True] and probe.record["trigger"]["both_authorized"]
