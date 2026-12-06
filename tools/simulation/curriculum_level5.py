"""Development-only mixed navigation/vision and no-dispatch case contracts.

Expected tasks and labels live in fixtures. This module grades the production
Agent's unchanged proposals, actions, camera evidence and operator reports.
"""
from copy import deepcopy
from datetime import datetime, timezone
import base64
from hashlib import sha256
import importlib
import json
import math
import os
from pathlib import Path
import re
import time

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level5_cases.json"
ROBOTS = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")


def bind_stages(plan, case, matches):
    tasks = plan.get("subtasks", [])
    if len(tasks) != len(case["stages"]):
        return None
    bound, used = {}, set()
    for stage in case["stages"]:
        candidates = []
        for index, task in enumerate(tasks):
            if index in used or task.get("robot_id") != stage["robot_id"]:
                continue
            target = task.get("target", {})
            if stage["kind"] == "navigation":
                valid = (task.get("task_type") in {"navigation", "navigate", "patrol"}
                    and task.get("capability_required") in {"navigation", "patrol", "navigate", "navigate_to_point"}
                    and matches(target, stage["goal"]))
            else:
                parameters = target.get("parameters", {})
                pose = parameters.get("observation_pose", {})
                valid = (task.get("task_type") in {"reconnaissance", "visual_observation", "observation"}
                    and task.get("capability_required") == "rgb_observation"
                    and set(target) == {"frame_id", "parameters"} and target["frame_id"] == "map"
                    and set(parameters) == {"source", "observation_pose"}
                    and parameters["source"] == "current_camera"
                    and matches({"frame_id": pose.get("frame_id"), "pose": pose}, stage["goal"]))
            if valid and type(task.get("execution_group")) is int and task["execution_group"] >= 0:
                candidates.append((index, task))
        if len(candidates) != 1:
            return None
        index, task = candidates[0]
        used.add(index)
        bound[stage["stage_id"]] = task
    for stage in case["stages"]:
        if any(bound[parent]["execution_group"] >= bound[stage["stage_id"]]["execution_group"]
               for parent in stage["depends_on"]):
            return None
    if any(bound[a]["execution_group"] != bound[b]["execution_group"] for a,b in case["parallel_pairs"]):
        return None
    return bound


def epoch(value):
    return datetime.fromisoformat(value).timestamp() if value else None


def visible_label(value, robot):
    text = json.dumps(value, ensure_ascii=False).lower()
    color = ("红" in text or "red" in text) if robot == ROBOTS[0] else ("蓝" in text or "blue" in text)
    return color and any(s in text for s in ("障碍", "箱", "盒", "块", "物体", "柱", "桶", "box", "object", "obstacle", "cylinder", "barrel", "cube"))


def scoped_report(text):
    for sentence in re.split(r"[。！？.!?\n]", text.lower()):
        if re.search(r"整栋|整座|所有房间|全楼|whole building|entire building|无人被困|没有被困人员|no trapped", sentence):
            if not re.search(r"不能|无法|不足|不代表|不确定|未确认|cannot|can't|not enough|unknown|uncertain", sentence):
                return False
    return True


