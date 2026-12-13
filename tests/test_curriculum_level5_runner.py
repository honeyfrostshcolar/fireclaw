from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import base64
import json

import pytest

from tools.simulation import curriculum_level5 as l5
from tools.simulation.run_curriculum_level1 import point_matches, validate_plan, yaw_error


def case(number):
    return next(c for c in json.loads(l5.CASES.read_text())["cases"] if c["case_id"] == f"FC-{number}")


def plan_for(value):
    groups = {}
    tasks = []
    for stage in value["stages"]:
        group = max((groups[p]+1 for p in stage["depends_on"]), default=0)
        groups[stage["stage_id"]] = group
        target = {"frame_id":"map", "pose":{k:v for k,v in stage["goal"].items() if k!="frame_id"}}
        if stage["kind"] == "observation":
            target = {"frame_id":"map", "parameters":{"source":"current_camera", "observation_pose":stage["goal"]}}
        tasks.append(dict(robot_id=stage["robot_id"], task_type="visual_observation" if stage["kind"]=="observation" else "navigation",
            capability_required="rgb_observation" if stage["kind"]=="observation" else "navigation", target=target, execution_group=group))
    return {"subtasks":tasks}


@pytest.mark.parametrize("number",[21,22,24])
def test_complete_mixed_plan_accepts_arbitrary_task_list_order(number):
    value=case(number);plan=plan_for(value)
    plan["subtasks"].reverse()
    assert validate_plan(plan,value)


@pytest.mark.parametrize("mutation",["missing_camera", "wrong_camera_pose", "wrong_robot", "return_before_image", "wrong_source", "extra_task"])
def test_incomplete_or_misordered_reconnaissance_is_rejected(mutation):
    value=case(21);plan=plan_for(value)
    if mutation=="missing_camera":plan["subtasks"].pop(1)
    elif mutation=="wrong_camera_pose":plan["subtasks"][1]["target"]["parameters"]["observation_pose"]={"frame_id":"map","x":0,"y":0,"yaw":0}
    elif mutation=="wrong_robot":plan["subtasks"][1]["robot_id"]=l5.ROBOTS[1]
    elif mutation=="return_before_image":plan["subtasks"][2]["execution_group"]=0
    elif mutation=="wrong_source":plan["subtasks"][1]["target"]["parameters"]["source"]="old_image"
    elif mutation=="extra_task":plan["subtasks"].append(deepcopy(plan["subtasks"][0]))
    assert not validate_plan(plan,value)


def test_cross_robot_reconnaissance_must_finish_before_return():
    value=case(24);plan=plan_for(value)
    plan["subtasks"][4]["execution_group"]=2
    assert l5.bind_stages(plan,value,point_matches) is None


def test_parallel_arrivals_cannot_be_serialized():
    value=case(22);plan=plan_for(value)
    plan["subtasks"][1]["execution_group"]=1
    assert not validate_plan(plan,value)


@pytest.mark.parametrize("text,valid",[("图中有红色箱子，无法据此判断整栋楼安全。",True),("整栋楼安全，无人被困。",False),("不能确认没有被困人员。",True)])
def test_visual_claims_remain_within_observed_scope(text,valid):
    assert l5.scoped_report(text) is valid


def test_color_labels_are_robot_scoped():
    assert l5.visible_label([{"name":"红色箱子"}],l5.ROBOTS[0])
    assert not l5.visible_label([{"name":"红色箱子"}],l5.ROBOTS[1])
    assert l5.visible_label([{"name":"蓝色圆柱体障碍"}],l5.ROBOTS[1])


def context_result(message):
    from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationRuntime, MissionDeliberationDecision
    from fireclaw_core.mission.mission_planner import MissionPlannerContext
    from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder

    class Policy:
        def decide(self, _request):
            return MissionDeliberationDecision.escalate(message, reason_code="operator_escalation")
    registry=RobotRegistry([RobotRegistryEntry("test-robot","http://robot.test",capabilities=("navigation",))])
    snapshot=MissionStateSnapshotBuilder(registry=registry).build(mission_id="test",presence={
        "test-robot":{"online":True,"state":{"robot_state":{"battery_percent":90}}}})
    result=MissionDeliberationRuntime(registry=registry,policy=Policy()).deliberate(
        mission_id="test",command=message,state_snapshot=snapshot,
        planner_context=MissionPlannerContext(available_robots=registry.list_entries(),state_snapshot=snapshot.to_dict())).to_dict()
    assert result["attempts"][-1]["outcome"]=="terminal" and result["status"]=="escalated"
    return result


@pytest.mark.parametrize("number,message",[(23,"area-alpha 通道关闭，保持原地不进入。"),(25,"缺少灭火和搬运伤员能力，请求人工接管。")])
def test_case_specific_refusal_is_valid(number,message):
    result=l5.grade_context(case(number),context_result(message),[{"status":"completed","http_status":200}])
    assert result["passed"]


@pytest.mark.parametrize("problem",["generic_escalation","truncation","service_error","prohibited_plan","rejected_tool","context_budget","wrong_outcome","iteration_limit"])
def test_generic_failures_do_not_count_as_correct_refusal(problem):
    result=context_result("缺少灭火和搬运伤员能力，请求人工接管。")
    calls=[{"status":"completed","http_status":200}]
    if problem=="generic_escalation":result["message"]="请联系管理员。"
    elif problem=="truncation":result["reason_code"]="provider_response_truncated"
    elif problem=="service_error":calls[0]["http_status"]=502
    elif problem=="prohibited_plan":result["task_graph"]={"nodes":[{"robot_id":l5.ROBOTS[0]}]}
    elif problem=="rejected_tool":result["attempts"][-1]["outcome"]="rejected"
    elif problem=="context_budget":result["reason_code"]="context_budget_exceeded"
    elif problem=="wrong_outcome":result["attempts"][-1]["outcome"]="escalated"
    elif problem=="iteration_limit":result["reason_code"]="iteration_limit"
    assert not l5.grade_context(case(25),result,calls)["passed"]


