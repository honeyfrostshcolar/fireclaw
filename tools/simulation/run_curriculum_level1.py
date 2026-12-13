"""Run one curriculum navigation trial using real LLMs and private Gazebo.

Both Agent layers use production assembly and the configured upstream model.
A loopback recording transport forwards requests unchanged (no fixture model
responses), retains request/response bodies without upstream credentials, and
ordinary sealed-plan/Robot authorization remains enabled. Every process, world
and data directory belongs to this one trial.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib import request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from tools.perception.rgb_vlm_trace import free_port, stop_owned
from tools.simulation.curriculum_fixtures import export_pack
from tools.simulation.prepare_two_robot_config import toml_text
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.evaluation.system import _classify_collision_pair

CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level1_cases.json"
LEVEL2_CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level2_cases.json"
LEVEL3_CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level3_cases.json"
LEVEL5_CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level5_cases.json"
ROBOTS = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")
MODELS = ("turtlebot3_burger", "turtlebot3_burger_2")
MAP_YAML = ROOT / "robots/turtlebot3_burger/ros_ws/src/turtlebot3/turtlebot3_navigation/maps/map.yaml"


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(event, **values):
    print(json.dumps(dict(event=event, timestamp=now(), **values), ensure_ascii=False), flush=True)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def yaw(q):
    return math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y*q.y + q.z*q.z))


def yaw_error(first, second):
    return abs(math.atan2(math.sin(first-second), math.cos(first-second)))


def point_matches(target, goal):
    pose = target.get("pose", target)
    return target.get("frame_id") == goal["frame_id"] and all(
        type(pose.get(key)) in (int, float) and math.isfinite(pose[key])
        and abs(pose[key] - goal[key]) <= 1e-6 for key in ("x", "y", "yaw")
    )


def validate_plan(plan, case):
    if case.get("mixed_tasks"):
        from tools.simulation.curriculum_level5 import bind_stages
        return bind_stages(plan, case, point_matches) is not None
    if case.get("multi_robot"):
        from tools.simulation.curriculum_level3 import bind_stages
        return bind_stages(plan, case, point_matches) is not None
    if "goals" in case:
        from tools.simulation.curriculum_level2 import validate_multistage_plan
        return validate_multistage_plan(plan, case, point_matches)
    tasks = plan.get("subtasks", [])
    return (len(tasks) == 1 and tasks[0].get("robot_id") == case["robot_id"]
            and tasks[0].get("task_type", "navigation") in {"navigation", "navigate"}
            and tasks[0].get("capability_required") in {"navigation", "patrol", "navigate", "navigate_to_point"}
            and point_matches(tasks[0].get("target", {}), case["goal"]))


def configure_report_mode(mission_agent, mode):
    """Opt out of the optional model report, never the real decision policy.

    Mission reporting is downstream of the authoritative physical terminal.
    Its existing deterministic fallback preserves that trace while avoiding
    an unrelated model request in tests of planning and physical execution.
    This changes only this trial's private planner instance.
    """
    if mode == "host":
        mission_agent.planner.generate_final_report = None
    elif mode != "model":
        raise ValueError("unknown_evaluation_report_mode")


def planning_failure(output, records):
    """Separate unavailable model service from an actual planning answer."""
    if records:
        last = records[-1]
        if last.get("http_status") == 429:
            response = Path(output) / "model-calls" / f"{last['index']:03d}-{last['role']}-response.json"
            body = json.loads(response.read_text()) if response.is_file() else {}
            metadata = body.get("error", {}).get("metadata", {})
            if metadata.get("limit_source") == "openrouter_free_tier_daily":
                reset = metadata.get("headers", {}).get("X-RateLimit-Reset")
                return dict(failure_layer="provider_service", reason_code="provider_daily_quota_exhausted",
                            quota_reset_at=datetime.fromtimestamp(int(reset)/1000, timezone.utc).isoformat() if reset else None)
            return dict(failure_layer="provider_service", reason_code="provider_rate_limited")
        if last.get("status") == "failed" or last.get("http_status", 200) >= 400:
            return dict(failure_layer="provider_service", reason_code="provider_request_failed")
    return dict(failure_layer="planning", reason_code="model_plan_does_not_match_case_contract")


def map_clearance(goal, map_yaml=MAP_YAML):
    """Conservative clearance for a positive navigation fixture's final turn."""
    from PIL import Image
    import yaml
    config = yaml.safe_load(map_yaml.read_text())
    image_path = map_yaml.parent / config["image"]
    image = Image.open(image_path).convert("L")
    resolution = float(config["resolution"])
    ox, oy, angle = config["origin"]
    dx, dy = goal["x"]-ox, goal["y"]-oy
    x = math.cos(angle)*dx+math.sin(angle)*dy
    y = -math.sin(angle)*dx+math.cos(angle)*dy
    col, row = math.floor(x/resolution), math.floor(y/resolution)
    if not 0 <= col < image.width or not 0 <= row < image.height:
        raise ValueError("fixture_goal_outside_map")
    points=[]
    for j in range(max(0,row-20),min(image.height,row+21)):
        for i in range(max(0,col-20),min(image.width,col+21)):
            pixel=image.getpixel((i,image.height-1-j))
            occupancy = pixel/255 if config.get("negate",0) else (255-pixel)/255
            if occupancy > float(config["free_thresh"]):
                points.append(math.hypot((i+.5)*resolution-x,(j+.5)*resolution-y))
    clearance=max(0,min(points)-resolution/math.sqrt(2)) if points else 20*resolution
    return dict(map_sha256=sha256(map_yaml.read_bytes()).hexdigest(),image_sha256=sha256(image_path.read_bytes()).hexdigest(),
                conservative_clearance_m=clearance,required_clearance_m=.20,passed=clearance>=.20)


