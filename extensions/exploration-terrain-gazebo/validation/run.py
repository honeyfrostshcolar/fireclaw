"""End-to-end terrain survey through the live FireClaw Gateway in isolated Gazebo."""
import argparse
import json
import math
import os
from pathlib import Path
import time

from metrics import memory_evidence, passed, read_map, trajectory
from vision import complete_props
from simulation import LIDAR, ROOT, rooms, simulation
from plugin.session import Session, pose_of
from fireclaw_core.gateway.control import OperatorContext
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.task.task_contract import StructuredRobotTask
from fireclaw_plugin_sdk import ObservationHost

OWNER = "fireclaw.exploration.terrain-gazebo"
VISION = "fireclaw.perception.rgb-vlm"
LIDAR_ID = "fireclaw.lidar.terrain"
ROBOT = "rescue-rover"
MISSION = "training-terrain"
ORIGIN = "fireclaw_lidar_origin"
TOOL = "explore_lidar_terrain"


def gateway_for(output, session):
    adapter = output / "adapter.json"
    adapter.write_text(json.dumps({"robot_id": ROBOT, "transport": {"enabled": False}}))
    profile = output / "simulation.toml"
    profile.write_text(f"""
[robot]
id = "{ROBOT}"
adapter = "ros1"
ros1_config = "adapter.json"
data_dir = "robot"
base_url = "http://127.0.0.1:8765"
terrain = "uneven"
enabled_skills = ["{TOOL}", "save_lidar_map", "inspect_lidar_terrain", "preview_terrain_path", "capture_scene"]
primitive_skills = ["{TOOL}"]
llm_exposed_skills = ["{TOOL}"]
capabilities = ["terrain_exploration", "terrain_preview", "lidar_mapping", "terrain_observation", "rgb_observation"]
[robot.sensor_discovery]
enabled = true
[capability_skill_chains]
terrain_exploration = ["{TOOL}"]
[plugins]
selected = ["{OWNER}", "{LIDAR_ID}", "{VISION}"]
""")
    host = ObservationHost(
        ROBOT, "gazebo-fixture-vision", output / "images",
        lambda messages, limit: complete_props(rooms.fixture_vision(messages, limit)),
        lambda *args: gateway._record_plugin_observation(*args), depth_grounding_enabled=True,
    )
    gateway = FireClawGateway(GatewayConfig(
        port=0, robot_profile_path=str(profile), dry_run=False,
        memory_path=str(output / "gateway.jsonl"),
        embodied_memory_path=str(output / "embodied.jsonl"), embodied_runtime_mode="simulation",
        world_scope=WorldMemoryScope("training_bay", MISSION, output.name, ORIGIN, "simulation"),
        extension_paths=(str(LIDAR), str(ROOT.parent / "rgb-vlm"), str(ROOT)),
        plugin_configs={
            LIDAR_ID: {"enabled": True, "point_cloud_topic": "/fireclaw_lidar/registered",
                       "output_dir": str(output / "maps")},
            OWNER: {"enabled": True, "point_cloud_topic": "/fireclaw_lidar/registered"},
            VISION: {"enabled": True, "depth_grounding_enabled": True, "map_frame": ORIGIN,
                     "max_depth_iqr_m": 0.35,
                     "sample_interval_seconds": 0.18, "min_interval_seconds": 1.0,
                     "heartbeat_seconds": 1.0, "max_requests_per_minute": 60, "max_requests_per_mission": 200},
        },
    ), plugin_services={OWNER + ".session": session, "fireclaw.robot-observation.host": host})
    return gateway


class Evidence:
    def __init__(self, output):
        import rospy
        import tf2_ros
        from geometry_msgs.msg import TransformStamped
        from gazebo_msgs.msg import ModelStates
        from nav_msgs.msg import Odometry

        self.estimates = []
        self.truth = []
        self.output = output
        self.transform = tf2_ros.TransformBroadcaster()
        self.mount = tf2_ros.StaticTransformBroadcaster()
        fixed = TransformStamped()
        fixed.header.stamp = rospy.Time.now()
        fixed.header.frame_id = "terrain_lidar"
        fixed.child_frame_id = "terrain_optical"
        fixed.transform.translation.x = 0.21
        fixed.transform.translation.z = -0.115
        q = fixed.transform.rotation
        q.x, q.y, q.z, q.w = -0.5, 0.5, -0.5, 0.5
        self.mount.sendTransform(fixed)

        def odometry(msg):
            pose = msg.pose.pose
            frame = TransformStamped()
            frame.header = msg.header
            frame.child_frame_id = msg.child_frame_id
            frame.transform.translation.x = pose.position.x
            frame.transform.translation.y = pose.position.y
            frame.transform.translation.z = pose.position.z
            frame.transform.rotation = pose.orientation
            self.transform.sendTransform(frame)
            self.estimates.append([msg.header.stamp.to_sec(), *pose_of(pose)])

        def evaluate_only(msg):
            stamp = rospy.Time.now().to_sec()
            if self.truth and stamp - self.truth[-1][0] < 0.05:
                return
            if "rescue_rover" not in msg.name:
                return
            i = msg.name.index("rescue_rover")
            v = msg.twist[i]
            self.truth.append([stamp, *pose_of(msg.pose[i]), math.hypot(v.linear.x, v.linear.y),
                               abs(v.angular.z)])

        self.odom = rospy.Subscriber("/fireclaw_lidar/odometry", Odometry, odometry, queue_size=5)
        self.evaluation = rospy.Subscriber("/gazebo/model_states", ModelStates, evaluate_only, queue_size=2)

    def close(self):
        self.odom.unregister()
        self.evaluation.unregister()
        save(self.output / "trajectories.json", {"estimated": self.estimates, "actual": self.truth})