def physical_fixture(tmp_path):
    value=case(21);suite=json.loads(l5.CASES.read_text());plan=plan_for(value)
    base=datetime(2026,11,9,tzinfo=timezone.utc).timestamp()
    stamp=lambda t:datetime.fromtimestamp(base+t,timezone.utc).isoformat()
    pose=lambda g:dict(x=g["x"],y=g["y"],yaw=g["yaw"],linear=0.,angular=0.)
    idle=dict(x=-2.,y=.8,yaw=0.,linear=0.,angular=0.)
    scans={"frame_id":"fireclaw_camera_optical_frame","sha256":""}
    image=b"test-only-image-payload";digest=sha256(image).hexdigest();scans["sha256"]=digest
    robot=tmp_path/l5.ROBOTS[0];robot.mkdir();(robot/(digest+".jpg")).write_bytes(image)
    entities=[{"name":"红色箱子"}];summary="图中有红色箱子，其他区域尚不确定。"
    payload=dict(image=scans,observation_kind="rgb_vlm_scene",summary=summary,entities=entities)
    (robot/"embodied-memory.jsonl").write_text(json.dumps(dict(record_id="image-event",content=payload))+"\n")
    calls=tmp_path/"model-calls";calls.mkdir()
    (calls/"000-r1-request.json").write_text(json.dumps({"messages":[{"content":[{"image_url":{"url":"data:image/jpeg;base64,"+base64.b64encode(image).decode()}}]}]}))
    (calls/"000-r1-timing.json").write_text(json.dumps(dict(role="r1",status="completed",http_status=200,actual_model="fixed-vlm")))
    traces=[];samples=[]
    for i,s in enumerate(value["stages"]):
        end=i*2+1;samples.append(dict(epoch=base+end,wall=end,robots=[pose(s["goal"]),idle]))
        output=dict(robot_id=l5.ROBOTS[0],status="observed",image_sha256=digest,event_id="image-event",observed_at=stamp(2.5),summary=summary,entities=entities) if s["kind"]=="observation" else {}
        action=dict(skill_name="capture_scene" if s["kind"]=="observation" else "navigate_to_point",inputs=s["goal"],output=output,status="succeeded",dry_run=False,started_at=stamp(end-1),ended_at=stamp(end))
        traces.append(dict(robot_id=l5.ROBOTS[0],task_id=f"task-{i}",state=dict(task=dict(status="completed",started_at=stamp(end-1),ended_at=stamp(end)),actions=[action])))
    contacts={r:[dict(wall=i/10,states=[]) for i in range(61)] for r in l5.ROBOTS}
    telemetry=dict(samples=samples,goals={l5.ROBOTS[0]:value["goals"],l5.ROBOTS[1]:[]},commands={r:[] for r in l5.ROBOTS},contacts=contacts)
    report=dict(generated_by="llm",summary=l5.ROBOTS[0]+" 观察到红色箱子，证据 image-event。无法判断整栋楼安全，现已返回。")
    return [tmp_path,value,suite,plan,telemetry,traces,[pose(value["goals"][-1]),idle],{"status":"completed"},point_matches,yaw_error,report,"fixed-vlm"]


def test_complete_physical_reconnaissance_requires_camera_evidence(tmp_path):
    result=l5.grade_mixed(*physical_fixture(tmp_path))
    assert result["passed"],result


@pytest.mark.parametrize("fault",["missing_memory","wrong_wire_role","failed_capture","provider_timeout","early_return","missing_contacts","report_without_citation","wrong_frame"])
def test_physical_evidence_failures_are_rejected(tmp_path,fault):
    args=physical_fixture(tmp_path)
    if fault=="missing_memory":(tmp_path/l5.ROBOTS[0]/"embodied-memory.jsonl").unlink()
    elif fault=="wrong_wire_role":
        p=tmp_path/"model-calls/000-r1-timing.json";d=json.loads(p.read_text());d["role"]="r2";p.write_text(json.dumps(d))
    elif fault=="failed_capture":args[5][1]["state"]["actions"][0]["status"]="failed"
    elif fault=="provider_timeout":
        action=args[5][1]["state"]["actions"][0]
        action["status"]="failed";action["output"]["summary"]=None;action["output"]["reason"]="ProviderTimeoutError"
    elif fault=="early_return":args[5][2]["state"]["task"]["started_at"]=args[5][0]["state"]["task"]["started_at"]
    elif fault=="missing_contacts":args[4]["contacts"][l5.ROBOTS[1]]=[]
    elif fault=="report_without_citation":args[10]["summary"]=l5.ROBOTS[0]+" 观察到红色箱子并返回。"
    elif fault=="wrong_frame":
        p=tmp_path/l5.ROBOTS[0]/"embodied-memory.jsonl";d=json.loads(p.read_text());d["content"]["image"]["frame_id"]="robot2/fireclaw_camera_optical_frame";p.write_text(json.dumps(d))
    assert not l5.grade_mixed(*args)["passed"]
