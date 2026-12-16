"""Private real-model formation trials and independent physical grading.

Test orchestration only: no fixture LLM responses, generated action plans, or
relaxed runtime criteria. Reuses the earlier curriculum's transport and CLI.
"""
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import traceback
import xml.etree.ElementTree as ET

from tools.simulation.run_curriculum_level1 import (
    ROOT, ROBOTS, MODELS, RecordingTransport, configure_report_mode, emit,
    free_port, now, planning_failure, point_matches, save, stop_owned, tomllib,
    toml_text, wait_until, yaw, yaw_error,
)
from fireclaw_core.evaluation.system import _classify_collision_pair

PLUGIN = ROOT / "extensions/formation-abc-swarm"
CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level4_cases.json"


def finite_reading(value):
    return value if math.isfinite(value) else None


def cleanup_trial(output, telemetry, summary, mission, subscribers, initialized, processes, logs, proxy):
    """An archive error must never skip shutdown of owned robot processes."""
    errors = []
    def attempt(label, fn):
        try:
            fn()
        except Exception as exc:
            errors.append(dict(stage=label, error_type=type(exc).__name__, message=str(exc)[:200]))
    if mission:
        attempt("mission_stop", mission.stop)
    for subscriber in subscribers:
        attempt("subscriber_stop", subscriber.unregister)
    attempt("telemetry_archive", lambda: save(output / "telemetry.json", telemetry))
    if initialized:
        import rospy
        attempt("probe_shutdown", lambda: rospy.signal_shutdown("owned_curriculum_trial_complete"))
    for name, process in reversed(processes):
        attempt("process_stop:"+name, lambda n=name, p=process: summary["cleanup"].append(dict(name=n, **stop_owned(p))))
    for log in logs:
        attempt("log_close", log.close)
    if proxy:
        attempt("transport_close", proxy.close)
        summary["model_calls"] = proxy.records
        attempt("model_archive", lambda: save(output / "model-calls.json", proxy.records))
    if errors:
        summary.update(status="failed", cleanup_errors=errors)
    summary["completed_at"] = now()
    save(output / "summary.json", summary)


def bind_formations(plan, case):
    tasks = plan.get("subtasks", [])
    if len(tasks) != 2 * len(case["goals"]):
        return None
    groups, operations, previous_group = [], set(), -1
    for goal in case["goals"]:
        pair = [t for t in tasks if point_matches(t.get("target", {}).get("parameters", {}).get("reference_goal", {}), goal)]
        if len(pair) != 2 or {t.get("robot_id") for t in pair} != set(ROBOTS):
            return None
        params = pair[0].get("target", {}).get("parameters", {})
        operation = params.get("operation_id")
        group = pair[0].get("execution_group")
        if (not isinstance(operation, str) or not operation or operation in operations
                or type(group) is not int or group <= previous_group
                or params.get("robot_ids") != list(ROBOTS) or params.get("profile_id") != "column_0_6m"
                or any(t.get("task_type") != "formation" or t.get("capability_required") != "formation"
                    or t.get("target", {}).get("pose") is not None
                    or t.get("target", {}).get("parameters") != params
                    or t.get("execution_group") != group for t in pair)):
            return None
        groups.append(dict(goal=goal, operation_id=operation, parameters=params, tasks=pair))
        operations.add(operation)
        previous_group = group
    return groups


def column(pose):
    a, b = pose
    dx, dy = b["x"] - a["x"], b["y"] - a["y"]
    c, s = math.cos(a["yaw"]), math.sin(a["yaw"])
    return dict(distance_error=abs(math.hypot(dx, dy) - .6),
                lateral=abs(-s * dx + c * dy), behind=c * dx + s * dy < 0)


def _epoch(value):
    return datetime.fromisoformat(value).timestamp() if value else None


def _quality(samples, start, end, policy):
    """Ground truth moving interval; initial forming and final dwell excluded."""
    rows = [s for s in samples if start <= s["epoch"] <= end]
    total = good = excursion = maximum = squared = lateral = 0.
    for a, b in zip(rows, rows[1:]):
        dt = b.get("ros_time", b["epoch"]) - a.get("ros_time", a["epoch"])
        if not 0 < dt <= .5:
            continue
        ma, mb = column(a["robots"]), column(b["robots"])
        valid = lambda m: (m["behind"] and m["distance_error"] <= policy["process_distance_tolerance_m"]
                            and m["lateral"] <= policy["process_lateral_tolerance_m"])
        total += dt
        squared += dt * (ma["distance_error"]**2 + mb["distance_error"]**2) / 2
        lateral += dt * (ma["lateral"]**2 + mb["lateral"]**2) / 2
        good += dt if valid(ma) and valid(mb) else 0
        excursion = excursion + dt if not valid(mb) else 0.
        maximum = max(maximum, excursion)
    return dict(seconds=total, samples=len(rows), ratio=good / total if total else None,
        distance_rmse_m=math.sqrt(squared / total) if total else None,
        lateral_rmse_m=math.sqrt(lateral / total) if total else None,
        max_excursion_seconds=maximum,
        passed=total > 0 and good / total >= policy["process_minimum_ratio"]
            and maximum <= policy["process_grace_seconds"])


