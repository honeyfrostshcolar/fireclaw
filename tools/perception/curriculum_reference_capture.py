"""Capture both stationary fixture cameras in a newly owned private Gazebo.

No Provider, Gateway, navigation goal or velocity publisher is created. Raw
images and rendering checks are fixture evidence, never Agent success scores.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tools.perception.rgb_vlm_trace import free_port, stop_owned
from tools.simulation.curriculum_fixtures import color_quality, load_pack


def capture(bundle: Path, scene: str, output: Path, timeout: float):
    from PIL import Image

    pack = load_pack()
    bundle = bundle.resolve()
    manifest = json.loads((bundle / "manifest.json").read_text())
    for name, digest in manifest["files"].items():
        path = bundle / name
        if path.parent != bundle or sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("fixture_bundle_hash_mismatch")
    output.mkdir(parents=True, exist_ok=False)
    summary = dict(scene_id=scene, status="preparing", model_calls=0,
                   motion_commands_sent=0, agent_cases_executed=0,
                   captured_at=datetime.now(timezone.utc).isoformat(),
                   fixture_source_sha256=manifest["source_sha256"],
                   launch_sha256=sha256((bundle / (scene + ".launch")).read_bytes()).hexdigest(),
                   world_sha256=sha256((bundle / (scene + ".world")).read_bytes()).hexdigest(),
                   frames=[], cleanup={})
    process = None
    initialized = False
    subscribers = []
    lock = threading.Lock()
    messages = {}
    ros_port, gazebo_port = free_port(set()), None
    gazebo_port = free_port({ros_port})
    environment = dict(os.environ)
    environment.update(ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}",
                       GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
                       ROS_IP="127.0.0.1", ROS_HOME=str(output / "ros-home"),
                       ROS_LOG_DIR=str(output / "ros-logs"), GAZEBO_LOG_PATH=str(output / "gazebo-logs"),
                       GAZEBO_MODEL_DATABASE_URI="", TURTLEBOT3_MODEL="burger")
    environment.pop("ROS_HOSTNAME", None)
    if not environment.get("DISPLAY") and Path("/tmp/.X11-unix/X0").exists():
        environment["DISPLAY"] = ":0"
    os.environ.pop("ROS_HOSTNAME", None)
    os.environ.update({key: value for key, value in environment.items() if key.startswith(("ROS_", "GAZEBO_"))})
    command = [
        "bash", "-c",
        'source /opt/ros/noetic/setup.bash; '
        'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
        'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${GAZEBO_MODEL_PATH:-}"; '
        'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${GAZEBO_PLUGIN_PATH:-}"; '
        'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3"',
        "curriculum-reference", str(ROOT), str(ros_port), str(bundle / (scene + ".launch")),
    ]
    try:
        with (output / "simulation.log").open("x") as log:
            process = subprocess.Popen(command, cwd=ROOT, env=environment,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            summary.update(isolated_ros_master=True, ros_master_uri=environment["ROS_MASTER_URI"],
                           gazebo_master_uri=environment["GAZEBO_MASTER_URI"], process_pid=process.pid)
            deadline = time.monotonic() + timeout
            while True:
                if process.poll() is not None:
                    raise RuntimeError("owned_camera_launch_exited")
                try:
                    with socket.create_connection(("127.0.0.1", ros_port), timeout=.25):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("private_ros_master_startup")
                    time.sleep(.15)
            import rospy
            from sensor_msgs.msg import Image as RosImage
            rospy.init_node("curriculum_reference_capture", anonymous=True, disable_signals=True)
            initialized = True

            def receive(message, view_id):
                with lock:
                    messages[view_id] = (message, time.monotonic())

            for view in pack["views"]:
                subscribers.append(rospy.Subscriber(view["image_topic"], RosImage,
                                                    lambda msg, identity=view["view_id"]: receive(msg, identity),
                                                    queue_size=1, buff_size=4 * 1024 * 1024))
            # Wait by monotonic wall time; a missing camera or paused clock
            # must never hang the fixture preparation process.
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("owned_camera_launch_exited")
                with lock:
                    frames = dict(messages)
                ros_now = rospy.Time.now().to_sec()
                if all(view["view_id"] in frames for view in pack["views"]):
                    if all(0 < frames[view["view_id"]][0].header.stamp.to_sec() <= ros_now
                           and 0 <= ros_now - frames[view["view_id"]][0].header.stamp.to_sec() <= 2
                           and time.monotonic() - frames[view["view_id"]][1] <= 2
                           for view in pack["views"]):
                        break
                time.sleep(.1)
            else:
                raise TimeoutError("two_fresh_reference_cameras")
            formats = {"rgb8": ("RGB", 3), "bgr8": ("BGR", 3)}
            for view in pack["views"]:
                message, received = frames[view["view_id"]]
                if message.header.frame_id != view["frame_id"]:
                    raise ValueError("reference_camera_frame_mismatch")
                mode, channels = formats[message.encoding]
                if (message.width != 640 or message.height != 480 or message.step < 640 * channels
                        or len(message.data) != message.step * message.height):
                    raise ValueError("reference_image_dimensions_invalid")
                image = Image.frombytes("RGB", (message.width, message.height), bytes(message.data),
                                        "raw", mode, message.step)
                image_path = output / (view["view_id"] + ".png")
                # Lossless raw camera pixels: no overlays or synthetic redraws.
                image.save(image_path)
                quality = color_quality(image, view["color_checks"][scene])
                summary["frames"].append(dict(
                    robot_id=view["robot_id"], image_topic=view["image_topic"], frame_id=message.header.frame_id,
                    sensor_stamp=message.header.stamp.to_sec(), image_file=image_path.name,
                    image_sha256=sha256(image_path.read_bytes()).hexdigest(), dimensions=[640, 480],
                    expected_visible=view["visible_models"][scene], rendering_quality=quality,
                    annotation_status="design_labels_with_rendering_checks; visual_review_pending",
                ))
            if not all(frame["rendering_quality"]["passed"] for frame in summary["frames"]):
                raise ValueError("reference_rendering_checks_failed")
            summary["status"] = "captured"
    except BaseException as exc:
        summary.update(status="failed", error_type=type(exc).__name__, error=str(exc)[:240])
        raise
    finally:
        for subscriber in subscribers:
            subscriber.unregister()
        if initialized:
            import rospy
            rospy.signal_shutdown("owned_reference_capture_complete")
        try:
            summary["cleanup"] = stop_owned(process)
        finally:
            (output / "capture.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-dir", type=Path, required=True)
    parser.add_argument("--scene", choices=[s["scene_id"] for s in load_pack()["visual_scenes"]], required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=float, default=70)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= 120:
        parser.error("timeout must be within [1,120] seconds")
    print(json.dumps(capture(args.fixture_dir, args.scene, args.output_dir.resolve(), args.timeout_seconds),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
