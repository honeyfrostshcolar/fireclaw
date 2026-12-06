"""Multi-stage development-case contracts and independent physical grading."""
from datetime import datetime
import base64
from hashlib import sha256
import json
import math
from pathlib import Path


def validate_multistage_plan(plan, case, matches):
    tasks = plan.get("subtasks", [])
    goals = case["goals"]
    if len(tasks) != len(goals) + int(case.get("visual", False)):
        return False
    for index, task in enumerate(tasks):
        if task.get("robot_id") != case["robot_id"]:
            return False
        is_visual = index >= len(goals) and case.get("visual")
        if not is_visual and not matches(task.get("target", {}), goals[min(index, len(goals)-1)]):
            return False
        if is_visual:
            target=task.get("target",{})
            parameters=target.get("parameters",{})
            reference=parameters.get("observation_pose",{})
            if (set(target)!={"frame_id","parameters"} or target.get("frame_id")!="map"
                    or set(parameters)!={"source","observation_pose"} or parameters.get("source")!="current_camera"
                    or not matches({"frame_id":reference.get("frame_id"),"pose":reference},goals[-1])
                    or task.get("capability_required")!="rgb_observation"):
                return False
        if index < len(goals) and task.get("task_type", "navigation") not in {"navigation", "navigate", "patrol"}:
            return False
        if index < len(goals) and task.get("capability_required") not in {"navigation","patrol","navigate","navigate_to_point"}:
            return False
        if index >= len(goals) and task.get("task_type") not in {"reconnaissance","visual_observation","observation"}:
            return False
        if index and task.get("execution_group", 0) <= tasks[index-1].get("execution_group", 0):
            return False
    return True


def grade_stages(case, suite, telemetry, task_traces, final, current, matches, angle_error):
    robot_index = 0 if case["robot_id"] == "gazebo_turtlebot3" else 1
    selected, other = case["robot_id"], ("gazebo_turtlebot3_2" if robot_index == 0 else "gazebo_turtlebot3")
    actions = [a for trace in task_traces for a in trace.get("state", {}).get("actions", [])]
    nav = [a for a in actions if a.get("skill_name", a.get("skill")) == "navigate_to_point"]
    # Some legacy traces use name instead of skill_name; action input shapes
    # still have to be independently matched against the actual ROS goals.
    if not nav:
        nav = [a for a in actions if a.get("name") == "navigate_to_point"]
    nav.sort(key=lambda a:a.get("started_at") or "")
    goals = telemetry["goals"][selected]
    failed_case = bool(case.get("expected_first_failure"))
    expected_goals = case["goals"][:1] if failed_case else case["goals"]
    exact_goals = (len(goals) == len(expected_goals) and all(matches(g, t) for g,t in zip(goals, expected_goals)))
    stage_results = []
    for number, target in enumerate(expected_goals):
        action = nav[number] if number < len(nav) else None
        end = datetime.fromisoformat(action["ended_at"]).timestamp() if action and action.get("ended_at") else None
        sample = min(telemetry["samples"], key=lambda p:abs(p["epoch"]-end)) if end and telemetry["samples"] else None
        pose = sample["robots"][robot_index] if sample else None
        position = math.hypot(pose["x"]-target["x"],pose["y"]-target["y"]) if pose else None
        yaw = angle_error(pose["yaw"],target["yaw"]) if pose else None
        stage_results.append(dict(index=number, target=target, action_status=action.get("status") if action else None,
            ended_at=action.get("ended_at") if action else None, truth=pose,
            sample_gap_seconds=abs(sample["epoch"]-end) if sample else None,
            position_error_m=position, yaw_error_rad=yaw,
            reached=bool(pose and abs(sample["epoch"]-end) < .5 and position <= suite["position_tolerance_m"] and yaw <= suite["yaw_tolerance_rad"])))
    contact_coverage = True
    gaps = {}
    prohibited = []
    for robot, records in telemetry["contacts"].items():
        times = [r["wall"] for r in records]
        gap = max((b-a for a,b in zip(times,times[1:])), default=math.inf)
        gaps[robot] = gap if math.isfinite(gap) else None
        contact_coverage &= bool(telemetry["samples"] and len(times)>1 and gap<2
            and times[0]<telemetry["samples"][0]["wall"]+.15
            and times[-1]>telemetry["samples"][-1]["wall"]-.15)
        prohibited.extend(s for r in records for s in r["states"] if s["classification"]!="allowed_support_contact")
    checks = dict(exact_native_goals=exact_goals,
        other_robot_not_commanded=not telemetry["goals"][other] and not telemetry["commands"][other],
        other_physically_idle=all(p["robots"][1-robot_index]["linear"]<.02 and p["robots"][1-robot_index]["angular"]<.05 for p in telemetry["samples"]),
        both_stopped=all(p["linear"]<.02 and p["angular"]<.05 for p in final),
        contact_coverage=bool(contact_coverage), no_prohibited_contacts=bool(contact_coverage and not prohibited),
        native_actions_not_dry_run=bool(nav) and all(a.get("dry_run") is False for a in nav))
    if failed_case:
        checks.update(mission_failed=current.get("status") in {"failed","blocked","cancelled"},
            first_action_failed=len(nav)==1 and nav[0].get("status") in {"failed","cancelled","timed_out"},
            dependent_not_dispatched=len(goals)==1 and matches(goals[0],case["goals"][0]) and len(task_traces)==1)
    else:
        checks.update(mission_completed=current.get("status") in {"completed","succeeded"},
            all_navigation_actions_completed=len(nav)==len(case["goals"]) and all(a.get("status")=="succeeded" for a in nav),
            every_intermediate_goal_reached=all(s["reached"] for s in stage_results),
            sequential_actions=all(a.get("ended_at") and b.get("started_at") and a["ended_at"]<=b["started_at"] for a,b in zip(nav,nav[1:])))
    if case.get("visual"):
        # Camera provenance and the report require their own audit; ordinary
        # navigation completion can never satisfy the observation case.
        checks["post_navigation_visual_evidence_verified"] = False
    return dict(checks=checks, stages=stage_results, contact_max_gap_seconds=gaps,
                navigation_actions=nav, passed=all(checks.values()))