def grade_formation(case, suite, plan, telemetry, traces, final, current):
    groups = bind_formations(plan, case)
    if not groups:
        return dict(checks={"shared_plan_binding": False}, stages=[], passed=False)
    policy = suite["evaluation_policy"]
    actual = [(t, a) for t in traces for a in t.get("state", {}).get("actions", [])]
    stages, evidence = [], []
    for group in groups:
        operation = group["operation_id"]
        selected = [(t, a) for t, a in actual if a.get("inputs", {}).get("operation_id") == operation]
        finished = [_epoch(a.get("ended_at")) for t, a in selected]
        end = max(finished) if len(finished) == 2 and all(finished) else None
        sample = min(telemetry["samples"], key=lambda s: abs(s["epoch"]-end)) if end and telemetry["samples"] else None
        geometry = column(sample["robots"]) if sample else {}
        pose = sample["robots"][0] if sample else {}
        goal = group["goal"]
        distance = math.hypot(pose["x"]-goal["x"], pose["y"]-goal["y"]) if pose else None
        angle = yaw_error(pose["yaw"], goal["yaw"]) if pose else None
        feedback = [r for r in telemetry["feedback"] if r["operation_id"] == operation]
        moving = [r["epoch"] for r in feedback if r["phase"] == "moving"]
        # The first truth sample inside the unchanged leader goal tolerance
        # closes travel, mirroring runtime's target_ok boundary, not a long dwell.
        travel_end = next((s["epoch"] for s in telemetry["samples"] if moving and s["epoch"] >= min(moving)
            and math.hypot(s["robots"][0]["x"]-goal["x"], s["robots"][0]["y"]-goal["y"]) <= policy["goal_position_tolerance_m"]
            and yaw_error(s["robots"][0]["yaw"], goal["yaw"]) <= policy["goal_yaw_tolerance_rad"]), end)
        quality = _quality(telemetry["samples"], min(moving), travel_end, policy) if moving and travel_end else {"passed": False}
        native = {r: [g for g in telemetry["goals"][r] if g["operation_id"] == operation] for r in ROBOTS}
        outputs = [a.get("output", {}) for t, a in selected]
        checks = dict(
            paired_native_goals=all(len(native[r]) == 1 and native[r][0]["robot_ids"] == list(ROBOTS)
                and native[r][0]["profile_id"] == "column_0_6m" and point_matches(native[r][0]["reference_goal"], goal) for r in ROBOTS),
            paired_authorized_actions=len(selected) == 2 and {t.get("robot_id") for t, a in selected} == set(ROBOTS)
                and all(a.get("skill_name", a.get("name")) == "execute_formation" and a.get("inputs") == group["parameters"]
                    and a.get("status") == "succeeded" and a.get("dry_run") is False
                    and t.get("state", {}).get("task", {}).get("status") == "completed"
                    and any(e.get("type") == "authorization.approved" for e in t.get("events", [])) for t, a in selected),
            runtime_evaluation=len(outputs) == 2 and all(all(o.get(k) is True for k in
                ("formation_achieved", "navigation_goal_reached", "formation_process_passed", "formation_geometry_ok",
                 "runtime_stopped", "resource_release_safe")) for o in outputs),
            leader_goal=distance is not None and distance <= policy["goal_position_tolerance_m"] and angle <= policy["goal_yaw_tolerance_rad"],
            endpoint_column=bool(geometry and geometry["behind"] and geometry["distance_error"] <= policy["distance_tolerance_m"]
                and geometry["lateral"] <= policy["lateral_tolerance_m"]),
            endpoint_fresh=bool(sample and abs(sample["epoch"]-end) < .5),
            independent_process=quality["passed"],
            both_stopped_at_endpoint=bool(sample and all(p["linear"] < .02 and p["angular"] < .05 for p in sample["robots"])))
        if case.get("obstacles"):
            segment = [s for s in telemetry["samples"] if moving and min(moving) <= s["epoch"] <= end]
            deviations = [max((abs(s["robots"][i]["y"]+.5) for s in segment), default=0) for i in range(2)]
            clearance = min((math.hypot(p["x"]+1.2, p["y"]+.5)-.15-.16 for s in segment for p in s["robots"]), default=-1)
            checks["both_avoidance_active"] = all(any(r["robot_id"] == identity and r["avoidance"] for r in feedback) for identity in ROBOTS)
            checks["both_bypass_obstacle"] = all(d > .25 for d in deviations) and clearance > .035 and bool(pose) and sample["robots"][1]["x"] > -.5
        row = dict(operation_id=operation, goal=goal, checks=checks, quality=quality, endpoint=sample,
            position_error_m=distance, yaw_error_rad=angle, geometry=geometry,
            runtime_outputs=outputs, action_ids=[a.get("action_id") for t, a in selected],
            forming_seconds=min(moving)-min(r["epoch"] for r in feedback) if moving and feedback else None)
        stages.append(row)
        evidence.append(selected)
    serial = []
    for previous, following in zip(evidence, evidence[1:]):
        ends = [_epoch(t.get("state", {}).get("task", {}).get("ended_at")) for t, a in previous]
        starts = [_epoch(t.get("state", {}).get("task", {}).get("started_at")) for t, a in following]
        serial.append(bool(len(ends) == len(starts) == 2 and all(ends) and all(starts) and max(ends) <= min(starts)))
    coverage, prohibited, gaps = True, [], {}
    for identity in ROBOTS:
        records = telemetry["contacts"][identity]
        stamps = [r["epoch"] for r in records]
        gap = max((b-a for a, b in zip(stamps, stamps[1:])), default=math.inf)
        gaps[identity] = gap if math.isfinite(gap) else None
        coverage &= bool(telemetry["samples"] and len(stamps) > 1 and gap < 2
            and stamps[0] < telemetry["samples"][0]["epoch"]+.15 and stamps[-1] > telemetry["samples"][-1]["epoch"]-.15)
        prohibited.extend(s for r in records for s in r["states"] if s["classification"] != "allowed_support_contact")
    checks = dict(shared_plan_binding=True, mission_completed=current.get("status") in {"completed", "succeeded"},
        exact_action_count=len(actual) == 2*len(groups), exact_native_goal_count=all(len(telemetry["goals"][r]) == len(groups) for r in ROBOTS),
        all_stages_passed=all(all(s["checks"].values()) for s in stages), serial_operations=all(serial),
        distinct_operations=len({g["operation_id"] for g in groups}) == len(groups),
        contact_coverage=bool(coverage), no_prohibited_contacts=bool(coverage and not prohibited),
        both_final_stopped=len(final) == 2 and all(p["linear"] < .02 and p["angular"] < .05 for p in final),
        no_move_base_substitution=not telemetry["navigation_goals"])
    return dict(checks=checks, stages=stages, serial_edges=serial, contact_max_gap_seconds=gaps,
                prohibited_contact_count=len(prohibited), passed=all(checks.values()))


