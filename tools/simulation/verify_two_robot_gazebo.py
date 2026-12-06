"""Isolated two-robot Gazebo proof; never connects to an existing ROS master.

Starts owned ROS/Gazebo and two independent Robot Gateway processes. Motion
requires --run-motion, uses a deterministic planner and synthetic fixed goals,
and passes through the normal Robot confirmation endpoints. No model calls.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from math import hypot
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib import request
import xmlrpc.client

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from prepare_two_robot_config import toml_text
from fireclaw_core.infra import tomllib_compat as tomllib


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def emit(stage, **values):
    print(json.dumps({"stage": stage, **values}, ensure_ascii=False), flush=True)


def wait_until(check, seconds, label):
    deadline = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except Exception as exc:
            last_error = str(exc)[:300]
        time.sleep(0.25)
    raise TimeoutError(f"{label}: {last_error}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--run-motion", action="store_true")
    parser.add_argument("--rgb-camera", action="store_true")
    args = parser.parse_args()
    output = args.output_dir.absolute()
    output.mkdir(parents=True, exist_ok=False)
    summary = {"status": "running", "isolated_ros_master": True, "real_hardware": False, "model_calls": 0}
    processes, log_files = [], []
    ros_port, gazebo_port = free_port(), free_port()
    env = dict(os.environ)
    env.update({
        "ROS_MASTER_URI": f"http://127.0.0.1:{ros_port}",
        "GAZEBO_MASTER_URI": f"http://127.0.0.1:{gazebo_port}",
        "ROS_HOSTNAME": "127.0.0.1", "ROS_IP": "127.0.0.1",
        "ROS_HOME": str(output / "ros-home"), "ROS_LOG_DIR": str(output / "ros-logs"),
        "GAZEBO_LOG_PATH": str(output / "gazebo-logs"), "GAZEBO_MODEL_DATABASE_URI": "",
        "TURTLEBOT3_MODEL": "burger",
        "GAZEBO_PLUGIN_PATH": str(ROOT / "extensions/navigation-move-base/ros_ws/devel/lib") + ":" + env.get("GAZEBO_PLUGIN_PATH", ""),
        "GAZEBO_MODEL_PATH": str(ROOT / "robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models") + ":" + env.get("GAZEBO_MODEL_PATH", ""),
        "PYTHONPATH": str(ROOT / "src") + ":" + env.get("PYTHONPATH", ""),
    })
    os.environ.update({key: value for key, value in env.items() if key.startswith(("ROS_", "GAZEBO_"))})

    def start(name, command):
        log = (output / f"{name}.log").open("w")
        log_files.append(log)
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((name, process))
        emit("process_started", name=name, pid=process.pid)
        return process

    try:
        start("roscore", ["roscore", "-p", str(ros_port)])
        wait_until(lambda: xmlrpc.client.ServerProxy(env["ROS_MASTER_URI"]).getPid("/fireclaw_two_robot_probe")[0] == 1, 30, "private ROS master")
        start("gazebo", ["roslaunch", str(ROOT / "extensions/navigation-move-base/launch/fireclaw_two_robot_world.launch"), "gui:=false", f"rgb_camera:={'true' if args.rgb_camera else 'false'}"])
        import rospy
        import tf2_ros
        from gazebo_msgs.srv import GetWorldProperties, GetModelState
        from nav_msgs.msg import Odometry
        from sensor_msgs.msg import Image, LaserScan
        rospy.init_node("fireclaw_two_robot_probe", anonymous=True, disable_signals=True)
        rospy.wait_for_service("/gazebo/get_world_properties", timeout=100)
        world = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        names = wait_until(lambda: (value.model_names if {"turtlebot3_burger", "turtlebot3_burger_2"}.issubset((value := world()).model_names) else None), 100, "two spawned robots")
        summary["models"] = names
        emit("two_models_spawned", models=names)
        buffer = tf2_ros.Buffer()
        listener = tf2_ros.TransformListener(buffer)
        summary["sensors"] = []
        for prefix, base in (("", "base_footprint"), ("/robot2", "robot2/base_footprint")):
            scan = rospy.wait_for_message(prefix + "/scan", LaserScan, timeout=25)
            transform = wait_until(lambda: buffer.lookup_transform("map", base, rospy.Time(0), rospy.Duration(0.2)), 60, base)
            item = {"namespace": prefix or "/", "scan_frame": scan.header.frame_id, "base_frame": base, "initial_pose": {"x": transform.transform.translation.x, "y": transform.transform.translation.y}}
            if args.rgb_camera:
                image = rospy.wait_for_message(prefix + "/camera/image_raw", Image, timeout=25)
                expected = ("robot2/" if prefix else "") + "fireclaw_camera_optical_frame"
                assert image.header.frame_id == expected, (image.header.frame_id, expected)
                item.update(image_frame=image.header.frame_id, image_width=image.width, image_height=image.height)
            summary["sensors"].append(item)
        emit("tf_and_sensors_ready", sensors=summary["sensors"])
        assert hypot(summary["sensors"][0]["initial_pose"]["x"] - summary["sensors"][1]["initial_pose"]["x"], summary["sensors"][0]["initial_pose"]["y"] - summary["sensors"][1]["initial_pose"]["y"]) > 0.7

        if args.run_motion:
            # Same authenticated loopback principal as the existing Gazebo
            # acceptance harness; payload identities do not override HTTP auth.
            LOOPBACK_OPERATOR_ID = "local-loopback-operator"
            from fireclaw_core.mission.mission_runtime import MissionRuntimePaths, build_mission_agent_from_paths
            from fireclaw_core.mission.mission_planner import MissionPlanner
            from fireclaw_core.mission.mission_run import MissionRunManager
            from fireclaw_core.subagent.subagent_client import RobotSubagentClient
            profiles, entries = [], []
            client = RobotSubagentClient(timeout_seconds=10.0)
            motion_times = {"gazebo_turtlebot3": [], "gazebo_turtlebot3_2": []}
            lock = threading.Lock()
            subscribers = []
            for robot_id, prefix, profile_name in (("gazebo_turtlebot3", "", "gazebo_turtlebot3.toml"), ("gazebo_turtlebot3_2", "/robot2", "gazebo_turtlebot3_2.toml")):
                robot_data = output / robot_id
                robot_data.mkdir()
                with (ROOT / "examples/robot_profiles" / profile_name).open("rb") as handle:
                    profile = tomllib.load(handle)
                port = free_port()
                profile["robot"].update(base_url=f"http://127.0.0.1:{port}", data_dir=str(robot_data), ros1_config=str(ROOT / "examples/ros1_configs" / ("gazebo_turtlebot3_2_move_base.yaml" if prefix else "gazebo_turtlebot3_move_base.yaml")))
                profile_path = robot_data / "profile.toml"
                profile_path.write_text(toml_text(profile))
                profiles.append(profile_path)
                config = {
                    "runtime": {"root_dir": str(ROOT)},
                    "deployment": {"id": "two-robot-proof", "mode": "simulation", "sandbox": {"robot_agent": {"enabled": False, "workspace_root": str(robot_data / "agent-workspace")}}},
                    "robot_gateway": {"host": "127.0.0.1", "port": port, "profile_path": str(profile_path), "dry_run": False, "runtime_state_path": str(robot_data / "runtime.sqlite3"), "embodied_memory_path": str(robot_data / "embodied-memory.jsonl"), "embodied_runtime_mode": "simulation"},
                    "robot_agent": {"enabled": True, "planner": "deterministic"},
                    "plugins": {"paths": [str(ROOT / "extensions")], "config": {"fireclaw.navigation.move-base": {"namespace": prefix, "navigate_timeout_seconds": 100}, "fireclaw.perception.rgb-vlm": {"enabled": False}}},
                }
                config_path = robot_data / "gateway.toml"
                config_path.write_text(toml_text(config))
                start(robot_id, [sys.executable, "-m", "fireclaw_core", "robot-gateway", "--config", str(config_path)])
                from fireclaw_core.agent.robot_registry import RobotRegistryEntry
                entry = RobotRegistryEntry(robot_id=robot_id, base_url=profile["robot"]["base_url"], capabilities=("navigation", "patrol", "emergency_stop"))
                entries.append(entry)
                wait_until(lambda: (state if (state := client.get_state(entry)).get("robot_state", {}).get("pose") else None), 45, f"{robot_id} Gateway pose")

                def record_motion(message, identity=robot_id):
                    twist = message.twist.twist
                    if hypot(twist.linear.x, twist.linear.y) > 0.02 or abs(twist.angular.z) > 0.05:
                        with lock:
                            motion_times[identity].append(time.monotonic())
                subscribers.append(rospy.Subscriber(prefix + "/odom", Odometry, record_motion, queue_size=100))
            emit("two_gateways_ready", robot_ids=[entry.robot_id for entry in entries])
            paths = MissionRuntimePaths(
                robot_registry=output / "unused-robots.json", mission_registry=output / "missions.jsonl",
                robot_profiles=tuple(profiles), mission_memory=output / "mission-memory.jsonl",
                task_registry=output / "mission-tasks.jsonl", subagent_registry=output / "subagents.jsonl",
                session_lineage=output / "session-lineage.jsonl", task_flow=output / "task-flow.jsonl",
                mission_planning_audit=output / "planning-audit.jsonl", agent_loop_checkpoints=output / "agent-loops.jsonl",
                embodied_runtime_mode="simulation",
            )
            mission = build_mission_agent_from_paths(paths, operator_id=LOOPBACK_OPERATOR_ID, role="operator", planner=MissionPlanner(), subagent_client=client, resume_dispatches=False, source="two_robot_simulation_proof")
            manager = MissionRunManager(mission)
            mission_id = "two-robot-parallel-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            command = "同时巡检当前地图坐标 (-1.7, -0.8) 和坐标 (-1.7, 1.1)，两台机器人分别执行一个目标。"
            accepted = manager.submit(command, mission_id=mission_id, operator={"operator_id": LOOPBACK_OPERATOR_ID, "role": "operator", "source": "trusted_simulation_proof"}, use_scheduler=True)
            assert accepted.get("status") == "accepted", accepted
            confirmed = set()
            pending = {}
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                current = manager.get(mission_id)
                trace = mission.mission_trace(mission_id)
                for task in trace.get("subtasks", []):
                    if task.get("status") == "awaiting_confirmation" and task.get("task_id") not in confirmed:
                        entry = next(item for item in entries if item.robot_id == task["robot_id"])
                        task_trace = client.get_task_trace(entry, task["task_id"])
                        pending[task["task_id"]] = (entry, task_trace.get("session_id") or mission_id)
                # Wait for both independent Robot plans, then approve through
                # the normal endpoints together. Short goals otherwise finish
                # before a slower robot reaches its confirmation boundary.
                if len(pending) == 2 and not confirmed:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        futures = {
                            pool.submit(client.confirm_task, entry, task_id, session_id=session): (entry, task_id)
                            for task_id, (entry, session) in pending.items()
                        }
                        for future, (entry, task_id) in futures.items():
                            result = future.result()
                            assert result.get("status") == "accepted", result
                            confirmed.add(task_id)
                            emit("robot_task_confirmed", robot_id=entry.robot_id, task_id=task_id)
                if current.get("terminal"):
                    break
                time.sleep(0.25)
            else:
                manager.cancel(mission_id, operator={"operator_id": LOOPBACK_OPERATOR_ID, "role": "operator"})
                raise TimeoutError("Parallel Mission did not finish")
            (output / "mission-run.json").write_text(json.dumps(current, ensure_ascii=False, indent=2))
            (output / "mission-trace.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2))
            summary["mission_status"] = current.get("status")
            summary["mission_id"] = mission_id
            summary["subtasks"] = [{key: task.get(key) for key in ("robot_id", "task_id", "status")} for task in trace.get("subtasks", [])]
            get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
            summary["final_pose_checks"] = []
            for model, goal in (("turtlebot3_burger", (-1.7, -0.8)), ("turtlebot3_burger_2", (-1.7, 1.1))):
                state = get_model(model, "world")
                error = hypot(state.pose.position.x - goal[0], state.pose.position.y - goal[1])
                summary["final_pose_checks"].append({"model": model, "x": state.pose.position.x, "y": state.pose.position.y, "goal_error_m": error})
                assert error < 0.25, (model, error)
            with lock:
                windows = {key: (min(values), max(values)) for key, values in motion_times.items() if values}
            summary["motion_windows_monotonic_seconds"] = windows
            assert len(windows) == 2, windows
            overlap = min(value[1] for value in windows.values()) - max(value[0] for value in windows.values())
            summary["motion_overlap_seconds"] = round(max(0.0, overlap), 3)
            assert overlap > 0, "Robot movement did not overlap"
            assert len(summary["subtasks"]) == 2, summary["subtasks"]
            assert current.get("status") in {"completed", "succeeded"}, current.get("status")
            emit("parallel_mission_completed", motion_overlap_seconds=summary["motion_overlap_seconds"], final_pose_checks=summary["final_pose_checks"])
        summary["status"] = "passed"
    except Exception as exc:
        summary.update(status="failed", error_type=type(exc).__name__, error=str(exc)[:1500])
        emit("verification_failed", error_type=type(exc).__name__, error=str(exc)[:500])
    finally:
        cleanup = []
        for name, process in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=10)
            cleanup.append({"name": name, "pid": process.pid, "returncode": process.returncode})
        summary["cleanup"] = cleanup
        for log in log_files:
            log.close()
        (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        emit("finished", status=summary["status"], output_dir=str(output))
    return 0 if summary["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