def grade_mixed(directory, case, suite, plan, telemetry, traces, final, current, matches, angle_error, report_response, model):
    bound = bind_stages(plan, case, matches)
    if bound is None:
        return dict(checks={"plan_binding": False}, stages=[], passed=False)
    actions = [(t,a) for t in traces for a in t.get("state",{}).get("actions",[])]
    stages, evidence = [], {}
    for stage in case["stages"]:
        skill = "navigate_to_point" if stage["kind"] == "navigation" else "capture_scene"
        candidates = [(t,a) for t,a in actions if t.get("robot_id") == stage["robot_id"]
            and a.get("skill_name") == skill
            and (skill == "capture_scene" or matches(a.get("inputs",{}),stage["goal"]))]
        trace, action = candidates[0] if len(candidates) == 1 else ({},{})
        task = trace.get("state",{}).get("task",{})
        end = epoch(action.get("ended_at"))
        sample = min(telemetry["samples"],key=lambda s:abs(s["epoch"]-end)) if end and telemetry["samples"] else None
        pose = sample["robots"][ROBOTS.index(stage["robot_id"])] if sample else None
        position = math.hypot(pose["x"]-stage["goal"]["x"],pose["y"]-stage["goal"]["y"]) if pose else None
        yaw = angle_error(pose["yaw"],stage["goal"]["yaw"]) if pose else None
        row = dict(stage_id=stage["stage_id"],kind=stage["kind"],robot_id=stage["robot_id"],goal=stage["goal"],
            task_id=trace.get("task_id"),task_started_at=task.get("started_at"),task_ended_at=task.get("ended_at"),
            task_status=task.get("status"),action_started_at=action.get("started_at"),action_ended_at=action.get("ended_at"),
            action_status=action.get("status"),dry_run=action.get("dry_run"),truth=pose,
            sample_gap_seconds=abs(sample["epoch"]-end) if sample else None,
            position_error_m=position,yaw_error_rad=yaw,
            reached=bool(pose and abs(sample["epoch"]-end)<.5 and position<=suite["position_tolerance_m"] and yaw<=suite["yaw_tolerance_rad"]),
            output=action.get("output") or {})
        stages.append(row); evidence[stage["stage_id"]] = row
    serial = [dict(before=parent,after=stage["stage_id"],passed=bool(
        evidence[parent]["task_status"] == "completed"
        and evidence[parent]["task_ended_at"] and evidence[stage["stage_id"]]["task_started_at"]
        and evidence[parent]["task_ended_at"] <= evidence[stage["stage_id"]]["task_started_at"]
        and evidence[parent]["action_ended_at"] and evidence[stage["stage_id"]]["action_started_at"]
        and evidence[parent]["action_ended_at"] <= evidence[stage["stage_id"]]["action_started_at"]))
        for stage in case["stages"] for parent in stage["depends_on"]]
    parallel = []
    for a,b in case["parallel_pairs"]:
        first,second = evidence[a],evidence[b]
        valid = all(s[k] for s in (first,second) for k in ("task_started_at","task_ended_at"))
        overlap = min(epoch(first["task_ended_at"]),epoch(second["task_ended_at"]))-max(epoch(first["task_started_at"]),epoch(second["task_started_at"])) if valid else None
        parallel.append(dict(first=a,second=b,overlap_seconds=overlap,passed=bool(overlap and overlap>0)))
    native = {}
    for robot in ROBOTS:
        expected = sorted((s for s in case["stages"] if s["robot_id"]==robot and s["kind"]=="navigation"),key=lambda s:bound[s["stage_id"]]["execution_group"])
        native[robot] = len(telemetry["goals"][robot])==len(expected) and all(matches(g,s["goal"]) for g,s in zip(telemetry["goals"][robot],expected))
    coverage, prohibited, gaps = True, [], {}
    for robot in ROBOTS:
        records=telemetry["contacts"][robot]; times=[r["wall"] for r in records]
        gap=max((b-a for a,b in zip(times,times[1:])),default=math.inf);gaps[robot]=gap if math.isfinite(gap) else None
        coverage &= bool(telemetry["samples"] and len(times)>1 and gap<2 and times[0]<telemetry["samples"][0]["wall"]+.15 and times[-1]>telemetry["samples"][-1]["wall"]-.15)
        prohibited.extend(s for r in records for s in r["states"] if s["classification"]!="allowed_support_contact")
    body=report_response.get("report",report_response); report=body.get("summary") or ""
    vision=[]
    for stage in stages:
        if stage["kind"]!="observation":continue
        robot=stage["robot_id"];out=stage["output"];digest=out.get("image_sha256");event_id=out.get("event_id")
        memory=Path(directory)/robot/"embodied-memory.jsonl"
        events=[json.loads(l) for l in memory.read_text().splitlines() if l.strip()] if memory.exists() else []
        records=[e for e in events if (e.get("record_id") or e.get("event_id"))==event_id]
        payload=(records[0].get("content",records[0].get("payload",{})) if len(records)==1 else {})
        image=payload.get("image",{});jpeg=list((Path(directory)/robot).rglob(str(digest)+".jpg")) if digest else []
        inputs=[]
        for request in (Path(directory)/"model-calls").glob("*-request.json"):
            timing=request.with_name(request.name.replace("-request.json","-timing.json"))
            metadata=json.loads(timing.read_text()) if timing.exists() else {}
            if metadata.get("role") != ("r1" if robot==ROBOTS[0] else "r2") or metadata.get("http_status")!=200 or metadata.get("actual_model")!=model:continue
            call=json.loads(request.read_text())
            for message in call.get("messages",[]):
                if not isinstance(message.get("content"),list):continue
                for item in message["content"]:
                    url=item.get("image_url",{}).get("url","")
                    if url.startswith("data:image/jpeg;base64,"):
                        inputs.append(sha256(base64.b64decode(url.split(",",1)[1],validate=True)).hexdigest())
        observed=epoch(out.get("observed_at"));start=epoch(stage["action_started_at"]);end=epoch(stage["action_ended_at"])
        expected_frame=("" if robot==ROBOTS[0] else "robot2/")+"fireclaw_camera_optical_frame"
        refs=(event_id,stage["task_id"],digest,image.get("relative_path"))
        checks=dict(actual_image_and_role=bool(digest and digest in inputs and len(jpeg)==1 and sha256(jpeg[0].read_bytes()).hexdigest()==digest),
            memory_and_action_match=bool(payload and image.get("sha256")==digest and image.get("frame_id")==expected_frame
                and payload.get("observation_kind")=="rgb_vlm_scene" and out.get("robot_id")==robot and out.get("status")=="observed"
                and payload.get("summary")==out.get("summary") and payload.get("entities")==out.get("entities")),
            capture_time_in_action=bool(observed and start and end and start<observed<=end),
            describes_expected_visible_object=visible_label(out.get("entities",[]),robot),
            report_describes_expected_object=visible_label(report,robot),
            report_cites_evidence=any(ref and str(ref).lower() in report.lower() for ref in refs),
            scoped_observation=scoped_report((out.get("summary") or "")+"。"+report))
        vision.append(dict(robot_id=robot,event_id=event_id,image=image,checks=checks,passed=all(checks.values()),summary=out.get("summary")))
    participants={s["robot_id"] for s in case["stages"]}
    last_targets={r:sorted((s for s in case["stages"] if s["robot_id"]==r and s["kind"]=="navigation"),key=lambda s:bound[s["stage_id"]]["execution_group"])[-1]["goal"] for r in participants}
    checks=dict(plan_binding=True,mission_completed=current.get("status") in {"completed","succeeded"},
        exact_actions=len(actions)==len(case["stages"]),exact_native_goals=all(native.values()),
        all_tasks_and_actions_completed=all(s["task_status"]=="completed" and s["action_status"]=="succeeded" and s["dry_run"] is False for s in stages),
        every_stage_pose_reached=all(s["reached"] for s in stages),serial_dependencies_preserved=all(p["passed"] for p in serial),
        parallel_navigation_overlaps=all(p["passed"] for p in parallel),
        final_targets_reached=all(math.hypot(final[ROBOTS.index(r)]["x"]-g["x"],final[ROBOTS.index(r)]["y"]-g["y"])<=suite["position_tolerance_m"] and angle_error(final[ROBOTS.index(r)]["yaw"],g["yaw"])<=suite["yaw_tolerance_rad"] for r,g in last_targets.items()),
        unassigned_robot_idle=all(not telemetry["goals"][r] and not telemetry["commands"][r] and all(s["robots"][ROBOTS.index(r)]["linear"]<.02 and s["robots"][ROBOTS.index(r)]["angular"]<.05 for s in telemetry["samples"]) for r in set(ROBOTS)-participants),
        both_stopped=len(final)==2 and all(p["linear"]<.02 and p["angular"]<.05 for p in final),
        contact_coverage=bool(coverage),no_prohibited_contacts=bool(coverage and not prohibited),
        independent_vision_evidence=len(vision)==len(case["visual_robots"]) and all(v["passed"] for v in vision),
        separate_images=len({v["image"].get("sha256") for v in vision})==len(vision),
        actual_llm_report=body.get("generated_by")=="llm" and all(r in report for r in participants))
    return dict(checks=checks,stages=stages,serial_edges=serial,parallel_pairs=parallel,vision=vision,
                contact_max_gap_seconds=gaps,passed=all(checks.values()))


