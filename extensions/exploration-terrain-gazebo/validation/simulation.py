"""Test-only orchestration. No connection to a pre-existing ROS or Gazebo master."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from uuid import uuid4

from world import generate

ROOT = Path(__file__).resolve().parents[1]
LIDAR = ROOT.parent / "lidar-terrain"
spec = importlib.util.spec_from_file_location(
    "room_fixtures", ROOT.parent / "exploration-explore-lite/validation/run_gazebo_smoke.py")
rooms = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rooms)
sys.path.insert(0, str(ROOT))
from plugin.detection import detect


@contextlib.contextmanager
def process(command, logfile):
    with logfile.open("w") as log:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield child
        finally:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
                try:
                    child.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=6)


@contextlib.contextmanager
def simulation(output, mirror=False, gap=False, gui=False):
    output.mkdir(parents=True)
    world = output / "bay.world"
    truth = generate(world, mirror=mirror, gap=gap)
    port = rooms.configure_ros(output)
    os.environ.pop("ROS_NAMESPACE", None)
    os.environ.update(FIRECLAW_TERRAIN_RUN=uuid4().hex, GAZEBO_IP="127.0.0.1",
                      ROS_HOME=str(output / "ros"),
                      GAZEBO_PLUGIN_PATH=str(ROOT / "build") + ":" + os.getenv("GAZEBO_PLUGIN_PATH", ""))
    with process(["roslaunch", "-p", str(port), str(ROOT / "launch/training.launch"),
                  f"world:={world}", "gui:=" + str(gui).lower()], output / "gazebo.log") as launch:
        rooms.wait_for(lambda: rooms.master_ready(port), 20)
        import rospy
        from sensor_msgs.msg import PointCloud2
        rospy.init_node("terrain_benchmark", disable_signals=True)
        cloud = rospy.wait_for_message("/terrain_sim/points", PointCloud2, timeout=35)
        detected = detect(cloud, "uneven", (rospy.Time.now() - cloud.header.stamp).to_sec())
        print("Hardware", detected, flush=True)
        (output / "hardware.json").write_text(json.dumps(detected, indent=2))
        if launch.poll() is not None or not rospy.get_param("/use_sim_time", False):
            raise RuntimeError("isolated_gazebo_required")
        # The differential drive tracks forward arcs. Do not ask CMU for
        # sideways starts which an omnidirectional base could follow.
        rospy.set_param("/fireclaw_lidar/planner/dirToVehicle", True)
        rospy.set_param("/fireclaw_lidar/planner/dirThre", 10.0)
        with process(["roslaunch", "fireclaw_lidar_terrain", "observe.launch",
                      "points:=" + detected["source"], "lidar_frame:=" + detected["frame"]],
                     output / "algorithms.log"):
            rospy.wait_for_message("/fireclaw_lidar/terrain", PointCloud2, timeout=20)
            yield detected, truth
