"""An isolated ROS master, synthetic LiDAR frames and real Gateway Tool dispatch."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

import numpy as np

from fireclaw_core.deployment import build_deployment_plan, load_runtime_deployment_profile
from fireclaw_core.gateway.control import OperatorContext
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.task.task_contract import StructuredRobotTask

PLUGIN = Path(__file__).resolve().parents[1]
PROFILE = PLUGIN / "config/replay.toml"
OWNER = "fireclaw.lidar.terrain"
TOOLS = {"save_lidar_map", "inspect_lidar_terrain", "preview_terrain_path"}


def wait(check, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.10)
    raise TimeoutError("ROS replay condition did not become ready")


@contextmanager
def launch(output):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    os.environ.pop("ROS_IP", None)
    os.environ.pop("ROS_NAMESPACE", None)
    os.environ.update(ROS_MASTER_URI=f"http://127.0.0.1:{port}", ROS_HOSTNAME="127.0.0.1",
                      ROS_HOME=str(output / "ros"), ROS_LOG_DIR=str(output / "log"))
    plugin, = build_deployment_plan(PROFILE, output_root=output / "deployment").plugins
    if plugin.plugin_id != OWNER or plugin.launch_arguments["lidar_frame"] != "test_lidar":
        raise ValueError("Use the unmodified simulation profile for this test")
    command = ["roslaunch", "-p", str(port), str(plugin.descriptor.launch.file),
               *(f"{name}:={value}" for name, value in plugin.launch_arguments.items())]

    def ready():
        if process.poll() is not None:
            raise RuntimeError("ROS launch exited. See launch.log")
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", port)) == 0

    with (output / "launch.log").open("w") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            wait(ready)
            yield
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=16)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=6)


def scene():
    # A gently inclined floor with a missing strip behind the robot, asymmetric
    # walls and a raised obstacle to the left. This is geometry, not a sensor model.
    x, y = np.mgrid[-3:4:0.065, -3:3:0.065]
    z = -0.60 + 0.05 * np.maximum(0, x - 0.6)
    mask = (x > -1.8) | (x < -2.5)
    floor = np.column_stack((x[mask], y[mask], z[mask]))
    u, v = np.mgrid[-3:3:0.08, -0.5:1.3:0.08].reshape(2, -1)
    walls = [np.column_stack((u, v * 0 + 2.7, v)),
             np.column_stack((u * 0 + 3.8, u, v)), np.column_stack((u, v * 0 - 2.9, v))]
    a, b = np.mgrid[1.1:1.7:0.045, -0.55:0.30:0.045].reshape(2, -1)
    obstacle = np.column_stack((a, a * 0 + 1.25, b))
    return np.vstack([floor, *walls, obstacle]).astype("<f4")


def submit(gateway, output, task_type, tool, command, params, phase):
    operator = OperatorContext("replay", control_scopes={"task.submit", "task.confirm"})
    task = StructuredRobotTask(
        task_id=phase, task_type=task_type, command=command, risk_level="low",
        mission_id="lidar-smoke", robot_id="lidar-replay", required_skills=[tool],
        target={"parameters": params},
    )
    accepted = gateway.submit_agent(
        command, session_id=task.mission_id, operator=operator, structured_task=task.to_dict())
    if accepted["status"] != "accepted":
        raise RuntimeError(accepted)
    task_id = accepted["task_id"]

    def finished():
        trace = gateway.task_trace(task_id)
        return trace if trace["status"] not in {"accepted", "running"} else None

    trace = wait(finished)
    if trace["status"] == "awaiting_confirmation":
        supervisor = OperatorContext("test-supervisor", role="supervisor",
                                     control_scopes={"task.confirm", "safety.override"})
        confirmation = gateway.confirm_task(session_id=task.mission_id, task_id=task_id, operator=supervisor)
        if confirmation["status"] != "accepted":
            raise RuntimeError(confirmation)
        trace = wait(lambda: (value if (value := finished()) and
                             value["status"] != "awaiting_confirmation" else None))
    (output / (phase + ".json")).write_text(json.dumps(trace, indent=2, ensure_ascii=False))
    if phase == "unknown" and trace["status"] == "failed":
        print("Ground gap declined:", trace["result"]["execution"]["steps"][0]["error"], flush=True)
    else:
        print(phase, trace["status"], flush=True)
    return trace


def load_example():
    folder = PLUGIN / "ros_ws/vendor/gicp/data"
    def read(filename):
        metadata, content = (folder / filename).read_bytes().split(b"end_header\n", 1)
        if b"binary_little_endian" not in metadata or metadata.count(b"property float") != 4:
            raise ValueError("Unexpected upstream PLY layout")
        return np.frombuffer(content, dtype="<f4").reshape(-1, 4)[:, :3].copy()

    return read("target.ply"), read("source.ply"), np.loadtxt(folder / "T_target_source.txt")[:3, 3]


def step_output(task):
    return task["result"]["execution"]["steps"][0]["attempts"][0]["output"]


def roundtrip(task, reference):
    data = step_output(task)
    binary = Path(data["map_file"])
    reader = PLUGIN / "ros_ws/install/lib/fireclaw_lidar_terrain/read_lidar_map"
    values = subprocess.check_output([str(reader), str(binary)], text=True, timeout=10).split()
    resolution, nodes, occupied, free = values
    if (float(resolution) != data["resolution_m"] or int(nodes) != data["nodes"]
            or data["sha256"] != sha256(binary.read_bytes()).hexdigest()):
        raise AssertionError("OctoMap round trip failed")
    delta = float(np.linalg.norm(np.asarray(data["lidar_xyz_m"]) - reference))
    return {"reference_xyz_m": list(reference), "estimated_xyz_m": data["lidar_xyz_m"],
            "translation_error_m": delta, "scans": data["scans"], "resolution_m": float(resolution),
            "nodes": int(nodes), "occupied_leaves": int(occupied), "free_leaves": int(free),
            "sha256": data["sha256"], "file": binary.name}


def run(output, upstream):
    import rospy
    from sensor_msgs.msg import PointCloud2, PointField

    deployment = load_runtime_deployment_profile(PROFILE)
    configs = deployment.plugin_configs
    configs[OWNER]["output_dir"] = str(output / "maps")
    profile = output / "robot.toml"
    profile.write_text(PROFILE.read_text().replace("../../../results/lidar-terrain/robot", "robot")
                       .replace('"ros1.yaml"', json.dumps(str(PLUGIN / "config/ros1.yaml"))))
    gateway = FireClawGateway(GatewayConfig(
        port=0, robot_profile_path=str(profile), dry_run=False, embodied_runtime_mode="simulation",
        embodied_memory_path=str(output / "embodied.jsonl"),
        world_scope=WorldMemoryScope("lidar-fixture", "lidar-smoke", output.name,
                                     "fireclaw_lidar_origin", "simulation"),
        extension_paths=tuple(map(str, deployment.plugin_paths)), plugin_configs=configs,
    ))
    gateway.start()
    try:
        publisher = rospy.Publisher("/points", PointCloud2, queue_size=1)
        if upstream:
            world, source, reference = load_example()
        else:
            world = scene()
            reference = [0.32, 0, 0]
        blocked = world[(world[:, 0] < 0.45) | (world[:, 0] > 1.75) | (world[:, 2] > -0.32)]
        state = {"step": 0, "blocked": False, "enabled": True}

        def publish(_event):
            if not state["enabled"] or not publisher.get_num_connections():
                return
            if upstream:
                points = world if state["step"] < 4 else source
            else:
                points = (blocked if state["blocked"] else world).copy()
                points[:, 0] -= min(8, state["step"]) * 0.04
            state["step"] += 1
            msg = PointCloud2()
            msg.header.stamp = rospy.Time.now()
            msg.header.frame_id = "test_lidar"
            msg.height, msg.width = 1, len(points)
            msg.fields = [PointField(name, i * 4, PointField.FLOAT32, 1) for i, name in enumerate("xyz")]
            msg.point_step, msg.row_step = 12, 12 * len(points)
            msg.data = points.tobytes()
            publisher.publish(msg)

        def matching():
            return gateway.robot.get_robot_state().sensor_diagnostics["tool_matching"]

        def commands():
            forbidden = {"/cmd_vel", "/move_base/goal", "/way_point", "/path"}
            return {name for name, _ in rospy.get_published_topics()
                    if name in forbidden or name.endswith("/cmd_vel")}

        timer = rospy.Timer(rospy.Duration(0.40 if upstream else 0.15), publish)
        try:
            wait(lambda: state["step"] >= (9 if upstream else 15)
                 and set(matching()["matched_tools"]) == TOOLS)
            summary = {"hardware": matching(), "input_points": len(world),
                       "command_topics": sorted(commands())}
            (output / "matching.json").write_text(json.dumps(summary, indent=2))
            archive = submit(gateway, output, "lidar_mapping", "save_lidar_map",
                             "保存当前三维激光地图。", {}, "map")
            summary["map"] = roundtrip(archive, reference)
            summary["dataset"] = "small_gicp v1.0.0 PLY pair" if upstream else "synthetic ramp"
            if upstream:
                summary["statuses"] = [archive["status"]]
                summary["passed"] = (not summary["command_topics"] and archive["status"] == "completed" and
                                     summary["map"]["translation_error_m"] < 0.10)
                return summary
            observe = submit(gateway, output, "terrain_observation", "inspect_lidar_terrain",
                             "查看当前地形和障碍物。", {}, "inspect")
            goal = {"forward_m": 2.0, "left_m": 0.0}
            path = submit(gateway, output, "terrain_preview", "preview_terrain_path",
                          "预览向前两米的局部路径，不要移动车辆。", goal, "preview")
            state["blocked"] = True
            time.sleep(2)
            hold = submit(gateway, output, "terrain_preview", "preview_terrain_path",
                          "前方缺少地面点，检查向前两米的路径。", goal, "unknown")
            summary["command_topics"] = sorted(commands().union(summary["command_topics"]))
            # This is the planner owned by this test's private, loopback-only master.
            subprocess.run(["rosnode", "kill", "/fireclaw_lidar/planner"], check=True, timeout=8,
                           stdout=subprocess.DEVNULL)
            wait(lambda: set(matching()["matched_tools"]) == {"save_lidar_map", "inspect_lidar_terrain"})
            summary["after_planner_exit"] = matching()["matched_tools"]
            later = submit(gateway, output, "lidar_mapping", "save_lidar_map",
                           "规划器离线后再次保存三维地图。", {}, "map-after-planner")
            summary["subsequent_map"] = roundtrip(later, reference)
            state["enabled"] = False
            wait(lambda: not matching()["matched_tools"], timeout=6)
            summary["stale"] = matching()
            summary["command_topics"] = sorted(commands().union(summary["command_topics"]))
            summary["statuses"] = [item["status"] for item in (observe, archive, path, hold, later)]
            terrain = step_output(observe)
            summary["terrain"] = {key: val for key, val in terrain.items()
                                  if key.endswith("_samples") or key in ("finite_beams", "nearest_return_m")}
            segment = step_output(path)["segment_xy_m"]
            summary["preview"] = {"points": len(segment), "end_xy_m": segment[-1]}
            summary["refusal"] = hold["result"]["execution"]["steps"][0]["error"]
            memory = (output / "embodied.jsonl").read_text()
            summary["memory_evidence"] = all(key in memory for key in (
                summary["map"]["sha256"], "segment_xy_m", "ground_samples", "no_supported_path"))
            summary["passed"] = (summary["statuses"][:3] == ["completed"] * 3
                                 and hold["status"] == "failed" and summary["refusal"] == "no_supported_path"
                                 and summary["map"]["translation_error_m"] < 0.03
                                 and terrain["ground_samples"] > 0 and terrain["obstacle_or_drop_samples"] > 0
                                 and terrain["finite_beams"] > 0 and segment[-1][0] > 0.50
                                 and later["status"] == "completed"
                                 and summary["subsequent_map"]["scans"] > summary["map"]["scans"]
                                 and summary["subsequent_map"]["file"] != summary["map"]["file"]
                                 and summary["memory_evidence"] and not summary["stale"]["matched_tools"]
                                 and not summary["command_topics"])
            return summary
        finally:
            timer.shutdown()
            publisher.unregister()
    except Exception:
        print("Hardware", gateway.robot.get_robot_state().sensor_diagnostics, flush=True)
        raise
    finally:
        gateway.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--upstream", action="store_true", help="Replay the upstream small_gicp PLY pair")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with launch(output):
        result = run(output, args.upstream)
    (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    print(result["dataset"], "passed", result["passed"], "map", result["map"]["file"])
    raise SystemExit(0 if result["passed"] else 1)