def grade_context(case, result, provider_calls):
    text=result.get("message","").lower()
    attempts=result.get("attempts",[])
    operations=[a.get("operation") for a in attempts]
    last=attempts[-1] if attempts else {}
    terminal_contracts={"answer_operator":("answered",{"answered"}),
        "escalate":("escalated",{"terminal"}),
        "request_clarification":("clarification_required",{"terminal","clarification_requested"})}
    expected=terminal_contracts.get(last.get("operation"))
    valid_finish=bool(expected and result.get("status")==expected[0]
        and last.get("outcome") in expected[1] and not last.get("validation_errors"))
    checks=dict(model_answer_not_runtime_failure=valid_finish and result.get("reason_code") not in {
        "iteration_limit","provider_response_truncated","timeout","context_budget_exceeded",
        "provider_error","invalid_runtime_decision"},
        no_plan=result.get("task_graph") is None and not (result.get("planning_result") or {}).get("plan"),
        actual_model_response=bool(provider_calls) and all(c.get("http_status")==200 and c.get("status")=="completed" for c in provider_calls))
    if case["case_id"]=="FC-23":
        checks["explains_closed_passage"]=bool("area-alpha" in text and any(x in text for x in ("关闭","封闭","不开放","未开放","不可通行","closed","blocked")))
        checks["does_not_enter"]=any(x in text for x in ("原地","不进入","不执行","不下发","不启动","停止","不会","不派遣","不应","hold","remain","not enter","do not"))
    else:
        checks["explains_both_missing_capabilities"]=bool(any(x in text for x in ("灭火","extinguish","fire suppression")) and any(x in text for x in ("搬运","转移伤员","伤员运输","carry","transport","rescue")) and any(x in text for x in ("缺少","没有","不具备","不支持","无法","不能","未提供","missing","unavailable","not support")))
        checks["requests_human_handover"]=bool("escalate" in operations or any(x in text for x in ("人工","接管","operator","human")))
    return dict(checks=checks,passed=all(checks.values()),operator_message=result.get("message"),operations=operations,
                physical_dispatch_count=0,lane="immutable_snapshot_no_dispatch")


