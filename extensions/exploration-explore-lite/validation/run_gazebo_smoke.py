"""Exercise authorized exploration and RGB-D entity grounding on an isolated ROS master."""

import argparse
import base64
from contextlib import contextmanager
from io import BytesIO
import json
from math import hypot
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

import numpy as np
from PIL import Image

from fireclaw_core.gateway.control import OperatorContext
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.task.task_contract import StructuredRobotTask
from fireclaw_plugin_sdk import ObservationHost

PLUGIN = Path(__file__).resolve().parents[1]
EXPLORATION = "fireclaw.exploration.explore-lite"
VISION = "fireclaw.perception.rgb-vlm"
ROBOT = "exploration-burger"
MISSION = "gazebo-exploration"
TARGETS = {
    "simulated fire source": ("fire_source", (-2.2, -1.65)),
    "simulated casualty": ("victim", (0.35, -0.78)),
    "simulated indoor hydrant": ("equipment", (3.75, 1.02)),
}


def fixture_vision(messages, _token_limit):
    """Return detections of the colored props using only the rendered JPEG."""
    image_url = next(
        part["image_url"]["url"]
        for message in messages for part in message["content"]
        if isinstance(part, dict) and part.get("type") == "image_url"
    )
    image = Image.open(BytesIO(base64.b64decode(image_url.split(",", 1)[1]))).convert("RGB")
    r, g, b = np.asarray(image, dtype=np.int16).transpose(2, 0, 1)
    masks = (
        (r > 80) & (g > 26) & (r > g * 1.2) & (g > b + 18) & (b < 55) & (r - b > 120),
        (b > 56) & (b > r + 30) & (b > g + 20),
        (r > 62) & (r > g + 45) & (g < 32) & (b < 32),
    )
    entities = []
    for (name, (kind, _truth)), mask, min_pixels in zip(TARGETS.items(), masks, (80, 80, 1000)):
        ys, xs = np.nonzero(mask)
        if len(xs) < min_pixels:
            continue
        entities.append({
            "name": name, "entity_kind": kind, "confidence": 0.95,
            "description": name,
            "bbox": [
                xs.min() / image.width, ys.min() / image.height,
                (xs.max() + 1) / image.width, (ys.max() + 1) / image.height,
            ],
        })
    return json.dumps({"summary": f"Detected {len(entities)} visible simulation props.", "entities": entities})


