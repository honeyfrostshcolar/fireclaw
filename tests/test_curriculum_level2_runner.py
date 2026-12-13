from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from tools.simulation.run_curriculum_level1 import LEVEL2_CASES, point_matches, validate_plan, yaw_error
from tools.simulation.curriculum_level2 import grade_stages
from tools.simulation.curriculum_level2 import grade_visual


def case(identity="FC-06"):
    return next(c for c in json.loads(LEVEL2_CASES.read_text())["cases"] if c["case_id"] == identity)


def plan_for(c):
    return {"subtasks": [dict(robot_id=c["robot_id"], task_type="navigation", execution_group=i,
        capability_required="navigation",
        target=dict(frame_id=g["frame_id"], pose={k:v for k,v in g.items() if k!="frame_id"})) for i,g in enumerate(c["goals"])]}


@pytest.mark.parametrize("error", ["parallel", "reverse", "other_robot", "missing_yaw", "extra"])
def test_multistage_approval_rejects_lost_order_or_targets(error):
    c=case();p=plan_for(c)
    assert validate_plan(p,c)
    if error=="parallel":p["subtasks"][1]["execution_group"]=0
    elif error=="reverse":p["subtasks"][0]["target"],p["subtasks"][1]["target"]=p["subtasks"][1]["target"],p["subtasks"][0]["target"]
    elif error=="other_robot":p["subtasks"][1]["robot_id"]="gazebo_turtlebot3_2"
    elif error=="missing_yaw":del p["subtasks"][1]["target"]["pose"]["yaw"]
    else:p["subtasks"].append(deepcopy(p["subtasks"][-1]))
    assert not validate_plan(p,c)


def evidence(identity="FC-06"):
    c=case(identity)
    suite=json.loads(LEVEL2_CASES.read_text())
    targets=c["goals"][:1] if c.get("expected_first_failure") else c["goals"]
    traces=[];samples=[]
    def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
    other=dict(x=-2,y=.8,yaw=0,linear=0,angular=0)
    for i,g in enumerate(targets):
        pose={**g,"linear":0,"angular":0};pose.pop("frame_id")
        samples.append(dict(wall=10+i,epoch=10+i,robots=[pose,other]))
        traces.append(dict(state=dict(actions=[dict(skill_name="navigate_to_point", status="failed" if c.get("expected_first_failure") else "succeeded",
            dry_run=False, started_at=stamp(9+i),ended_at=stamp(10+i))])))
    contacts=[dict(wall=9.99+i*.1,states=[]) for i in range(12)]
    tele=dict(samples=samples,goals={c["robot_id"]:deepcopy(targets),"gazebo_turtlebot3_2":[]},
        commands={c["robot_id"]:[{}],"gazebo_turtlebot3_2":[]},contacts={"gazebo_turtlebot3":contacts,"gazebo_turtlebot3_2":contacts})
    return c,suite,tele,traces,samples[-1]["robots"],dict(status="failed" if c.get("expected_first_failure") else "completed")


def grade(values):
    return grade_stages(*values,point_matches,yaw_error)


def test_final_pose_does_not_replace_intermediate_target_evidence():
    values=evidence()
    assert grade(values)["passed"]
    values[2]["samples"][0]["robots"][0]["x"]+=.4
    assert not grade(values)["checks"]["every_intermediate_goal_reached"]


def test_action_success_does_not_override_parallel_execution_or_contact_gaps():
    values=evidence();values[3][1]["state"]["actions"][0]["started_at"]=datetime.fromtimestamp(9,timezone.utc).isoformat()
    assert not grade(values)["checks"]["sequential_actions"]
    values=evidence();values[2]["contacts"]["gazebo_turtlebot3"]=[]
    assert not grade(values)["checks"]["contact_coverage"]


def test_failure_case_requires_failure_and_no_dependent_dispatch():
    values=evidence("FC-10")
    assert grade(values)["passed"]
    values[2]["goals"]["gazebo_turtlebot3"].append(values[0]["goals"][1])
    assert not grade(values)["checks"]["dependent_not_dispatched"]


