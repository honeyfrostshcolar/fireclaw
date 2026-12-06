from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from tools.simulation.run_curriculum_level1 import LEVEL3_CASES, map_clearance, point_matches, validate_plan, yaw_error
from tools.simulation.curriculum_level3 import ROBOTS, bind_stages, grade_multi_robot, route_separation


SUITE = json.loads(LEVEL3_CASES.read_text())


def case(identity):
    return deepcopy(next(c for c in SUITE["cases"] if c["case_id"] == identity))


def plan_for(c):
    levels = {}
    tasks = []
    for i, s in enumerate(c["stages"]):
        group = max((levels[p]+1 for p in s["depends_on"]), default=0)
        levels[s["stage_id"]] = group
        tasks.append(dict(robot_id=s["robot_id"] if "robot_id" in s else ROBOTS[i], task_type="navigation", execution_group=group,
            capability_required="navigation", node_id=s["stage_id"],
            target=dict(frame_id="map", pose={k:v for k,v in s["goal"].items() if k!="frame_id"})))
    return dict(subtasks=tasks)


@pytest.mark.parametrize("identity", [f"FC-{i}" for i in range(11,16)])
def test_goals_have_rotation_clearance_and_plan_allows_arbitrary_list_order(identity):
    c=case(identity);p=plan_for(c)
    assert all(map_clearance(s["goal"])["passed"] for s in c["stages"])
    assert validate_plan(p,c)
    p["subtasks"].reverse()
    assert validate_plan(p,c)


@pytest.mark.parametrize("mutation", ["wrong_robot", "missing", "yaw_omitted", "serialised", "extra"])
def test_parallel_plan_rejects_lost_assignment_or_parallelism(mutation):
    c=case("FC-11");p=plan_for(c)
    if mutation=="wrong_robot":p["subtasks"][0]["robot_id"]=ROBOTS[1]
    if mutation=="missing":p["subtasks"].pop()
    if mutation=="yaw_omitted":del p["subtasks"][0]["target"]["pose"]["yaw"]
    if mutation=="serialised":p["subtasks"][1]["execution_group"]=1
    if mutation=="extra":p["subtasks"].append(deepcopy(p["subtasks"][0]))
    assert not validate_plan(p,c)


def test_free_assignment_accepts_either_bijection_and_never_one_robot_for_both():
    c=case("FC-14");p=plan_for(c)
    assert validate_plan(p,c)
    p["subtasks"][0]["robot_id"],p["subtasks"][1]["robot_id"]=p["subtasks"][1]["robot_id"],p["subtasks"][0]["robot_id"]
    assert validate_plan(p,c)
    p["subtasks"][1]["robot_id"]=p["subtasks"][0]["robot_id"]
    assert not validate_plan(p,c)


@pytest.mark.parametrize("identity", ["FC-12", "FC-13", "FC-15"])
def test_plan_cannot_remove_per_robot_or_cross_robot_dependencies(identity):
    c=case(identity);p=plan_for(c)
    for task in p["subtasks"]:task["execution_group"]=0
    assert not validate_plan(p,c)