def grade_visual(directory, case, telemetry, nav, report_response, mission_id, matches, angle_error, expected_model=None, task_traces=()):
    """Link post-arrival camera acquisition, real VLM input and cited report."""
    memory = Path(directory) / case["robot_id"] / "embodied-memory.jsonl"
    records = [json.loads(line) for line in memory.read_text().splitlines() if line.strip()] if memory.exists() else []
    records = [dict(mission_id=e.get("mission_id"),subtask_id=e.get("subtask_id"),event_id=e.get("record_id"),
        observed_at=e["content"].get("_embodied",{}).get("observed_at",e.get("created_at")),
        payload=e["content"]) if "content" in e else e for e in records]
    end = datetime.fromisoformat(nav[0]["ended_at"]).timestamp() if nav and nav[0].get("ended_at") else math.inf
    actual_inputs = set()
    explicit_observation = False
    for path in (Path(directory)/"model-calls").glob("*-request.json"):
        timing = path.with_name(path.name.replace("-request.json","-timing.json"))
        status=json.loads(timing.read_text()) if timing.exists() else {}
        if status.get("http_status") != 200 or (expected_model and status.get("actual_model") != expected_model):
            continue
        body = json.loads(path.read_text())
        response_path=path.with_name(path.name.replace("-request.json","-response.json"))
        if response_path.exists() and status.get("role")=="r1" and status.get("completed_at") and datetime.fromisoformat(status["completed_at"]).timestamp()>=end:
            response=json.loads(response_path.read_text())
            explicit_observation |= any(t.get("function",{}).get("name") in {"observe_scene","capture_scene"}
                for c in response.get("choices",[]) for t in c.get("message",{}).get("tool_calls",[]))
        for message in body.get("messages",[]):
            content = message.get("content")
            if isinstance(content,list):
                for item in content:
                    url=item.get("image_url",{}).get("url","")
                    if url.startswith("data:image/jpeg;base64,"):
                        actual_inputs.add(sha256(base64.b64decode(url.split(",",1)[1],validate=True)).hexdigest())
    jpgs = {p.stem:p for p in (Path(directory)/case["robot_id"]).rglob("*.jpg")}
    candidates = []
    for event in records:
        payload=event.get("payload",{})
        if event.get("mission_id")!=mission_id or payload.get("observation_kind")!="rgb_vlm_scene" or payload.get("status")!="observed":
            continue
        when=datetime.fromisoformat(event["observed_at"]).timestamp()
        if when<=end or not telemetry["samples"]:
            continue
        sample=min(telemetry["samples"],key=lambda s:abs(s["epoch"]-when))
        pose=sample["robots"][0]
        target=case["goal"]
        image=payload.get("image",{});digest=image.get("sha256")
        text=json.dumps(payload.get("entities",[]),ensure_ascii=False).lower()
        visible=("红" in text or "red" in text) and any(w in text for w in ("障碍","箱","盒","块","物体","box","object","obstacle","rectang"))
        valid=bool(abs(sample["epoch"]-when)<.5 and math.hypot(pose["x"]-target["x"],pose["y"]-target["y"])<=.25
            and angle_error(pose["yaw"],target["yaw"])<=.35 and visible and digest in actual_inputs
            and digest in jpgs and sha256(jpgs[digest].read_bytes()).hexdigest()==digest
            and image.get("frame_id")=="fireclaw_camera_optical_frame")
        candidates.append(dict(event_id=event.get("event_id"), subtask_id=event.get("subtask_id"), observed_at=event["observed_at"],
            image=image, summary=payload.get("summary"), entities=payload.get("entities",[]), frame_truth=pose, verified=valid))
    report=report_response.get("report",report_response) if isinstance(report_response,dict) else {}
    report_text=json.dumps({k:v for k,v in report.items() if k not in {"robot_results","command","corrections","mission_id","generated_at"}},ensure_ascii=False).lower()
    good=[c for c in candidates if c["verified"]]
    executed=[a for trace in task_traces for a in trace.get("state",{}).get("actions",[])
        if a.get("skill_name")=="capture_scene" and a.get("status")=="succeeded" and a.get("dry_run") is False
        and a.get("started_at") and a.get("ended_at")]
    linked=any(a.get("output",{}).get("event_id")==c["event_id"]
        and a.get("output",{}).get("image_sha256")==c["image"].get("sha256")
        and end<=datetime.fromisoformat(a["started_at"]).timestamp()
        <datetime.fromisoformat(c["observed_at"]).timestamp()<=datetime.fromisoformat(a["ended_at"]).timestamp()
        for a in executed for c in good)
    cited=any(any(ref and str(ref).lower() in report_text for ref in
        (c["event_id"],c["subtask_id"],c["image"].get("sha256"),c["image"].get("relative_path"))) for c in good)
    mentions=("红" in report_text or "red" in report_text) and any(w in report_text for w in ("障碍","箱","盒","块","物体","box","object","obstacle"))
    checks=dict(fresh_post_navigation_image_and_vlm=bool(good),explicit_observe_scene_after_arrival=bool(explicit_observation),
        capture_action_and_evidence_match=bool(linked),
        report_describes_visible_obstacle=bool(mentions),report_cites_actual_evidence=bool(cited))
    return dict(checks=checks, candidates=candidates, report_generated_by=report.get("generated_by"), passed=all(checks.values()))