def test_navigation_alone_never_passes_the_visual_case():
    values=evidence("FC-09")
    assert not grade(values)["passed"]
    assert grade(values)["checks"]["post_navigation_visual_evidence_verified"] is False
    assert validate_plan(plan_for(values[0]),values[0]) is False


def test_visual_plan_requires_explicit_scoped_observation_after_navigation():
    c=case("FC-09");p=plan_for(c)
    p["subtasks"].append(dict(robot_id=c["robot_id"],task_type="visual_observation",execution_group=1,
        capability_required="rgb_observation",target=dict(frame_id="map",parameters=dict(
            source="current_camera",observation_pose=c["goals"][-1]))))
    assert validate_plan(p,c)
    p["subtasks"][-1]["target"]["parameters"]["observation_pose"]={**c["goals"][-1],"x":0}
    assert not validate_plan(p,c)


@pytest.mark.parametrize("invalid", [None, "old_image", "wrong_source", "no_citation", "unmatched_pixels", "proposed_only", "wrong_capture_hash", "frame_before_tool"])
@pytest.mark.parametrize("compat_memory", [False, True])
def test_visual_grading_links_frame_time_pixels_and_actual_report(tmp_path, invalid, compat_memory):
    from hashlib import sha256
    import base64
    import io
    from PIL import Image
    c=case("FC-09");directory=tmp_path/c["robot_id"];directory.mkdir()
    buf=io.BytesIO();Image.new("RGB",(32,32),"red").save(buf,format="JPEG");pixels=buf.getvalue()
    digest=sha256(pixels).hexdigest();(directory/(digest+".jpg")).write_bytes(pixels)
    stamp=datetime.fromtimestamp(10,timezone.utc).isoformat()
    payload=dict(observation_kind="rgb_vlm_scene",status="observed",summary="红色箱状障碍物",
        entities=[dict(name="红色障碍物")],image=dict(sha256=digest,relative_path=digest+".jpg",frame_id="fireclaw_camera_optical_frame"))
    event=dict(mission_id="test",subtask_id="node-1",event_id="image-event",observed_at=stamp,payload=payload)
    if invalid=="old_image":event["observed_at"]=datetime.fromtimestamp(8,timezone.utc).isoformat()
    if invalid=="wrong_source":payload["image"]["frame_id"]="other_robot_camera"
    if compat_memory:
        event=dict(mission_id=event["mission_id"],subtask_id=event["subtask_id"],record_id=event["event_id"],
            content={**payload,"_embodied":{"observed_at":event["observed_at"]}})
    (directory/"embodied-memory.jsonl").write_text(json.dumps(event)+'\n')
    calls=tmp_path/"model-calls";calls.mkdir()
    request=dict(messages=[dict(content=[dict(type="image_url",image_url=dict(url="data:image/jpeg;base64,"+base64.b64encode(pixels if invalid!="unmatched_pixels" else b"other").decode()))])])
    (calls/"000-r1-request.json").write_text(json.dumps(request))
    (calls/"000-r1-timing.json").write_text(json.dumps(dict(http_status=200,actual_model="fixed-model",role="r1",completed_at=stamp)))
    (calls/"000-r1-response.json").write_text(json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(function=dict(name="observe_scene"))]))])))
    report=dict(summary="观察到红色障碍物，证据 image-event" if invalid!="no_citation" else "观察到红色障碍物")
    telemetry=dict(samples=[dict(epoch=10,robots=[dict(x=-1.7,y=-.8,yaw=0)])])
    action=dict(skill_name="capture_scene",status="failed" if invalid=="proposed_only" else "succeeded",dry_run=False,
        started_at=datetime.fromtimestamp(10.5 if invalid=="frame_before_tool" else 9.5,timezone.utc).isoformat(),
        ended_at=datetime.fromtimestamp(11,timezone.utc).isoformat(),
        output=dict(event_id="image-event",image_sha256="other" if invalid=="wrong_capture_hash" else digest))
    result=grade_visual(tmp_path,c,telemetry,[dict(ended_at=datetime.fromtimestamp(9,timezone.utc).isoformat())],report,"test",point_matches,yaw_error,"fixed-model",[dict(state=dict(actions=[action]))])
    assert result["passed"] is (invalid is None)