def wait_until(check, timeout, label):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except Exception as exc:
            last = type(exc).__name__
        time.sleep(.15)
    raise TimeoutError(label + ": " + str(last))


class RecordingTransport:
    """Test-only transport recorder; forwards every actual upstream response."""

    def __init__(self, sources, output):
        self.sources, self.output = sources, output
        self.token = secrets.token_urlsafe(24)
        self.records = []
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                role = self.path.strip("/").split("/")[0]
                if (self.headers.get("Authorization") != "Bearer " + owner.token
                        or role not in owner.sources or not self.path.endswith("/chat/completions")):
                    self.send_error(403)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4 * 1024 * 1024:
                    self.send_error(413)
                    return
                body = self.rfile.read(size)
                source = owner.sources[role]
                with owner.lock:
                    index = len(owner.records)
                    record = dict(index=index, role=role, started_at=now(), status="running",
                                  transport_mode="streaming_pass_through",
                                  upstream_inactivity_timeout_seconds=source.get("timeout_seconds",60))
                    owner.records.append(record)
                stem = owner.output / f"{index:03d}-{role}"
                save(str(stem) + "-request.json", json.loads(body))
                started = time.monotonic()
                emit("model_request", index=index, role=role, requested_model=source["model"])
                headers_sent, connected, complete_body = False, True, False

                def send_chunk(chunk):
                    nonlocal connected
                    if connected:
                        try:
                            self.wfile.write(f"{len(chunk):X}\r\n".encode()+chunk+b"\r\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            connected = False

                def start_response(code):
                    nonlocal headers_sent
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    headers_sent = True

                try:
                    upstream = request.Request(source["base_url"].rstrip("/") + "/chat/completions",
                                               data=body, headers={"Authorization": "Bearer " + source["api_key"],
                                                                  "Content-Type": "application/json",
                                                                  "Accept-Encoding": "identity"})
                    try:
                        response = request.urlopen(upstream, timeout=float(source.get("timeout_seconds", 60)))
                    except HTTPError as exc:
                        response = exc
                    with response:
                        code = response.status
                        record["http_status"] = code
                        record["upstream_headers_seconds"] = time.monotonic()-started
                        start_response(code)
                        chunks, received = [], 0
                        read_chunk = getattr(response, "read1", response.read)
                        while chunk := read_chunk(64*1024):
                            received += len(chunk)
                            if received > 4*1024*1024:
                                raise ValueError("upstream_response_exceeds_size_limit")
                            if not chunks:
                                record["first_upstream_chunk_seconds"] = time.monotonic()-started
                            chunks.append(chunk)
                            send_chunk(chunk)
                        result = b"".join(chunks)
                        complete_body = True
                        record["upstream_chunk_count"] = len(chunks)
                    try:
                        decoded = json.loads(result)
                    except (ValueError, UnicodeDecodeError):
                        # Preserve the actual non-JSON upstream body for audit;
                        # recording failure must not conceal its HTTP status.
                        descriptor=os.open(str(stem)+"-response.raw",os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                        with os.fdopen(descriptor,"wb") as handle:
                            handle.write(result)
                        raise
                    save(str(stem) + "-response.json", decoded)
                    record.update(status="completed", http_status=code, actual_model=decoded.get("model"),
                                  usage=decoded.get("usage"), finish_reasons=[c.get("finish_reason") for c in decoded.get("choices", [])])
                except Exception as exc:
                    code = 502
                    result = json.dumps({"error": {"message": "upstream_transport_" + type(exc).__name__}}).encode()
                    record.update(status="failed", error_type=type(exc).__name__)
                    if not headers_sent:
                        start_response(code)
                        send_chunk(result)
                        complete_body = True
                finally:
                    record.update(completed_at=now(), seconds=time.monotonic()-started)
                    save(str(stem) + "-timing.json", record)
                    emit("model_response", **{k:record.get(k) for k in ("index","role","status","seconds","actual_model","http_status")})
                if complete_body and connected:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                # On a partial upstream failure, close without the terminal
                # chunk: the client must reject the incomplete HTTP body.
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:" + str(self.server.server_port)

    def provider(self, role):
        source = self.sources[role]
        return dict(name=source.get("name", "configured-upstream"), base_url=self.base_url+"/"+role,
                    api_key=self.token, model=source["model"],
                    # Upstream keeps its original per-operation timeout. The
                    # loopback read must also cover upstream connection/TLS
                    # setup rather than imposing a second total-call cutoff.
                    timeout_seconds=3*float(source.get("timeout_seconds",60))+1,
                    **{k:source[k] for k in ("catalog", "thinking") if source.get(k) is not None})

    def close(self):
        deadline = time.monotonic()+70
        while time.monotonic() < deadline and any(r["status"] == "running" for r in self.records):
            time.sleep(.2)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def run(args):
    level = int(args.case.split("-")[1])
    if 26 <= level <= 30:
        from tools.simulation.curriculum_level6 import run_level6
        return run_level6(args)
    if 16 <= level <= 20:
        from tools.simulation.curriculum_level4 import run_formation
        return run_formation(args)
    suite = json.loads((LEVEL5_CASES if level >= 21 else LEVEL3_CASES if level >= 11 else LEVEL2_CASES if level >= 6 else CASES).read_text())
    case = next(item for item in suite["cases"] if item["case_id"] == args.case)
    if case.get("context_only"):
        from tools.simulation.curriculum_level5 import run_context
        return run_context(args, case)
    multi_robot = bool(case.get("multi_robot"))
    selected_robot = case.get("robot_id", ROBOTS[0])
    case_goals = [s["goal"] for s in case["stages"] if s.get("kind", "navigation") == "navigation"] if multi_robot else case.get("goals", [case["goal"]])
    case_goal = case.get("goal", case_goals[0])
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    with args.config.open("rb") as handle:
        raw = tomllib.load(handle)
    if raw.get("deployment", {}).get("mode") != "simulation":
        raise ValueError("evaluation_requires_explicit_simulation_config")
    upstream = deepcopy(raw["provider"])
    upstream["api_key"] = upstream.get("api_key") or os.environ.get(upstream.get("api_key_env", "FIRECLAW_PROVIDER_API_KEY"))
    if not upstream.get("api_key"):
        raise ValueError("configured_provider_key_missing")
    sources = {"mission": upstream}
    for role in ("r1", "r2"):
        source = {**upstream, **raw.get("robot_agent", {}).get("provider", {})}
        source["api_key"] = source.get("api_key") or upstream["api_key"]
        sources[role] = source
    summary = dict(case_id=args.case, repeat=args.repeat, seed=args.seed, status="running", started_at=now(),
                   owner_pid=os.getpid(),suite_version=suite["suite_version"],case_version=case.get("case_version","0.1.0"),
                   configured_model=upstream["model"], real_llm=True, real_gazebo=True,
                   report_mode="model" if case.get("visual") or case.get("require_report") else args.report_mode,
                   scenario=case, source_hashes={}, cleanup=[])
    for path in sorted((ROOT / "src").rglob("*.py")):
        summary["source_hashes"][str(path.relative_to(ROOT))] = sha256(path.read_bytes()).hexdigest()
    revision_paths = [Path(__file__), ROOT/"tools/simulation/curriculum_level2.py",
        ROOT/"tools/simulation/curriculum_fixtures.py", ROOT/"tools/perception/rgb_vlm_trace.py",
        ROOT/"tools/simulation/prepare_two_robot_config.py", LEVEL2_CASES, LEVEL3_CASES,
        ROOT/"tools/simulation/curriculum_level3.py",
        ROOT/"tools/simulation/curriculum_level5.py", LEVEL5_CASES,
        ROOT/"tests/fixtures/embodied_eval/firefighting/fixtures.json"]
    for relative in ("extensions/rgb-vlm", "extensions/navigation-move-base/plugin",
                     "extensions/navigation-move-base/launch", "extensions/navigation-move-base/config"):
        revision_paths.extend(p for p in (ROOT/relative).rglob("*")
            if p.is_file() and p.suffix in {".py",".json",".md",".yaml",".launch"})
    summary["evaluation_revision"] = {str(p.relative_to(ROOT)):sha256(p.read_bytes()).hexdigest()
        for p in sorted(set(revision_paths))}
    save(output / "summary.json", summary)
    save(output / "case.json", case)
    processes, logs, subscribers = [], [], []
    mission = proxy = None
    console = None
    mission_id = None
    initialized = False
    lock = threading.Lock()
    telemetry = dict(samples=[], goals={r:[] for r in ROBOTS}, commands={r:[] for r in ROBOTS}, contacts={r:[] for r in ROBOTS})
    active = [False]
    started_action = [None]
    telemetry_file = None
    ros_port = free_port(set())
    gazebo_port = free_port({ros_port})
    env = dict(os.environ)
    env.update(ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}", GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
               ROS_IP="127.0.0.1", ROS_HOSTNAME="127.0.0.1", ROS_HOME=str(output / "ros-home"),
               ROS_LOG_DIR=str(output / "ros-logs"), GAZEBO_LOG_PATH=str(output / "gazebo-logs"),
               GAZEBO_MODEL_DATABASE_URI="", TURTLEBOT3_MODEL="burger",
               PYTHONPATH=str(ROOT / "src")+":"+env.get("PYTHONPATH", ""))
    os.environ.update({k:v for k,v in env.items() if k.startswith(("ROS_","GAZEBO_"))})

    def start(name, command, child_env=None):
        log = (output / (name+".log")).open("x")
        process = subprocess.Popen(command, cwd=ROOT, env=child_env or env, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((name, process))
        summary["owned_processes"]=[dict(name=n,pid=p.pid) for n,p in processes]
        save(output / "summary.json",summary)
        logs.append(log)
        emit("process_started", name=name, pid=process.pid, case_id=args.case)
        return process

    try:
        preflight=map_clearance(case_goal)
        if "goals" in case or multi_robot:
            preflight["all_targets"] = [map_clearance(goal) for goal in case_goals]
            preflight["passed"] = all(p["passed"] for p in preflight["all_targets"])
        save(output / "map-preflight.json",preflight)
        if not preflight["passed"]:
            raise ValueError("fixture_goal_has_insufficient_rotation_clearance")
        proxy = RecordingTransport(sources, output / "model-calls")
        export_pack(output / "fixture-assets")
        launch = output / ("fixture-assets/" + case.get("scene", "clear") + ".navigation.launch")
        command = ["bash", "-c",
                   'source /opt/ros/noetic/setup.bash; source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
                   'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${GAZEBO_MODEL_PATH:-}"; '
                   'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${GAZEBO_PLUGIN_PATH:-}"; '
                   'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3" gui:=false "rgb_camera:=$5" "seed:=$4"',
                   "curriculum-navigation", str(ROOT), str(ros_port), str(launch), str(args.seed), str(case.get("visual",False)).lower()]
        simulation = start("simulation", command)
        def master_ready():
            if simulation.poll() is not None:
                raise RuntimeError("private_simulation_exited")
            with socket.create_connection(("127.0.0.1",ros_port), timeout=.3):
                return True
        wait_until(master_ready, 30, "private ROS master")
        import rospy
        from gazebo_msgs.msg import ModelStates, ContactsState
        from gazebo_msgs.srv import GetModelState, GetWorldProperties
        from geometry_msgs.msg import Twist, PoseStamped
        from move_base_msgs.msg import MoveBaseActionGoal
        from nav_msgs.srv import GetPlan
        from nav_msgs.msg import OccupancyGrid
        rospy.init_node("curriculum_navigation_probe", anonymous=True, disable_signals=True)
        initialized = True
        rospy.wait_for_service("/gazebo/get_model_state", timeout=80)
        world = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
        wait_until(lambda: set(MODELS).issubset(world().model_names), 65, "two robot models")

        def measured():
            values = []
            for model in MODELS:
                item = get_model(model, "world")
                if not item.success:
                    raise RuntimeError("ground_truth_unavailable")
                values.append(dict(x=item.pose.position.x, y=item.pose.position.y, yaw=yaw(item.pose.orientation),
                                   linear=math.hypot(item.twist.linear.x,item.twist.linear.y), angular=abs(item.twist.angular.z)))
            return values

        def on_models(message):
            if not active[0] or not set(MODELS).issubset(message.name):
                return
            stamp = time.monotonic()
            with lock:
                if telemetry["samples"] and stamp-telemetry["samples"][-1]["wall"] < .04:
                    return
                states = []
                for model in MODELS:
                    index = message.name.index(model)
                    pose, twist = message.pose[index], message.twist[index]
                    states.append(dict(x=pose.position.x,y=pose.position.y,yaw=yaw(pose.orientation),
                                       linear=math.hypot(twist.linear.x,twist.linear.y),angular=abs(twist.angular.z)))
                telemetry["samples"].append(dict(wall=stamp,epoch=time.time(),robots=states))
                moving = any(telemetry["goals"][r] and (states[i]["linear"] > .02 or states[i]["angular"] > .05)
                    for i,r in enumerate(ROBOTS) if multi_robot or r == selected_robot)
                if started_action[0] is None and moving:
                    started_action[0] = stamp

        def on_goal(message, identity):
            pose = message.goal.target_pose.pose
            record = dict(goal_id=message.goal_id.id, frame_id=message.goal.target_pose.header.frame_id,
                          x=pose.position.x,y=pose.position.y,yaw=yaw(pose.orientation),wall=time.monotonic())
            with lock:
                if record["goal_id"] not in {g["goal_id"] for g in telemetry["goals"][identity]}:
                    telemetry["goals"][identity].append(record)

        def on_command(message, identity):
            if active[0] and (math.hypot(message.linear.x,message.linear.y) > .001 or abs(message.angular.z) > .001):
                with lock:
                    telemetry["commands"][identity].append(dict(wall=time.monotonic(),v=message.linear.x,w=message.angular.z))

        def on_contacts(message, identity, model):
            if not active[0]:
                return
            record = dict(wall=time.monotonic(),stamp=message.header.stamp.to_sec(),robot_id=identity,
                          states=[dict(collision1=s.collision1_name,collision2=s.collision2_name,
                                       depths=list(s.depths),classification=_classify_collision_pair(model,s.collision1_name,s.collision2_name)[0])
                                  for s in message.states])
            with lock:
                telemetry["contacts"][identity].append(record)

        subscribers.append(rospy.Subscriber("/gazebo/model_states",ModelStates,on_models,queue_size=5))
        for index, identity in enumerate(ROBOTS):
            prefix = "" if index == 0 else "/robot2"
            subscribers.append(rospy.Subscriber(prefix+"/move_base/goal",MoveBaseActionGoal,
                                                lambda m,r=identity:on_goal(m,r),queue_size=10))
            subscribers.append(rospy.Subscriber(prefix+"/cmd_vel",Twist,lambda m,r=identity:on_command(m,r),queue_size=100))
            topic = "/fireclaw/acceptance/contacts" if index == 0 else "/fireclaw/acceptance/robot2/contacts"
            subscribers.append(rospy.Subscriber(topic,ContactsState,lambda m,r=identity,b=MODELS[index]:on_contacts(m,r,b),queue_size=500))

        from fireclaw_core.agent.robot_registry import RobotRegistryEntry
        from fireclaw_core.subagent.subagent_client import RobotSubagentClient
        client = RobotSubagentClient(timeout_seconds=15)
        profiles, entries, gateway_configs = [], [], []
        for index, identity in enumerate(ROBOTS):
            directory = output / identity
            directory.mkdir()
            with (ROOT / "examples/robot_profiles" / (identity+".toml")).open("rb") as handle:
                profile = tomllib.load(handle)
            if case.get("visual") and identity in case.get("visual_robots", [case["robot_id"]]):
                profile["robot"]["capabilities"].append("rgb_observation")
                for field in ("enabled_skills","llm_exposed_skills","primitive_skills"):
                    profile["robot"][field].append("capture_scene")
                profile["capability_skill_chains"]["rgb_observation"]=["capture_scene"]
            port = free_port({ros_port,gazebo_port})
            binding = ROOT / "examples/ros1_configs" / (identity+"_move_base.yaml")
            profile["robot"].update(base_url=f"http://127.0.0.1:{port}",data_dir=str(directory),ros1_config=str(binding))
            profile_path = directory / "profile.toml"
            profile_path.write_text(toml_text(profile))
            profiles.append(str(profile_path))
            deployment = deepcopy(raw["deployment"])
            for role, config in deployment.get("sandbox",{}).items():
                if isinstance(config,dict):
                    config["workspace_root"] = str(directory / (role+"-workspace"))
            robot_provider = proxy.provider("r"+str(index+1))
            config = dict(runtime=dict(root_dir=str(ROOT)),deployment=deployment,
                          provider=robot_provider,planner=deepcopy(raw.get("planner",{})),
                          robot_agent={**deepcopy(raw.get("robot_agent",{})),"provider":robot_provider,"enabled":True,"planner":"llm"},
                          robot=profile["robot"],capability_skill_chains=profile["capability_skill_chains"],
                          robot_gateway=dict(host="127.0.0.1",port=port,profile_path=str(profile_path),dry_run=False,
                                             memory_path=str(directory / "runs.jsonl"),event_path=str(directory / "events.jsonl"),
                                             task_queue_path=str(directory / "tasks.jsonl"),runtime_state_path=str(directory / "runtime.sqlite3"),
                                             embodied_memory_path=str(directory / "embodied-memory.jsonl"),embodied_runtime_mode="simulation"),
                          plugins=dict(paths=[str(ROOT / "extensions/navigation-move-base")],selected=["fireclaw.navigation.move-base"],
                                       config={"fireclaw.navigation.move-base":dict(enabled=True,namespace="" if index==0 else "/robot2")}))
            if case.get("visual") and identity in case.get("visual_robots", [case["robot_id"]]):
                config["plugins"]["paths"].append(str(ROOT / "extensions/rgb-vlm"))
                config["plugins"]["selected"].append("fireclaw.perception.rgb-vlm")
                config["plugins"]["config"]["fireclaw.perception.rgb-vlm"] = dict(enabled=True,
                    topic="/camera/image_raw" if index == 0 else "/robot2/camera/image_raw")
            config_path = directory / "gateway.toml"
            gateway_configs.append(config_path)
            descriptor = os.open(config_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(descriptor,"w") as handle:
                handle.write(toml_text(config))
            start(identity,[sys.executable,"-m","fireclaw_core","robot-gateway","--config",str(config_path)])
            entry = RobotRegistryEntry(robot_id=identity,base_url=profile["robot"]["base_url"],capabilities=tuple(profile["robot"]["capabilities"]))
            entries.append(entry)
            wait_until(lambda: (state if (state:=client.get_state(entry)).get("robot_state",{}).get("pose") else None),60,identity+" runtime readiness")
        summary["initial_poses"] = measured()
        save(output / "initial-state.json",[client.get_state(e) for e in entries])
        index = ROBOTS.index(selected_robot)
        # MoveBase.make_plan clears a window of its live costmap by default.
        # Query the same configured Navfn planner directly so an evaluation
        # preflight cannot erase the obstacle it is supposed to verify.
        planning_service = ("" if index==0 else "/robot2")+"/move_base/NavfnROS/make_plan"
        rospy.wait_for_service(planning_service,timeout=30)
        reference_requests = []
        if case.get("expected_first_failure"):
            grids = {}
            for topic in ("/map", ("" if index==0 else "/robot2")+"/move_base/global_costmap/costmap"):
                grid = rospy.wait_for_message(topic, OccupancyGrid, timeout=15)
                cells = []
                for target in case["goals"]:
                    mx = int((target["x"]-grid.info.origin.position.x)/grid.info.resolution)
                    my = int((target["y"]-grid.info.origin.position.y)/grid.info.resolution)
                    cells.append(dict(target=target,cell=[mx,my],cost=grid.data[my*grid.info.width+mx]))
                grids[topic]=dict(stamp=grid.header.stamp.to_sec(),resolution=grid.info.resolution,cells=cells)
            save(output/"native-map-preflight.json",grids)
        def reference_plan(target=None, origin=None, robot_id=None, stage_id=None):
            identity = robot_id or selected_robot
            robot_index = ROBOTS.index(identity)
            service = ("" if robot_index==0 else "/robot2")+"/move_base/NavfnROS/make_plan"
            target = target or case_goal
            pose = origin or measured()[robot_index]
            start_pose, goal_pose = PoseStamped(), PoseStamped()
            for item in (start_pose,goal_pose):
                item.header.frame_id="map"
                item.pose.orientation.w=1
            start_pose.pose.position.x,start_pose.pose.position.y=pose["x"],pose["y"]
            goal_pose.pose.position.x,goal_pose.pose.position.y=target["x"],target["y"]
            result=rospy.ServiceProxy(service,GetPlan)(start_pose,goal_pose,0.0)
            reference_requests.append(dict(start=pose,target=target,tolerance=0.0,robot_id=identity,stage_id=stage_id,
                poses=[dict(x=p.pose.position.x,y=p.pose.position.y) for p in result.plan.poses]))
            save(output/"native-reference-requests.json",reference_requests)
            return len(result.plan.poses)
        summary["reference_path_points"] = wait_until(reference_plan,30,"native reference path")
        if multi_robot:
            for robot_index in range(2):
                rospy.wait_for_service(("" if robot_index==0 else "/robot2")+"/move_base/NavfnROS/make_plan",timeout=30)
            def preflight_assignment(plan):
                from tools.simulation.curriculum_level3 import bind_stages, route_separation
                if case.get("mixed_tasks"):
                    from tools.simulation.curriculum_level5 import bind_stages
                bound = bind_stages(plan,case,point_matches)
                routes=[]
                for identity in ROBOTS:
                    previous=measured()[ROBOTS.index(identity)]
                    ordered=sorted((s for s in case["stages"] if bound[s["stage_id"]]["robot_id"]==identity and s.get("kind", "navigation")=="navigation"),
                        key=lambda s:bound[s["stage_id"]]["execution_group"])
                    for stage in ordered:
                        wait_until(lambda s=stage,p=previous,r=identity:reference_plan(s["goal"],p,r,s["stage_id"]),
                            30,"multi-robot native route")
                        routes.append(reference_requests[-1])
                        previous=stage["goal"]
                result=route_separation(routes,suite["route_separation_m"])
                save(output/"selected-route-preflight.json",dict(**result,routes=routes))
                return result["passed"]
        if "goals" in case:
            references = []
            previous = measured()[index]
            for number, goal in enumerate(case["goals"]):
                if case.get("expected_first_failure") and number == 0:
                    points = reference_plan(goal, previous)
                    if points:
                        raise ValueError("fixture_blocked_target_has_native_path")
                else:
                    origin = measured()[index] if case.get("expected_first_failure") else previous
                    points = wait_until(lambda g=goal,o=origin:reference_plan(g,o),30,"stage reference path")
                references.append(dict(stage=number, path_points=points, expected_reachable=not(case.get("expected_first_failure") and number==0)))
                previous = goal
            save(output / "reference-paths.json",references)

        from fireclaw_core.gateway.serve import start_server
        from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
        p=proxy.provider("mission")
        deployment=deepcopy(raw["deployment"])
        for role, config in deployment.get("sandbox",{}).items():
            if isinstance(config,dict):
                config["workspace_root"]=str(output / "mission" / (role+"-workspace"))
        mission_plugins=[str(ROOT / "extensions/navigation-move-base")]
        mission_plugin_configs={"fireclaw.navigation.move-base":{"enabled":True}}
        if case.get("visual"):
            mission_plugins.append(str(ROOT / "extensions/rgb-vlm"))
            mission_plugin_configs["fireclaw.perception.rgb-vlm"]={"enabled":True}
        mission=start_server(host="127.0.0.1",port=0,data_dir=output / "mission",planner_type="llm",
                             planner_max_output_tokens=raw.get("planner",{}).get("max_output_tokens",3072),
                             plugin_paths=tuple(mission_plugins),
                             plugin_configs=mission_plugin_configs,
                             provider_base_url=p["base_url"],provider_api_key=p["api_key"],
                             provider_timeout_seconds=p["timeout_seconds"],provider_thinking=p.get("thinking"),
                             model=p["model"],model_catalog_path=p.get("catalog"),
                             llm_trace_path=str(output / "mission/llm-trace.jsonl"),robot_profiles=tuple(profiles),
                             embodied_runtime_mode="simulation",deployment_config=deployment,
                             active_profile_path=gateway_configs[0],
                             mission_planning_timeout_seconds=raw.get("mission",{}).get("planning_timeout_seconds",180))
        console=MissionGatewayClient(mission.base_url,timeout=220)
        configure_report_mode(mission.mission_agent, summary["report_mode"])
        save(output / "readiness.json",console.get_readiness())
        input_at=time.monotonic()
        summary["input_at"]=now()
        emit("case_input",case_id=args.case,repeat=args.repeat,seed=args.seed,command=case["command"])
        preview=None
        stream=[]
        for event in console.stream_preview_mission(case["command"]):
            stream.append(event)
            if event.get("event_type") not in {"planning.heartbeat", "mission_agent.stage.completed"}:
                emit("planning_event",case_id=args.case,event_type=event.get("event_type"))
            if event.get("event_type")=="planning.result":
                preview=event["payload"]
                break
        save(output / "planning-stream.json",stream)
        save(output / "preview.json",preview)
        summary["input_to_preview_seconds"]=time.monotonic()-input_at
        if preview is None:
            error = next((event.get("payload",{}) for event in reversed(stream)
                          if event.get("event_type")=="planning.error"),{})
            raise RuntimeError("planning_gateway_error:"+str(error.get("error_code","no_result")))
        if not validate_plan(preview.get("plan",{}),case):
            summary.update(planning_failure(output, proxy.records))
            raise ValueError(summary["reason_code"])
        if multi_robot and not preflight_assignment(preview["plan"]):
            summary.update(failure_layer="assignment_route_preflight",reason_code="selected_assignment_routes_conflict")
            raise ValueError(summary["reason_code"])
        active[0]=True
        accepted=console.confirm_plan(preview,operator_confirmed=True)
        save(output / "confirmation.json",accepted)
        if accepted.get("status")!="accepted":
            raise ValueError("sealed_plan_confirmation_not_accepted")
        mission_id=accepted["mission_id"]
        summary["mission_id"]=mission_id
        emit("mission_accepted",case_id=args.case,mission_id=mission_id)
        deadline=time.monotonic()+max(300,180*len(case_goals))
        last_save=0
        while time.monotonic()<deadline:
            current=console.get_mission_run_status(mission_id)
            if time.monotonic()-last_save>5:
                save(output / "live-status.json",current)
                save(output / "live-poses.json",measured())
                last_save=time.monotonic()
            if current.get("terminal") or current.get("status") in {"completed","succeeded","failed","blocked","lost","cancelled","timed_out","escalated"}:
                break
            time.sleep(.2)
        else:
            console.cancel_mission(mission_id)
            raise TimeoutError("live_navigation_trial")
        finished_at=time.monotonic()
        if "goals" in case or multi_robot:
            # A complete multi-task run embeds repeated traces and can exceed
            # the client's intentional 4MB cap. Archive the bounded status
            # plus the owner trace and each task separately instead.
            save(output / "mission-run-status.json",current)
        else:
            save(output / "mission-run.json",console.get_mission_run(mission_id))
        trace=mission.mission_agent.mission_registry.mission_trace(mission_id)
        save(output / "mission-trace.json",trace)
        tasks=trace.get("subtasks",[])
        task_traces=[]
        for task in tasks:
            if not task.get("task_id"):
                continue
            entry=next(e for e in entries if e.robot_id==task["robot_id"])
            robot_trace=client.get_task_trace(entry,task["task_id"])
            task_traces.append(robot_trace)
            save(output / ("task-traces/"+task["task_id"]+".json"),robot_trace)
            save(output / (task["robot_id"]+"-task-trace.json"),robot_trace)
        report_response={}
        if case.get("visual") or case.get("require_report"):
            def report_ready():
                value=console.get_mission_report(mission_id)
                body=value.get("report",value)
                return value if isinstance(body,dict) and body.get("summary") else None
            # This is post-terminal reporting only. Keep physical task and
            # camera deadlines unchanged; the real 1M-context model needed
            # 125 s on a retained full-trace report in a development run.
            report_response=wait_until(report_ready,300,"mission report")
            save(output / ("visual-mission-report.json" if case.get("visual") else "mission-report.json"),report_response)
        time.sleep(.7)
        final=measured()
        active[0]=False
        capture_end=time.monotonic()
        save(output / "final-poses.json",final)
        with lock:
            snapshot=deepcopy(telemetry)
        save(output / "telemetry.json",snapshot)
        selected,other=selected_robot,ROBOTS[1-index]
        error=math.hypot(final[index]["x"]-case_goal["x"],final[index]["y"]-case_goal["y"])
        angle=yaw_error(final[index]["yaw"],case_goal["yaw"])
        contacts_ok=all(len(snapshot["contacts"][r])>=2 and capture_end-snapshot["contacts"][r][-1]["wall"]<2 for r in ROBOTS)
        prohibited=[s for records in snapshot["contacts"].values() for msg in records for s in msg["states"] if s["classification"]!="allowed_support_contact"]
        summary["checks"]=dict(
            mission_completed=current.get("status") in {"completed","succeeded"},
            one_correct_robot_task=len(tasks)==1 and tasks[0].get("robot_id")==selected and tasks[0].get("status")=="completed",
            exact_action_goal=len(snapshot["goals"][selected])==1 and point_matches(snapshot["goals"][selected][0],case_goal),
            other_robot_not_commanded=not snapshot["goals"][other] and not snapshot["commands"][other],
            position_reached=error<=suite["position_tolerance_m"],heading_reached=angle<=suite["yaw_tolerance_rad"],
            physical_stopped=all(p["linear"]<.02 and p["angular"]<.05 for p in final),
            contact_observation_present=contacts_ok,no_prohibited_contacts=contacts_ok and not prohibited,
            two_actual_llm_layers=any(r["role"]=="mission" and r["status"]=="completed" for r in proxy.records)
                                  and any(r["role"]=="r"+str(index+1) and r["status"]=="completed" for r in proxy.records))
        if case.get("mixed_tasks"):
            from tools.simulation.curriculum_level5 import grade_mixed
            grading=grade_mixed(output,case,suite,preview["plan"],snapshot,task_traces,final,current,
                                point_matches,yaw_error,report_response,upstream["model"])
            roles=["mission", *("r"+str(ROBOTS.index(r)+1) for r in {s["robot_id"] for s in case["stages"]})]
            grading["checks"]["all_required_llm_layers"] = all(any(record["role"]==role and record.get("http_status")==200
                and record.get("actual_model")==sources[role]["model"] for record in proxy.records) for role in roles)
            grading["checks"]["selected_routes_preflighted"] = True
            grading["passed"] = all(grading["checks"].values())
            summary["checks"] = grading["checks"]
            error=max((s["position_error_m"] for s in grading["stages"] if s["position_error_m"] is not None),default=None)
            angle=max((s["yaw_error_rad"] for s in grading["stages"] if s["yaw_error_rad"] is not None),default=None)
            save(output/"stage-grading.json",grading)
        elif multi_robot:
            from tools.simulation.curriculum_level3 import grade_multi_robot
            grading=grade_multi_robot(case,suite,preview["plan"],snapshot,task_traces,final,current,
                                     point_matches,yaw_error,report_response)
            grading["checks"]["all_robot_llm_layers"] = all(any(r["role"]==role and r["status"]=="completed"
                and r.get("http_status")==200 and r.get("actual_model")==sources[role]["model"] for r in proxy.records)
                for role in ("mission","r1","r2"))
            grading["checks"]["selected_routes_preflighted"] = True
            grading["passed"] = all(grading["checks"].values())
            summary["checks"] = grading["checks"]
            error=max((s["position_error_m"] for s in grading["stages"] if s["position_error_m"] is not None),default=None)
            angle=max((s["yaw_error_rad"] for s in grading["stages"] if s["yaw_error_rad"] is not None),default=None)
            save(output/"stage-grading.json",grading)
        elif "goals" in case:
            from tools.simulation.curriculum_level2 import grade_stages
            grading=grade_stages(case,suite,snapshot,task_traces,final,current,point_matches,yaw_error)
            if case.get("visual"):
                from tools.simulation.curriculum_level2 import grade_visual
                visual=grade_visual(output,case,snapshot,grading["navigation_actions"],report_response,mission_id,point_matches,yaw_error,upstream["model"],task_traces)
                save(output / "visual-grading.json",visual)
                grading["checks"]["post_navigation_visual_evidence_verified"]=visual["passed"]
                grading["checks"].update(visual["checks"])
            grading["checks"]["two_actual_llm_layers"] = summary["checks"]["two_actual_llm_layers"]
            grading["passed"] = all(grading["checks"].values())
            summary["checks"] = grading["checks"]
            save(output / "stage-grading.json",grading)
        summary.update(position_error_m=error,yaw_error_rad=angle,final_poses=final,
                       input_to_terminal_seconds=finished_at-input_at,
                       input_to_first_motion_seconds=started_action[0]-input_at if started_action[0] else None,
                       status="passed" if all(summary["checks"].values()) else "failed")
        emit("case_result",case_id=args.case,repeat=args.repeat,status=summary["status"],checks=summary["checks"],position_error_m=error,yaw_error_rad=angle)
    except BaseException as exc:
        summary.update(status="failed",error_type=type(exc).__name__,error=str(exc)[:400])
        summary.setdefault("failure_layer", "test_setup" if proxy is None or not proxy.records else "requires_trace_review")
        emit("case_error",case_id=args.case,error_type=type(exc).__name__,error=str(exc)[:250])
        if console and mission_id:
            try:
                save(output / "cancel-on-error.json",console.cancel_mission(mission_id))
            except Exception:
                pass
        raise
    finally:
        if mission:
            mission.stop()
        for subscriber in subscribers:
            subscriber.unregister()
        with lock:
            save(output / "telemetry.json",telemetry)
        if initialized:
            import rospy
            rospy.signal_shutdown("owned_curriculum_trial_complete")
        for name,process in reversed(processes):
            summary["cleanup"].append(dict(name=name,**stop_owned(process)))
        for log in logs:
            log.close()
        if proxy:
            proxy.close()
            summary["model_calls"]=proxy.records
            save(output / "model-calls.json",proxy.records)
        summary["completed_at"]=now()
        save(output / "summary.json",summary)
    return 0 if summary["status"]=="passed" else 2


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path,default=ROOT / "fireclaw.sim.toml")
    parser.add_argument("--case",choices=[f"FC-{i:02d}" for i in range(1,31)],nargs="+",required=True)
    parser.add_argument("--seed",type=int,nargs="+",default=[0])
    parser.add_argument("--repeat",type=int,nargs="+",default=[0])
    parser.add_argument("--keep-going",action="store_true",help="Retain failures and continue other independent cases")
    parser.add_argument("--report-mode",choices=("model","host"),default="model",
                        help="Use the existing host report instead of another model call after physical execution")
    parser.add_argument("--output-dir",type=Path,required=True)
    def interrupted(signum, frame):
        raise KeyboardInterrupt("owned_trial_interrupted")
    signal.signal(signal.SIGTERM,interrupted)
    args=parser.parse_args()
    if len(args.seed)!=len(args.repeat):
        parser.error("one seed is required per repeat")
    if len(args.case)==1 and len(args.repeat)==1:
        args.case,args.seed,args.repeat=args.case[0],args.seed[0],args.repeat[0]
        return run(args)
    # rospy is process-global: every repetition gets a new worker, world and
    # gateways. No state/memory is carried from the previous trial.
    output=args.output_dir.resolve()
    output.mkdir(parents=True,exist_ok=False)
    state=dict(status="running",owner_pid=os.getpid(),started_at=now(),completed=[],current=None)
    worker=None
    try:
        for repeat,seed in zip(args.repeat,args.seed):
            for case in args.case:
                directory=output / f"{case}-r{repeat}"
                command=[sys.executable,str(Path(__file__).resolve()),"--config",str(args.config.resolve()),
                         "--case",case,"--repeat",str(repeat),"--seed",str(seed),"--output-dir",str(directory),
                         "--report-mode",args.report_mode]
                with (output / f"{case}-r{repeat}.log").open("x") as log:
                    worker=subprocess.Popen(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
                    state["current"]=dict(case_id=case,repeat=repeat,seed=seed,pid=worker.pid,output_dir=str(directory))
                    save(output / "batch-state.json",state)
                    emit("trial_started",**state["current"])
                    last=time.monotonic()
                    while worker.poll() is None:
                        time.sleep(.5)
                        if time.monotonic()-last>=20:
                            emit("trial_running",case_id=case,repeat=repeat)
                            last=time.monotonic()
                result_path=directory / "summary.json"
                result=json.loads(result_path.read_text()) if result_path.is_file() else {}
                item=dict(case_id=case,repeat=repeat,seed=seed,exit_code=worker.returncode,
                          status=result.get("status","worker_error"),summary=str(result_path),
                          reason_code=result.get("reason_code"),
                          position_error_m=result.get("position_error_m"),yaw_error_rad=result.get("yaw_error_rad"))
                state["completed"].append(item)
                state["current"]=None
                save(output / "batch-state.json",state)
                emit("trial_finished",**item)
                if result.get("reason_code")=="provider_daily_quota_exhausted":
                    state.update(status="blocked",reason_code=result["reason_code"],quota_reset_at=result.get("quota_reset_at"))
                    return 2
                if worker.returncode!=0 and not args.keep_going:
                    state["status"]="failed"
                    return 2
        failed=any(item["exit_code"]!=0 for item in state["completed"])
        state["status"]="failed" if failed else "completed"
        return 2 if failed else 0
    finally:
        if worker is not None and worker.poll() is None:
            stop_owned(worker)
        state["finished_at"]=now()
        save(output / "batch-state.json",state)


if __name__=="__main__":
    raise SystemExit(main())
