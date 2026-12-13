from copy import deepcopy
import json

import pytest

from fireclaw_core.memory.context_sources import ContextSourceReader
from fireclaw_core.mission.report_context import REPORT_TRACE_MAX_CHARS, project_mission_report_trace


def task(index=0, status="completed", stop=True):
    output=dict(status="succeeded", pose=dict(frame_id="map",x=-1.7,y=-.8,yaw=0),runtime_stopped=stop,
                resource_release_safe=stop,elapsed_seconds=8.5)
    return dict(task_id=f"task-{index}",robot_id=f"robot-{index%2}",status=status,command="Go to the supplied target",
        result=dict(status=status,runtime_stopped=stop),robot_trace=dict(
            structured_task=dict(target=dict(frame_id="map",pose=dict(x=-1.7,y=-.8,yaw=0))),
            state=dict(task=dict(started_at="2026-11-08T12:00:00+00:00",ended_at="2026-11-08T12:00:10+00:00"),
                actions=[dict(action_id=f"action-{index}",skill_name="any.plugin.tool",status="succeeded" if status=="completed" else status,
                    inputs=dict(frame_id="map",x=-1.7,y=-.8,yaw=0),output=output,dry_run=False,
                    started_at="2026-11-08T12:00:01+00:00",ended_at="2026-11-08T12:00:09+00:00")]),
            events=[dict(event_id=f"event-{index}",type="action.succeeded",timestamp="2026-11-08T12:00:09+00:00",payload=output)]))


def project(trace, **kwargs):
    return project_mission_report_trace(trace,source_ref="retained-original",**kwargs)


def test_megabytes_of_repeated_snapshots_are_not_needed_for_report_facts():
    t=task();snapshot={"raw_model_reasoning":"hidden","authorization":"grant","robot_state":{"debug":"x"*10000}}
    t["robot_trace"]["events"] += [dict(event_id=f"noise-{i}",type="action.feedback",payload=snapshot) for i in range(500)]
    trace=dict(mission_id="mission",status="completed",subtask_count=1,completed_subtask_count=1,subtasks=[t])
    original=deepcopy(trace)
    p=project(trace)
    assert len(json.dumps(p,ensure_ascii=False))<5000
    row=p["subtasks"][0]
    assert row["target"]==t["robot_trace"]["structured_task"]["target"]
    assert row["actions"][0]["output"]["pose"]==t["robot_trace"]["state"]["actions"][0]["output"]["pose"]
    assert row["actions"][0]["output"]["runtime_stopped"] is True
    assert row["evidence_events"][0]["event_id"]=="event-0"
    assert "noise-499" not in json.dumps(p)
    assert p["details_complete"] is False and p["source_ref"]=="retained-original"
    assert trace==original


@pytest.mark.parametrize("status",["failed","lost","cancelled","timed_out","blocked","escalated","unknown"])
def test_failure_at_end_of_long_mission_has_priority_and_original_position(status):
    rows=[task(i) for i in range(70)]
    rows.append(task(70,status,False))
    p=project(dict(status="failed",subtasks=rows))
    failed=next(t for t in p["subtasks"] if t["task_id"]=="task-70")
    assert failed["index"]==71 and failed["status"]==status and failed["needs_attention"] is True
    assert failed["actions"][0]["output"]["runtime_stopped"] is False
    assert p["coverage"]["total_tasks"]==71 and p["coverage"]["omitted_tasks"]>0
    assert p["coverage"]["omitted_attention_tasks"]==0
    assert len(json.dumps(p,ensure_ascii=False))<=REPORT_TRACE_MAX_CHARS
    assert [t["index"] for t in p["subtasks"]]==sorted(t["index"] for t in p["subtasks"])


@pytest.mark.parametrize("stop",[False,None,"unknown"])
def test_completed_status_does_not_turn_uncertain_stop_into_confirmed_stop(stop):
    p=project(dict(status="completed",subtasks=[task(stop=stop)]))
    row=p["subtasks"][0]
    assert row["status"]=="completed" and row["needs_attention"] is True
    assert row["actions"][0]["output"]["runtime_stopped"]==stop


def test_missing_pose_or_stop_evidence_is_never_filled_with_a_guess():
    t=task();t["robot_trace"]["state"]["actions"][0]["output"]={"status":"succeeded"};t["result"]={}
    output=project(dict(subtasks=[t]))["subtasks"][0]["actions"][0]["output"]
    assert output=={"status":"succeeded"}


def test_plugin_observations_keep_image_evidence_and_unknown_position():
    t=task();t["robot_trace"]["state"]["actions"][0]["output"]=dict(status="observed",summary="红色障碍物",
        event_id="observed-event",image_sha256="a"*64,position_status="unknown",authority="advisory",
        entities=[dict(name="red box",attributes=dict(grounding="image_only",position_status="unknown"))])
    output=project(dict(subtasks=[t]))["subtasks"][0]["actions"][0]["output"]
    assert output["event_id"]=="observed-event" and output["image_sha256"]=="a"*64
    assert output["position_status"]=="unknown" and output["authority"]=="advisory"
    assert output["entities"][0]["attributes"]["grounding"]=="image_only"


def test_huge_plugin_output_does_not_displace_late_stop_failure_fields():
    t=task();a=t["robot_trace"]["state"]["actions"][0]
    a["output"]={"debug":"x"*1000000,"status":"failed","runtime_stopped":False,"reason_code":"sensor_stale"}
    p=project(dict(subtasks=[t]));out=p["subtasks"][0]["actions"][0]["output"]
    assert out["runtime_stopped"] is False and out["reason_code"]=="sensor_stale"
    assert len(json.dumps(p))<6000 and p["subtasks"][0]["needs_attention"]


def test_omitted_anomalies_are_counted_and_global_size_is_bounded():
    p=project(dict(subtasks=[task(i,"lost",False) for i in range(60)]),max_chars=6000)
    assert p["coverage"]["attention_tasks"]==60
    assert p["coverage"]["omitted_attention_tasks"]>0
    assert p["coverage"]["task_status_counts"]=={"lost":60}
    assert len(json.dumps(p,ensure_ascii=False))<=6000


def test_original_source_can_be_expanded_without_disclosing_grants_or_reasoning(tmp_path):
    trace=dict(mission_id="mission",details="original detail"*10000,subtasks=[task()])
    trace["subtasks"][0]["robot_trace"]["state"]["actions"][0]["output"].update(
        api_key="secret-key",raw_model_reasoning="private-reasoning")
    reader=ContextSourceReader(principal={"role":"report"},path=tmp_path/"sources.sqlite3")
    ref=reader.register(trace,kind="report_trace")
    p=project_mission_report_trace(trace,source_ref=ref)
    assert "secret-key" not in json.dumps(p) and "private-reasoning" not in json.dumps(p)
    original=reader(source_ref=ref,field="/details",max_chars=3000)
    assert original["text"] and original["next_read"]
    other=ContextSourceReader(principal={"role":"other"},snapshots=reader.snapshots)
    with pytest.raises(ValueError):other(source_ref=ref,field="/details")


def test_budget_cannot_be_disabled_by_invalid_values():
    for value in (True,1000,None):
        with pytest.raises(ValueError):project({"subtasks":[]},max_chars=value)