def save(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def dispatch(gateway, tool, duration, distance, cancel_after, evidence):
    operator = OperatorContext("training-operator", control_scopes={"task.submit", "task.cancel", "task.confirm"})
    task = StructuredRobotTask(
        task_id="survey", task_type="terrain_exploration", robot_id=ROBOT, mission_id=MISSION,
        command="自主探索未知训练场，保存三维地图，记录火源、伤员和消防栓。", risk_level="medium",
        required_skills=[tool], target={"parameters": {"distance_m": distance, "duration_seconds": duration}},
    )
    accepted = gateway.submit_agent(task.command, session_id=MISSION, operator=operator,
                                    structured_task=task.to_dict())
    if accepted["status"] != "accepted":
        raise RuntimeError(accepted)
    task_id = accepted["task_id"]

    def state():
        trace = gateway.task_trace(task_id)
        return trace if trace["status"] not in {"accepted", "running"} else None

    preview = rooms.wait_for(state, 16)
    if preview["status"] != "awaiting_confirmation":
        return preview
    confirmation = gateway.confirm_task(
        session_id=MISSION, task_id=task_id, operator=OperatorContext(
            "simulation-supervisor", role="supervisor", control_scopes={"task.confirm", "safety.override"}))
    if confirmation["status"] != "accepted":
        raise RuntimeError(confirmation)
    if cancel_after:
        rooms.wait_for(lambda: evidence.truth and evidence.truth[-1][5] > 0.08, 20)
        time.sleep(cancel_after)
        response = gateway.cancel_task(task_id, operator=operator)
        if response["status"] != "cancel_requested":
            raise RuntimeError(response)
    def terminal():
        trace = state()
        if trace and trace["status"] not in {"awaiting_confirmation", "cancel_requested"}:
            return trace
    return rooms.wait_for(terminal, duration + 30)


def evaluate(gateway, evidence, truth, trace, mirror):
    entities = {}
    for name, target in truth.items():
        kind = rooms.TARGETS[name][0]
        answers = gateway.entity_memory_tools.execute(
            "query_firefighting_entities", {"name": name, "entity_kind": kind, "include_stale": True},
            mission_id=MISSION,
        )
        poses = [item["current_pose"] for item in answers["entities"] if item.get("current_pose")]
        if poses:
            pose = min(poses, key=lambda p: p["uncertainty_radius_m"])
            entities[name] = {"pose": pose, "error_m": math.dist(target, (pose["x"], pose["y"]))}
    sign = -1 if mirror else 1
    steps = ((trace.get("result") or {}).get("execution") or {}).get("steps", [])
    result = steps[0]["attempts"][-1].get("output", {}) if steps and steps[0].get("attempts") else {}
    summary = {"status": trace["status"], "result": result, "targets": entities,
               "reference_targets": truth, "mirror": mirror,
               **trajectory(evidence.truth, evidence.estimates, sign)}
    if result.get("map"):
        reader = LIDAR / "ros_ws/install/lib/fireclaw_lidar_terrain/read_lidar_map"
        summary["readback"] = read_map(evidence.output, reader, result["map"], sign)
        summary["memory"] = memory_evidence(evidence.output, MISSION, ORIGIN, result["map"])
    return summary


def run(args):
    output = args.output.resolve()
    with simulation(output, args.mirror, args.gap, args.gui) as (detected, truth):
        session = Session(os.environ["ROS_MASTER_URI"], os.environ["FIRECLAW_TERRAIN_RUN"], output)
        evidence = Evidence(output)
        gateway = gateway_for(output, session)
        gateway.start()
        try:
            def ready():
                matching = gateway.robot.get_robot_state().sensor_diagnostics["tool_matching"]
                return matching if {detected["tool"], "capture_scene", "preview_terrain_path",
                                    "save_lidar_map"}.issubset(matching["matched_tools"]) else None
            save(output / "matching.json", rooms.wait_for(ready, 16))
            trace = dispatch(gateway, detected["tool"], args.duration, args.distance, args.cancel_after, evidence)
            save(output / "task.json", trace)
            time.sleep(1.0)
            summary = evaluate(gateway, evidence, truth, trace, args.mirror)
            scenario = "gap" if args.gap else "cancel" if args.cancel_after else "survey"
            summary["scenario"] = scenario
            summary["passed"] = passed(summary, scenario, truth)
            save(output / "summary.json", summary)
            print(scenario, summary["status"], "passed", summary["passed"],
                  summary["result"].get("termination"), output / "summary.json", flush=True)
            return summary["passed"]
        except Exception:
            print(gateway.robot.get_robot_state().sensor_diagnostics, flush=True)
            raise
        finally:
            evidence.close()
            gateway.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=int, default=125)
    parser.add_argument("--distance", type=float, default=6.5)
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument("--cancel-after", type=float)
    variant.add_argument("--gap", action="store_true")
    parser.add_argument("--gui", action="store_true")
    parser.add_argument("--mirror", action="store_true")
    raise SystemExit(0 if run(parser.parse_args()) else 1)