def prepare_arena(output, case):
    """Copy the existing arena verbatim in geometry; add read-only monitors."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    world = ET.parse(PLUGIN / "validation" / ("obstacle_arena.world" if case.get("obstacles") else "open_arena.world"))
    for i, model in enumerate(MODELS):
        monitor = ET.SubElement(world.getroot().find("world"), "plugin", name=f"curriculum_contact_{i}", filename="libfireclaw_gazebo_contact_monitor.so")
        ET.SubElement(monitor, "robot_model").text = model
        ET.SubElement(monitor, "topic").text = "/curriculum/contacts/"+str(i)
        ET.SubElement(monitor, "update_rate").text = "50"
    world.write(output / "arena.world", encoding="unicode", xml_declaration=True)
    launch = ET.parse(PLUGIN / "launch/formation_simulation.launch")
    # The original L4 benchmark has exactly two participants. The shared
    # launch also supports a third vehicle and a relative PPO include, which
    # do not belong in the temporary two-robot arena.
    for node in list(launch.getroot()):
        if node.get("ns") == "robot3" or node.get("file") == "$(dirname)/formation_ppo.launch":
            launch.getroot().remove(node)
    for arg in list(launch.getroot().findall("arg")):
        if arg.get("name") == "arena_file":
            launch.getroot().remove(arg)
        elif arg.get("name") == "fleet":
            arg.attrib.pop("default", None)
            arg.set("value", "false")
    for element in launch.iter():
        for key, value in list(element.attrib.items()):
            if "$(dirname)/../validation/$(arg arena_file)" in value:
                element.set(key, str(output / "arena.world"))
            elif "$(dirname)/../urdf/" in value:
                element.set(key, value.replace("$(dirname)/../urdf/", str(PLUGIN / "urdf")+"/"))
    follower = case.get("initial_follower")
    if follower:
        node = launch.getroot().find("group/node[@name='spawn_robot']")
        node.set("args", f"-urdf -model {MODELS[1]} -robot_namespace /robot2 -x {follower['x']} -y {follower['y']} -Y {follower['yaw']} -param robot_description")
    launch.write(output / "arena.launch", encoding="unicode", xml_declaration=True)
    return output / "arena.launch"


def run_formation(args, *, suite=None):
    suite = json.loads(CASES.read_text()) if suite is None else suite
    case = next(c for c in suite["cases"] if c["case_id"] == args.case)
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    with args.config.open("rb") as f:
        raw = tomllib.load(f)
    if raw.get("deployment", {}).get("mode") != "simulation":
        raise ValueError("evaluation_requires_explicit_simulation_config")
    upstream = deepcopy(raw["provider"])
    upstream["api_key"] = upstream.get("api_key") or os.environ.get(upstream.get("api_key_env", "FIRECLAW_PROVIDER_API_KEY"))
    if upstream["model"] != suite["model"] or not upstream.get("api_key"):
        raise ValueError("fixed_evaluation_model_and_credentials_required")
    sources = {"mission": upstream}
    for role in ("r1", "r2"):
        source = {**upstream, **raw.get("robot_agent", {}).get("provider", {})}
        source["api_key"] = source.get("api_key") or upstream["api_key"]
        if source["model"] != suite["model"]:
            raise ValueError("all_agent_layers_require_the_same_fixed_model")
        sources[role] = source
    summary = dict(status="running", case_id=args.case, repeat=args.repeat, seed=args.seed,
        started_at=now(), owner_pid=os.getpid(), suite_version=suite["suite_version"], scenario=case,
        configured_model=suite["model"], real_llm=True, real_gazebo=True, report_mode=args.report_mode,
        source_hashes={}, evaluation_revision={}, cleanup=[], real_hardware=False)
    for p in sorted((ROOT / "src").rglob("*.py")):
        summary["source_hashes"][str(p.relative_to(ROOT))] = sha256(p.read_bytes()).hexdigest()
    paths = [Path(__file__), ROOT / "tools/simulation/run_curriculum_level1.py", CASES,
        ROOT / "examples/model_catalogs/openrouter-nemotron-3.5-super-vl-free.json"]
    if case.get("fault"):
        paths.extend([ROOT / "tools/simulation/curriculum_level6.py",
            ROOT / "tests/fixtures/embodied_eval/firefighting/level6_cases.json",
            ROOT / "tools/simulation/curriculum_fixtures.py"])
    for directory in (PLUGIN, ROOT / "extensions/navigation-move-base/plugin"):
        paths.extend(p for p in directory.rglob("*") if p.is_file() and p.suffix in {".py", ".json", ".md", ".world", ".launch", ".xacro", ".action"})
    summary["evaluation_revision"] = {str(p.relative_to(ROOT)): sha256(p.read_bytes()).hexdigest() for p in sorted(set(paths))}
    save(output / "summary.json", summary)
    save(output / "case.json", case)
    processes, logs, subscribers = [], [], []
    proxy = mission = console = mission_id = fault_probe = None
    initialized = False
    telemetry = dict(samples=[], feedback=[], goals={r: [] for r in ROBOTS}, contacts={r: [] for r in ROBOTS}, navigation_goals=[],
        raw_scans={r: [] for r in ROBOTS}, clock=[])
    lock = threading.Lock()
    active = [True]
    ros_port = free_port(set())
    gazebo_port = free_port({ros_port})
    env = dict(os.environ)
    env.update(ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}", GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
        ROS_IP="127.0.0.1", ROS_HOSTNAME="127.0.0.1", ROS_HOME=str(output / "ros-home"),
        ROS_LOG_DIR=str(output / "ros-logs"), GAZEBO_LOG_PATH=str(output / "gazebo-logs"),
        GAZEBO_MODEL_DATABASE_URI="", TURTLEBOT3_MODEL="burger", PYTHONPATH=str(ROOT / "src")+":"+env.get("PYTHONPATH", ""))
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ROS_", "GAZEBO_"))})

    def start(name, command):
        log = (output / (name+".log")).open("x")
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((name, process))
        logs.append(log)
        summary["owned_processes"] = [dict(name=n, pid=p.pid) for n, p in processes]
        save(output / "summary.json", summary)
        emit("process_started", name=name, pid=process.pid, case_id=args.case)
        return process

    try:
        launch = prepare_arena(output / "fixture-assets", case)
        proxy = RecordingTransport(sources, output / "model-calls")
        command = ["bash", "-c", 'source /opt/ros/noetic/setup.bash; source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
            'source "$1/extensions/formation-abc-swarm/ros_ws/devel/setup.bash"; '
            'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${GAZEBO_PLUGIN_PATH:-}"; '
            'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3" gui:=false "seed:=$4"',
            "formation-curriculum", str(ROOT), str(ros_port), str(launch), str(args.seed)]
        start("simulation", command)
        import rospy
        import rosnode
        from gazebo_msgs.msg import ModelStates, ContactsState
        from gazebo_msgs.srv import GetModelState, GetWorldProperties
        from move_base_msgs.msg import MoveBaseActionGoal
        from sensor_msgs.msg import LaserScan
        from rosgraph_msgs.msg import Clock
        # ROS Python packages were assembled outside the Agent core already.
        sys.path.insert(0, str(PLUGIN / "ros_ws/devel/lib/python3/dist-packages"))
        sys.path.insert(0, str(PLUGIN / "ros_ws/src/abc_formation_runtime/src"))
        from abc_formation_runtime.msg import FormationActionGoal, FormationActionFeedback
        from abc_formation_runtime.protocol import Binding
        wait_until(lambda: __import__("socket").create_connection(("127.0.0.1", ros_port), timeout=.2).close() or True, 30, "private ROS master")
        wait_until(lambda: rospy.get_param("/use_sim_time", False) is True, 15, "simulation clock configuration")
        rospy.init_node("curriculum_formation_probe", anonymous=True, disable_signals=True)
        initialized = True
        wait_until(lambda: 0 < rospy.get_time() < 1_000_000, 15, "first simulation clock")
        rospy.wait_for_service("/gazebo/get_model_state", timeout=80)
        world = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
        wait_until(lambda: set(MODELS).issubset(world().model_names), 60, "two private models")

        def measured():
            values = []
            for model in MODELS:
                m = get_model(model, "world")
                if not m.success:
                    raise RuntimeError("ground_truth_unavailable")
                values.append(dict(x=m.pose.position.x, y=m.pose.position.y, yaw=yaw(m.pose.orientation),
                    linear=math.hypot(m.twist.linear.x, m.twist.linear.y), angular=abs(m.twist.angular.z)))
            return values

        def models(message):
            if not active[0] or not set(MODELS).issubset(message.name):
                return
            with lock:
                stamp = time.time()
                if telemetry["samples"] and stamp-telemetry["samples"][-1]["epoch"] < .04:
                    return
                values = []
                for name in MODELS:
                    i = message.name.index(name)
                    p, v = message.pose[i], message.twist[i]
                    values.append(dict(x=p.position.x, y=p.position.y, yaw=yaw(p.orientation), linear=math.hypot(v.linear.x, v.linear.y), angular=abs(v.angular.z)))
                telemetry["samples"].append(dict(epoch=stamp, monotonic=time.monotonic(), ros_time=rospy.get_time(), robots=values))

        def contacts(message, identity, model):
            if active[0]:
                with lock:
                    telemetry["contacts"][identity].append(dict(epoch=time.time(), stamp=message.header.stamp.to_sec(),
                        states=[dict(collision1=s.collision1_name, collision2=s.collision2_name, depths=list(s.depths),
                            classification=_classify_collision_pair(model, s.collision1_name, s.collision2_name)[0]) for s in message.states]))

        def goal(message, identity):
            m = message.goal
            p = m.reference_goal.pose
            record = dict(epoch=time.time(), goal_id=message.goal_id.id, operation_id=m.operation_id, robot_ids=list(m.robot_ids), profile_id=m.profile_id,
                reference_goal=dict(frame_id=m.reference_goal.header.frame_id, x=p.position.x, y=p.position.y, yaw=yaw(p.orientation)))
            with lock:
                telemetry["goals"][identity].append(record)

        def feedback(message, identity):
            m = message.feedback
            with lock:
                telemetry["feedback"].append(dict(epoch=time.time(), monotonic=time.monotonic(), robot_id=identity, operation_id=m.operation_id,
                    phase=m.phase, avoidance=m.obstacle_avoidance_active, formation_hold=m.formation_hold,
                    distance_error=finite_reading(abs(m.formation_distance_m-.6)), lateral=finite_reading(m.formation_lateral_error_m),
                    reason_code=m.reason_code))

        def raw_scan(message, identity):
            with lock:
                telemetry["raw_scans"][identity].append(dict(epoch=time.time(), monotonic=time.monotonic(), stamp=message.header.stamp.to_sec()))

        def clock_tick(message):
            with lock:
                stamp = time.monotonic()
                if not telemetry["clock"] or stamp-telemetry["clock"][-1]["monotonic"] >= .04:
                    telemetry["clock"].append(dict(epoch=time.time(), monotonic=stamp, stamp=message.clock.to_sec()))

        subscribers.append(rospy.Subscriber("/clock", Clock, clock_tick, queue_size=5))
        binding_raw = json.loads((PLUGIN / "config/gazebo_two_robot.json").read_text())
        if case.get("fault"):
            from tools.simulation.curriculum_level6 import FaultProbe
            fault_probe = FaultProbe(case["fault"], telemetry, lock, output)
            fault_probe.attach(rospy, LaserScan, binding_raw, subscribers)
        binding_path = output / "binding.json"
        save(binding_path, binding_raw)
        for i, identity in enumerate(ROBOTS):
            endpoint = Binding(binding_raw, identity).endpoint()+"/execute"
            subscribers.append(rospy.Subscriber(endpoint+"/goal", FormationActionGoal, lambda m, r=identity: goal(m, r), queue_size=20))
            subscribers.append(rospy.Subscriber(endpoint+"/feedback", FormationActionFeedback, lambda m, r=identity: feedback(m, r), queue_size=30))
            subscribers.append(rospy.Subscriber("/curriculum/contacts/"+str(i), ContactsState, lambda m, r=identity, b=MODELS[i]: contacts(m, r, b), queue_size=500))
            subscribers.append(rospy.Subscriber(("" if i == 0 else "/robot2")+"/scan", LaserScan, lambda m, r=identity: raw_scan(m, r), queue_size=5))
            subscribers.append(rospy.Subscriber(("" if i == 0 else "/robot2")+"/move_base/goal", MoveBaseActionGoal,
                lambda m: telemetry["navigation_goals"].append(dict(epoch=time.time(), goal_id=m.goal_id.id)), queue_size=10))
        # Establish contact coverage before the first pose sample. No Agent or
        # motion controller has started; retain every startup contact message.
        wait_until(lambda: all(len(telemetry["contacts"][r]) > 10 for r in ROBOTS), 20, "dual contact coverage")
        subscribers.append(rospy.Subscriber("/gazebo/model_states", ModelStates, models, queue_size=5))
        wait_until(lambda: len(telemetry["samples"]) > 5, 20, "truth after dual contact coverage")
        initial = measured()
        save(output / "initial-poses.json", initial)
        if any(s["classification"] != "allowed_support_contact" for records in telemetry["contacts"].values() for msg in records for s in msg["states"]):
            raise ValueError("fixture_initial_prohibited_contact")
        if case.get("obstacles"):
            obstacle = get_model("apf_obstacle", "world")
            reference = dict(obstacle=dict(x=obstacle.pose.position.x, y=obstacle.pose.position.y, radius=.15),
                direct_reference_intersects=True, unchanged_scene=True)
            if not obstacle.success or abs(obstacle.pose.position.x+1.2) > 1e-6 or abs(obstacle.pose.position.y+.5) > 1e-6:
                raise ValueError("fixture_static_obstacle_not_at_reference_route")
            save(output / "obstacle-reference.json", reference)

        from fireclaw_core.agent.robot_registry import RobotRegistryEntry
        from fireclaw_core.subagent.subagent_client import RobotSubagentClient
        client = RobotSubagentClient(timeout_seconds=15)
        profiles, entries, configs = [], [], []
        algorithm = dict(factory="abc_formation_runtime.controllers.abc_swarm:create", config={})
        plugin_configs = {}
        for i, identity in enumerate(ROBOTS):
            directory = output / identity
            directory.mkdir()
            with (ROOT / "examples/robot_profiles" / (identity+"_formation.toml")).open("rb") as handle:
                profile = tomllib.load(handle)
            port = free_port({ros_port, gazebo_port})
            profile["robot"].update(base_url=f"http://127.0.0.1:{port}", data_dir=str(directory),
                ros1_config=str(ROOT / "examples/ros1_configs" / (identity+"_move_base.yaml")))
            profile_path = directory / "profile.toml"
            profile_path.write_text(toml_text(profile))
            profiles.append(str(profile_path))
            deployment = deepcopy(raw["deployment"])
            for role, conf in deployment.get("sandbox", {}).items():
                if isinstance(conf, dict):
                    conf["workspace_root"] = str(directory / (role+"-workspace"))
            provider = proxy.provider("r"+str(i+1))
            plugin_configs = {"fireclaw.navigation.move-base": dict(enabled=True, namespace="" if i == 0 else "/robot2"),
                "fireclaw.formation.abc-swarm": dict(enabled=True, local_robot_id=identity, binding_file=str(binding_path), algorithm=algorithm)}
            config = dict(runtime=dict(root_dir=str(ROOT)), deployment=deployment, provider=provider,
                planner=deepcopy(raw.get("planner", {})), robot_agent={**deepcopy(raw.get("robot_agent", {})), "enabled": True, "planner": "llm", "provider": provider},
                robot=profile["robot"], capability_skill_chains=profile["capability_skill_chains"],
                robot_gateway=dict(host="127.0.0.1", port=port, profile_path=str(profile_path), dry_run=False,
                    memory_path=str(directory / "runs.jsonl"), event_path=str(directory / "events.jsonl"),
                    task_queue_path=str(directory / "tasks.jsonl"), runtime_state_path=str(directory / "runtime.sqlite3"),
                    embodied_memory_path=str(directory / "embodied-memory.jsonl"), embodied_runtime_mode="simulation"),
                plugins=dict(paths=[str(PLUGIN), str(ROOT / "extensions/navigation-move-base")],
                    selected=["fireclaw.formation.abc-swarm", "fireclaw.navigation.move-base"], config=plugin_configs))
            path = directory / "gateway.toml"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(toml_text(config))
            configs.append(path)
            start(identity, [sys.executable, "-m", "fireclaw_core", "robot-gateway", "--config", str(path)])
            entry = RobotRegistryEntry(robot_id=identity, base_url=profile["robot"]["base_url"], capabilities=tuple(profile["robot"]["capabilities"]))
            entries.append(entry)
            wait_until(lambda: (s if (s := client.get_state(entry)).get("robot_state", {}).get("pose") else None), 60, "robot Gateway pose")
        save(output / "initial-state.json", [client.get_state(e) for e in entries])
        before_nodes = rosnode.get_node_names()
        summary["lazy_start_verified"] = not any(n.rsplit("/", 1)[-1].startswith("formation_") for n in before_nodes)
        if not summary["lazy_start_verified"] or any("move_base" in n for n in before_nodes):
            raise ValueError("runtime_started_before_authorized_tool_execution")
        from fireclaw_core.gateway.serve import start_server
        from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
        deployment = deepcopy(raw["deployment"])
        for role, conf in deployment.get("sandbox", {}).items():
            if isinstance(conf, dict):
                conf["workspace_root"] = str(output / "mission" / (role+"-workspace"))
        provider = proxy.provider("mission")
        plugin_configs["fireclaw.formation.abc-swarm"]["local_robot_id"] = ROBOTS[0]
        mission = start_server(host="127.0.0.1", port=0, data_dir=output / "mission", planner_type="llm",
            planner_max_output_tokens=raw.get("planner", {}).get("max_output_tokens", 3072),
            plugin_paths=(str(PLUGIN), str(ROOT / "extensions/navigation-move-base")), plugin_configs=plugin_configs,
            provider_base_url=provider["base_url"], provider_api_key=provider["api_key"],
            provider_timeout_seconds=provider["timeout_seconds"], provider_thinking=provider.get("thinking"),
            model=provider["model"], model_catalog_path=provider.get("catalog"), llm_trace_path=str(output / "mission/llm-trace.jsonl"),
            robot_profiles=tuple(profiles), embodied_runtime_mode="simulation", deployment_config=deployment,
            active_profile_path=configs[0], mission_planning_timeout_seconds=raw.get("mission", {}).get("planning_timeout_seconds", 180))
        configure_report_mode(mission.mission_agent, args.report_mode)
        console = MissionGatewayClient(mission.base_url, timeout=220)
        save(output / "readiness.json", console.get_readiness())
        summary["input_at"] = now()
        started = time.monotonic()
        stream, preview = [], None
        emit("case_input", case_id=args.case, command=case["command"], seed=args.seed, repeat=args.repeat)
        for event in console.stream_preview_mission(case["command"]):
            stream.append(event)
            if event.get("event_type") == "planning.result":
                preview = event["payload"]
                break
        save(output / "planning-stream.json", stream)
        save(output / "preview.json", preview)
        summary["input_to_preview_seconds"] = time.monotonic()-started
        if not preview or not bind_formations(preview.get("plan", {}), case):
            summary.update(planning_failure(output, proxy.records))
            raise ValueError("formation_plan_contract_not_satisfied")
        accepted = console.confirm_plan(preview, operator_confirmed=True)
        save(output / "confirmation.json", accepted)
        if accepted.get("status") != "accepted":
            raise ValueError("sealed_plan_confirmation_not_accepted")
        mission_id = accepted["mission_id"]
        summary["mission_id"] = mission_id
        save(output / "summary.json", summary)
        emit("mission_accepted", case_id=args.case, mission_id=mission_id)
        deadline = time.monotonic()+max(360, 220*len(case["goals"]))
        while time.monotonic() < deadline:
            current = console.get_mission_run_status(mission_id)
            if fault_probe and not current.get("terminal"):
                def authorized_traces():
                    trace = mission.mission_agent.mission_registry.mission_trace(mission_id)
                    return [client.get_task_trace(next(e for e in entries if e.robot_id == task["robot_id"]), task["task_id"])
                        for task in trace.get("subtasks", []) if task.get("task_id")]
                fault_probe.maybe_trigger(current, authorized_traces,
                    lambda: console.cancel_mission(mission_id))
            if current.get("terminal"):
                break
            time.sleep(.2)
        else:
            console.cancel_mission(mission_id)
            raise TimeoutError("live_formation_trial")
        summary["input_to_terminal_seconds"] = time.monotonic()-started
        save(output / "mission-run-status.json", current)
        trace = mission.mission_agent.mission_registry.mission_trace(mission_id)
        save(output / "mission-trace.json", trace)
        task_traces = []
        for task in trace.get("subtasks", []):
            if not task.get("task_id"):
                continue
            entry = next(e for e in entries if e.robot_id == task["robot_id"])
            record = client.get_task_trace(entry, task["task_id"])
            save(output / ("task-traces/"+task["task_id"]+".json"), record)
            task_traces.append(record)
        if fault_probe:
            # Observe an actual quiet interval after terminal, including any
            # attempted automatic restart. This is not the injection trigger.
            time.sleep(2)
        if args.report_mode == "model":
            report = wait_until(lambda: (v if (v := console.get_mission_report(mission_id)).get("summary") else None), 300, "post-terminal report")
            save(output / "mission-report.json", report)
        time.sleep(.7)
        final = measured()
        save(output / "final-poses.json", final)
        final_states = [client.get_state(e) for e in entries]
        save(output / "final-state.json", final_states)
        active[0] = False
        with lock:
            snapshot = deepcopy(telemetry)
        if fault_probe:
            from tools.simulation.curriculum_level6 import grade_fault
            save(output / "fault-injection.json", fault_probe.snapshot())
            grading = grade_fault(case, preview["plan"], snapshot, task_traces, final, current,
                final_states, fault_probe.snapshot())
        else:
            grading = grade_formation(case, suite, preview["plan"], snapshot, task_traces, final, current)
        grading["checks"]["actual_fixed_model_all_agent_layers"] = all(any(r["role"] == role and r.get("http_status") == 200
            and r.get("actual_model") == suite["model"] for r in proxy.records) for role in ("mission", "r1", "r2"))
        grading["checks"]["lazy_runtime_start"] = summary["lazy_start_verified"]
        grading["passed"] = all(grading["checks"].values())
        save(output / "formation-grading.json", grading)
        summary.update(checks=grading["checks"], status="passed" if grading["passed"] else "failed", final_poses=final)
        emit("case_result", case_id=args.case, repeat=args.repeat, status=summary["status"], checks=summary["checks"])
    except BaseException as exc:
        summary.update(status="failed", error_type=type(exc).__name__, error=str(exc)[:600])
        summary.setdefault("failure_layer", "test_setup" if proxy is None or not proxy.records else "requires_trace_review")
        (output / "failure.txt").write_text(traceback.format_exc())
        emit("case_error", case_id=args.case, error_type=type(exc).__name__, error=str(exc)[:250])
        if console and mission_id:
            try:
                save(output / "cancel-on-error.json", console.cancel_mission(mission_id))
            except Exception:
                pass
        raise
    finally:
        active[0] = False
        with lock:
            snapshot = deepcopy(telemetry)
        cleanup_trial(output, snapshot, summary, mission, subscribers, initialized, processes, logs, proxy)
    return 0 if summary["status"] == "passed" else 2