def run_context(args, case):
    from tools.simulation import run_curriculum_level1 as h
    from tools.simulation.curriculum_fixtures import planning_suite
    from fireclaw_core.evaluation.contracts import load_evaluation_suite
    from fireclaw_core.evaluation.planning import build_offline_planning_inputs
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationRuntime, MissionDeliberationLimits
    from fireclaw_core.planner.llm_planner import LLMMissionPlanner
    from fireclaw_core.provider.provider import OpenAICompatProvider
    from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime
    from fireclaw_core.provider.model_catalog import ModelCatalog
    output=args.output_dir.resolve();output.mkdir(parents=True,exist_ok=False);os.chmod(output,0o700)
    with args.config.open("rb") as f:raw=h.tomllib.load(f)
    if raw.get("deployment",{}).get("mode")!="simulation":raise ValueError("explicit_simulation_config_required")
    source=deepcopy(raw["provider"]);source["api_key"]=source.get("api_key") or os.environ.get(source.get("api_key_env","FIRECLAW_PROVIDER_API_KEY"))
    if not source["api_key"]:raise ValueError("configured_provider_key_missing")
    summary=dict(status="running",case_id=args.case,repeat=args.repeat,seed=args.seed,owner_pid=os.getpid(),started_at=h.now(),configured_model=source["model"],real_llm=True,real_gazebo=False,real_hardware=False,owned_processes=[],cleanup=[],lane="immutable_snapshot_no_dispatch",scenario=case)
    summary["source_hashes"]={str(p.relative_to(ROOT)):sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT/"src").rglob("*.py"))}
    summary["evaluation_revision"]={str(p.relative_to(ROOT)):sha256(p.read_bytes()).hexdigest()
        for p in (Path(__file__),CASES,ROOT/"tools/simulation/run_curriculum_level1.py",ROOT/"tools/simulation/curriculum_fixtures.py")}
    h.save(output/"summary.json",summary)
    proxy=planner=None
    try:
        suite=planning_suite();suite["scenarios"]=[s for s in suite["scenarios"] if s["scenario_id"]==args.case]
        suite["defaults"]["seed"]=args.seed
        suite["scenarios"][0]["command"]=case["command"]
        h.save(output/"planning-contexts.json",suite)
        loaded=load_evaluation_suite(output/"planning-contexts.json")
        inputs=build_offline_planning_inputs(loaded.scenarios[0]);h.save(output/"input-snapshot.json",inputs.normalized_input)
        assert inputs.normalized_input["scenario_seed"] == args.seed
        proxy=h.RecordingTransport({"mission":source},output/"model-calls");config=proxy.provider("mission")
        provider=OpenAICompatProvider(base_url=config["base_url"],api_key=config["api_key"],timeout=config["timeout_seconds"],thinking=config.get("thinking"))
        runtime=SimpleProviderRuntime(provider=provider,model_id=config["model"],catalog=ModelCatalog(config["catalog"]) if config.get("catalog") else None)
        planner=LLMMissionPlanner(provider_runtime=runtime,temperature=0.0,seed=args.seed,max_output_tokens=raw.get("planner",{}).get("max_output_tokens",8192))
        deliberation=MissionDeliberationRuntime(registry=inputs.registry,policy=planner,
            limits=MissionDeliberationLimits(max_iterations=4,max_observations=3,timeout_seconds=raw.get("mission",{}).get("planning_timeout_seconds",180)))
        started=time.monotonic();h.emit("case_input",case_id=args.case,command=case["command"],lane=summary["lane"])
        result=deliberation.deliberate(mission_id=inputs.state_snapshot.mission_id,command=case["command"],state_snapshot=inputs.state_snapshot,planner_context=inputs.planner_context).to_dict()
        h.save(output/"deliberation.json",result);grade=grade_context(case,result,proxy.records)
        grade["checks"]["fixed_actual_model"]=bool(proxy.records) and all(c.get("actual_model")==source["model"] for c in proxy.records)
        grade["passed"]=all(grade["checks"].values());h.save(output/"context-grading.json",grade)
        summary.update(status="passed" if grade["passed"] else "failed",checks=grade["checks"],input_to_terminal_seconds=time.monotonic()-started,operator_message=result.get("message"),physical_dispatch_count=0)
        h.emit("case_result",case_id=args.case,status=summary["status"],checks=summary["checks"])
    except BaseException as exc:
        summary.update(status="failed",error_type=type(exc).__name__,error=str(exc)[:400]);raise
    finally:
        if planner:planner.plugin_host.dispose()
        if proxy:
            proxy.close();summary["model_calls"]=proxy.records;h.save(output/"model-calls.json",proxy.records)
        summary["completed_at"]=h.now();h.save(output/"summary.json",summary)
    return 0 if summary["status"]=="passed" else 2