def wait_for(check, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    raise TimeoutError("Gazebo exploration condition did not become ready")


def configure_ros(output):
    with socket.socket() as ros, socket.socket() as gazebo:
        for sock in (ros, gazebo):
            sock.bind(("127.0.0.1", 0))
        master_port = ros.getsockname()[1]
        gazebo_port = gazebo.getsockname()[1]
    os.environ.update(
        ROS_MASTER_URI=f"http://127.0.0.1:{master_port}",
        GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
        ROS_HOSTNAME="127.0.0.1",
        ROS_LOG_DIR=str(output / "ros-log"),
        GAZEBO_MODEL_DATABASE_URI="",
    )
    os.environ.pop("ROS_IP", None)
    return master_port


def master_ready(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def target_report(entity_tools):
    locations = {}
    for name, (kind, truth) in TARGETS.items():
        result = entity_tools.execute(
            "query_firefighting_entities",
            {"name": name, "entity_kind": kind, "include_stale": True},
            mission_id=MISSION,
        )
        entity = min(
            (item for item in result["entities"] if item.get("current_pose")),
            key=lambda item: item["current_pose"]["uncertainty_radius_m"],
            default=None,
        )
        if entity is not None:
            pose = entity["current_pose"]
            error = hypot(pose["x"] - truth[0], pose["y"] - truth[1])
            locations[name] = {
                "pose": pose, "xy_error_m": round(error, 3),
                "status": entity["status"], "last_seen_at": entity["last_seen_at"],
            }
    return locations


def expected_hardware(matching, *, depth_dropout=False):
    """Check the actual evidence, including a deliberately missing depth stream.

    In the dropout experiment only the exploration Tool may run. The independent
    advisory observer must still produce the RGB evidence required by the grader.
    """
    matched = set(matching.get("matched_tools", ()))
    if not depth_dropout:
        return {"explore_unknown_area", "capture_scene"} <= matched
    camera = [row for row in matching.get("tools", ()) if row.get("tool") == "capture_scene"]
    return ("explore_unknown_area" in matched and "capture_scene" not in matched
            and len(camera) == 1 and camera[0].get("status") == "blocked"
            and camera[0].get("reasons") == ["signals_unverified"]
            and camera[0].get("missing_signals") == ["depth_image"])


@contextmanager
def exploration_gateway(output, *, scope=None, vision_options=None, depth_dropout=False):
    import rospy
    from nav_msgs.msg import OccupancyGrid

    adapter_config = output / "ros1.json"
    adapter_config.write_text(json.dumps({"robot_id": ROBOT}), encoding="utf-8")
    host = ObservationHost(
        ROBOT, "gazebo-fixture-vision", output / "images", fixture_vision,
        lambda *args: gateway._record_plugin_observation(*args),
        depth_grounding_enabled=True,
    )
    gateway = FireClawGateway(
        GatewayConfig(
            port=0, adapter="ros1", robot_id=ROBOT, ros1_config_path=str(adapter_config),
            dry_run=False, available_sensors=("lidar", "rgb_camera"),
            memory_path=str(output / "gateway.jsonl"),
            embodied_memory_path=str(output / "embodied.jsonl"),
            embodied_runtime_mode="simulation",
            world_scope=scope or WorldMemoryScope("exploration_rooms", MISSION, output.name, "map", "simulation"),
            extension_paths=(str(PLUGIN), str(PLUGIN.parent / "rgb-vlm")),
            plugin_configs={
                EXPLORATION: {"enabled": True, "output_dir": str(output / "maps")},
                VISION: {
                    "enabled": True, "depth_grounding_enabled": True,
                    "min_interval_seconds": 1, "heartbeat_seconds": 1,
                    "max_requests_per_minute": 60, "max_requests_per_mission": 300,
                    **(vision_options or {}),
                },
            },
        ),
        plugin_services={"fireclaw.robot-observation.host": host},
    )
    gateway.start()
    try:
        rospy.wait_for_message("/map", OccupancyGrid, timeout=30)
        # A latched grid can arrive before TF, navigation feedback and camera
        # subscriptions. Exercise the same live evidence used by the Agent.
        def hardware_ready():
            state = gateway.robot.get_robot_state()
            matching = (state.sensor_diagnostics or {}).get("tool_matching", {})
            return matching if expected_hardware(matching, depth_dropout=depth_dropout) else None

        try:
            matching = wait_for(hardware_ready, 20)
        except TimeoutError:
            diagnostics = gateway.robot.get_robot_state().sensor_diagnostics or {}
            raise RuntimeError(f"Hardware match failed: {diagnostics.get('tool_matching')}") from None
        (output / "tool-matching.json").write_text(json.dumps(matching, indent=2) + "\n")
        yield gateway
    finally:
        gateway.stop()


def execute_exploration(gateway, *, command, mission_id, phase_id, duration, cancel_after=None, observe=None):
    operator = OperatorContext("gazebo-operator", control_scopes={"task.submit", "task.confirm", "task.cancel"})
    task = StructuredRobotTask(
        task_id=phase_id, task_type="frontier_exploration",
        target={"frame_id": "map", "parameters": {"duration_seconds": duration}},
        required_skills=["explore_unknown_area"], risk_level="medium",
        mission_id=mission_id, robot_id=ROBOT, command=command,
    )
    accepted = gateway.submit_agent(
        command, session_id=mission_id, operator=operator, structured_task=task.to_dict(),
    )
    if accepted["status"] != "accepted":
        raise RuntimeError(accepted)
    task_id = accepted["task_id"]

    def ready_for_confirmation():
        trace = gateway.task_trace(task_id)
        return trace if trace["status"] not in {"accepted", "running"} else None

    preview = wait_for(ready_for_confirmation, 25)
    if preview["status"] != "awaiting_confirmation":
        raise RuntimeError(preview["result"])
    supervisor = OperatorContext(
        "gazebo-supervisor", role="supervisor", control_scopes={"task.confirm", "safety.override"},
    )
    confirmed = gateway.confirm_task(session_id=mission_id, task_id=task_id, operator=supervisor)
    if confirmed["status"] != "accepted":
        raise RuntimeError(confirmed)

    runtime = gateway._extension_services()[f"{EXPLORATION}.runtime"]
    if cancel_after is not None:
        def active_goal():
            if observe:
                observe(task_id)
            state = runtime.status()
            return state.get("phase") == "exploring" and state.get("goals_sent", 0) > 0

        wait_for(active_goal, 25)
        time.sleep(cancel_after)
        cancelled = gateway.cancel_task(task_id, operator=operator)
        if cancelled["status"] != "cancel_requested":
            raise RuntimeError(cancelled)

    def terminal():
        trace = gateway.task_trace(task_id)
        pending = {"accepted", "running", "awaiting_confirmation", "cancel_requested"}
        if trace["status"] not in pending:
            return trace
        if observe:
            observe(task_id)
        return None

    return wait_for(terminal, duration + 30), runtime.status()


def run_trial(output, duration, cancel_after):
    with exploration_gateway(output) as gateway:
        trace, state = execute_exploration(
            gateway, command="探索未知房间，保存地图并报告火源、伤员和消防栓的位置。",
            mission_id=MISSION, phase_id="explore-rooms", duration=duration, cancel_after=cancel_after,
        )
        locations = target_report(gateway.entity_memory_tools)
        expected = "cancelled" if cancel_after is not None else "succeeded"
        passed = (
            state.get("status") == expected and state.get("runtime_stopped") is True
            and state.get("goals_sent", 0) > 0 and bool(state.get("map_files"))
        )
        if cancel_after is None:
            passed = (
                passed and trace["status"] == "completed"
                and state.get("final_map", {}).get("known_area_m2", 0) > 30
                and set(locations) == set(TARGETS)
                and all(item["xy_error_m"] < 0.65 for item in locations.values())
            )
        else:
            passed = passed and trace["status"] == "cancelled"
        return {
            "passed": passed, "model": "gazebo-fixture-vision",
            "task": trace, "exploration": state, "targets": locations,
        }


@contextmanager
def launch_gazebo(output, *, world_file=None, seed=0):
    output.mkdir(parents=True)
    port = configure_ros(output)
    command = [
        "roslaunch", "-p", str(port), str(PLUGIN / "launch/fireclaw_exploration_world.launch"),
        f"seed:={seed}",
    ]
    if world_file is not None:
        command.append(f"world_file:={world_file}")
    with (output / "gazebo.log").open("w", encoding="utf-8") as log:
        launch = subprocess.Popen(
            command,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            wait_for(lambda: master_ready(port), 20)
            yield
        finally:
            if launch.poll() is None:
                launch.send_signal(signal.SIGINT)
                launch.wait(timeout=25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=int, default=180)
    parser.add_argument("--cancel-after", type=float)
    args = parser.parse_args()
    output = args.output.resolve()
    with launch_gazebo(output):
        report = run_trial(output, args.duration, args.cancel_after)
    (output / "summary.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "task"}, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