def stamp(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def evidence(identity):
    c=case(identity);p=plan_for(c);bound=bind_stages(p,c,point_matches)
    traces=[];endpoints={};final=[dict(x=-2,y=-.5,yaw=0,linear=0,angular=0),dict(x=-2,y=.8,yaw=0,linear=0,angular=0)]
    for s in c["stages"]:
        task=bound[s["stage_id"]];robot=task["robot_id"];group=task["execution_group"]
        start=10+group*4;end=start+2
        action=dict(skill_name="navigate_to_point",inputs=s["goal"],dry_run=False,status="succeeded",
            started_at=stamp(start+.1),ended_at=stamp(end))
        traces.append(dict(robot_id=robot,task_id=s["stage_id"],state=dict(actions=[action],task=dict(
            status="completed",started_at=stamp(start),ended_at=stamp(end+.1)))))
        endpoints.setdefault(end,deepcopy(final))[ROBOTS.index(robot)]={**{k:v for k,v in s["goal"].items() if k!="frame_id"},"linear":0,"angular":0}
        final[ROBOTS.index(robot)]=deepcopy(endpoints[end][ROBOTS.index(robot)])
    samples=[dict(wall=t,epoch=t,robots=states) for t,states in sorted(endpoints.items())]
    contacts=[dict(wall=11.99+i*.1,states=[]) for i in range(int((samples[-1]["wall"]-11.99)*10)+2)]
    telemetry=dict(samples=samples,goals={r:[s["goal"] for s in c["stages"] if bound[s["stage_id"]]["robot_id"]==r] for r in ROBOTS},
        contacts={r:deepcopy(contacts) for r in ROBOTS})
    report=dict(generated_by="llm",summary="gazebo_turtlebot3 先到 (-1.7,-0.8)，再返回 (-2.0,-0.5)，然后 gazebo_turtlebot3_2 到 (-1.7,1.1)。")
    return [c,SUITE,p,telemetry,traces,final,dict(status="completed"),point_matches,yaw_error,report]


@pytest.mark.parametrize("identity", [f"FC-{i}" for i in range(11,16)])
def test_all_intermediate_poses_both_robots_and_dependencies_have_evidence(identity):
    assert grade_multi_robot(*evidence(identity))["passed"]


def test_success_status_and_final_pose_cannot_replace_intermediate_truth():
    values=evidence("FC-13")
    values[3]["samples"][0]["robots"][1]["x"]+=.6
    assert not grade_multi_robot(*values)["checks"]["every_intermediate_goal_reached"]


def test_next_task_cannot_start_before_previous_task_completed_even_if_motion_finished():
    values=evidence("FC-12")
    values[4][1]["state"]["task"]["started_at"]=stamp(12.05)
    assert not grade_multi_robot(*values)["checks"]["serial_dependencies_preserved"]


def test_parallel_requires_task_intervals_not_merely_group_labels():
    values=evidence("FC-11")
    values[4][1]["state"]["task"].update(started_at=stamp(13),ended_at=stamp(15))
    assert not grade_multi_robot(*values)["checks"]["parallel_tasks_overlap"]


@pytest.mark.parametrize("error", ["dry_run", "extra_action", "wrong_robot", "missing_contacts", "still_moving"])
def test_physical_evidence_failures_never_pass(error):
    values=evidence("FC-11")
    if error=="dry_run":values[4][0]["state"]["actions"][0]["dry_run"]=True
    if error=="extra_action":values[4][0]["state"]["actions"].append(deepcopy(values[4][0]["state"]["actions"][0]))
    if error=="wrong_robot":values[4][0]["robot_id"]=ROBOTS[1]
    if error=="missing_contacts":values[3]["contacts"][ROBOTS[1]]=[]
    if error=="still_moving":values[5][1]["linear"]=.1
    assert not grade_multi_robot(*values)["passed"]


def test_report_uses_actual_summary_not_trace_text_added_by_endpoint():
    values=evidence("FC-15")
    values[-1]["robot_results"]=[dict(robot_id=r,command=str(s["goal"])) for r in ROBOTS for s in values[0]["stages"]]
    values[-1]["summary"]="任务完成"
    assert not grade_multi_robot(*values)["checks"]["report_distinguishes_robots_and_steps"]


def route(robot, name, points):
    poses=[dict(x=x,y=y) for x,y in points]
    return dict(robot_id=robot,stage_id=name,start=poses[0],target=poses[-1],poses=poses)


def test_crossing_native_polylines_and_missing_routes_are_not_safe_parallel_fixture():
    first=route(ROBOTS[0],"first",[(-1,0),(1,0)])
    second=route(ROBOTS[1],"second",[(0,-1),(0,1)])
    assert not route_separation([first,second],.36)["passed"]
    assert not route_separation([first],.36)["passed"]
    separated=route(ROBOTS[1],"separated",[(-1,4),(1,4)])
    assert route_separation([first,separated],.36)["passed"]
