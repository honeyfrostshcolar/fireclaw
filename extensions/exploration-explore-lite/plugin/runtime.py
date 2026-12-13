"""Own a bounded run of upstream Explore Lite on the simulation ROS graph."""

from contextlib import ExitStack
from pathlib import Path
import signal
import subprocess
import threading
import time
import uuid

NODE = "fireclaw_explore_lite"
ACTIVE_GOAL_STATES = frozenset({0, 1, 6, 7})
SENSOR_MAX_AGE = 3.0


class ExploreLiteRuntime:
    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self._operation = threading.Lock()
        self._closed = threading.Event()
        self._status_lock = threading.Lock()
        self._status = {"phase": "idle"}

    def close(self):
        self._closed.set()
        if self._operation.acquire(timeout=13):
            self._operation.release()

    def status(self):
        with self._status_lock:
            return dict(self._status)

    def _publish_status(self, **fields):
        with self._status_lock:
            self._status = fields

    def execute(self, arguments, *, cancellation_requested=None):
        duration = arguments.get("duration_seconds")
        if type(duration) is not int or not 10 <= duration <= 300:
            return _result("failed", "invalid_duration", stopped=True)
        if not self._operation.acquire(blocking=False):
            return _result("failed", "exploration_already_running", stopped=False)
        try:
            def cancelled():
                return self._closed.is_set() or bool(cancellation_requested and cancellation_requested())

            self._publish_status(phase="waiting_for_live_map")
            result = self._execute(duration, cancelled)
            self._publish_status(phase="finished", **result["data"])
            return result
        finally:
            self._operation.release()

    def _execute(self, duration, cancelled):
        import rosnode
        import rospy

        if not rospy.core.is_initialized():
            return _result("failed", "ros1_runtime_unavailable", stopped=True)
        nodes = rosnode.get_node_names()
        if "/gazebo" not in nodes or not rospy.get_param("/use_sim_time", False):
            return _result("failed", "gazebo_simulation_required", stopped=True)
        if f"/{NODE}" in nodes:
            return _result("failed", "explore_lite_node_already_exists", stopped=True)

        with RosRunMonitor(rospy) as monitor:
            ready_by = time.monotonic() + 8.0
            while not monitor.ready():
                if cancelled():
                    return _result("cancelled", "cancelled_before_start", stopped=True)
                if time.monotonic() >= ready_by:
                    return _result("failed", "simulation_feedback_unavailable", stopped=True)
                time.sleep(0.1)
            if monitor.navigation_active:
                return _result("failed", "navigation_already_active", stopped=True)
            if cancelled():
                return _result("cancelled", "cancelled_before_start", stopped=True)

            before = monitor.map_stats
            run_dir = self.output_dir / uuid.uuid4().hex
            run_dir.mkdir(parents=True)
            status, reason = "failed", "explore_lite_error"
            with (run_dir / "explore.log").open("w", encoding="utf-8") as log:
                try:
                    process = subprocess.Popen(
                        [
                            "rosrun", "explore_lite", "explore", f"__name:={NODE}", "__ns:=/",
                            "_costmap_topic:=/map", "_costmap_updates_topic:=/map_updates",
                            "_robot_base_frame:=base_footprint", "_visualize:=true",
                            "_planner_frequency:=0.5", "_progress_timeout:=20.0",
                        ],
                        stdout=log, stderr=subprocess.STDOUT,
                    )
                except OSError:
                    return _result("failed", "explore_lite_start_failed", stopped=True, run_dir=str(run_dir))
                try:
                    status, reason = self._wait(process, monitor, duration, cancelled)
                finally:
                    _stop_process(process)
                    stopped = monitor.cancel_and_confirm_stop()

            snapshot = _save_map(run_dir) if stopped else None
            if not stopped:
                status, reason = "failed", "robot_stop_unconfirmed"
            elif status == "succeeded" and snapshot is None:
                status, reason = "failed", "map_save_failed"
            return _result(
                status, reason, stopped=stopped, run_dir=str(run_dir), map_files=snapshot,
                initial_map=before, final_map=monitor.map_stats, goals_sent=monitor.goals_sent,
            )

    def _wait(self, process, monitor, duration, cancelled):
        deadline = time.monotonic() + duration
        while True:
            if cancelled():
                return "cancelled", "cancelled_by_fireclaw"
            if monitor.planner_stopped.is_set():
                if monitor.frontier_count and monitor.frontiers_blacklisted == monitor.frontier_count:
                    return "failed", "frontiers_blacklisted"
                return "succeeded", "planner_stopped"
            if process.poll() is not None:
                return "failed", "explore_lite_exited"
            if not monitor.ready():
                return "failed", "simulation_feedback_lost"
            if time.monotonic() >= deadline:
                return "timed_out", "exploration_budget_elapsed"
            self._publish_status(phase="exploring", map=monitor.map_stats, goals_sent=monitor.goals_sent)
            monitor.planner_stopped.wait(0.15)


class RosRunMonitor(ExitStack):
    def __init__(self, rospy):
        super().__init__()
        self.ros = rospy
        self.map_stats = None
        self.navigation_active = True
        self.goals_sent = 0
        self.frontier_count = 0
        self.frontiers_blacklisted = 0
        self.planner_stopped = threading.Event()
        self._scan_at = self._status_at = self._odom_at = self._stationary_since = 0.0

    def __enter__(self):
        from actionlib_msgs.msg import GoalID, GoalStatusArray
        from move_base_msgs.msg import MoveBaseActionGoal
        from nav_msgs.msg import OccupancyGrid, Odometry
        from rosgraph_msgs.msg import Log
        from sensor_msgs.msg import LaserScan
        from visualization_msgs.msg import MarkerArray

        try:
            self._cancel = self.ros.Publisher("/move_base/cancel", GoalID, queue_size=1)
            self.callback(self._cancel.unregister)
            self._empty_goal_id = GoalID
            for topic, msg, callback in (
                ("/map", OccupancyGrid, self._on_map),
                ("/scan", LaserScan, self._on_scan),
                ("/odom", Odometry, self._on_odom),
                ("/move_base/status", GoalStatusArray, self._on_status),
                ("/move_base/goal", MoveBaseActionGoal, self._on_goal),
                ("/rosout_agg", Log, self._on_log),
                (f"/{NODE}/frontiers", MarkerArray, self._on_frontiers),
            ):
                subscriber = self.ros.Subscriber(topic, msg, callback, queue_size=1)
                self.callback(subscriber.unregister)
        except Exception:
            self.close()
            raise
        return self

    def _on_scan(self, _message):
        self._scan_at = time.monotonic()

    def _on_status(self, message):
        self.navigation_active = any(goal.status in ACTIVE_GOAL_STATES for goal in message.status_list)
        self._status_at = time.monotonic()

    def _on_odom(self, message):
        now = time.monotonic()
        velocity = message.twist.twist
        if abs(velocity.linear.x) <= 0.02 and abs(velocity.linear.y) <= 0.02 and abs(velocity.angular.z) <= 0.05:
            self._stationary_since = self._stationary_since or now
        else:
            self._stationary_since = 0.0
        self._odom_at = now

    def _on_map(self, message):
        known = len(message.data) - message.data.count(-1)
        if known and message.header.frame_id == "map":
            self.map_stats = {
                "known_cells": known,
                "free_cells": message.data.count(0),
                "known_area_m2": round(known * message.info.resolution ** 2, 3),
                "frame_id": message.header.frame_id,
            }

    def _on_goal(self, _message):
        self.goals_sent += 1

    def _on_log(self, message):
        # Noetic Explore Lite reports timer shutdown as a ROS log and stays alive.
        if message.name == f"/{NODE}" and message.msg == "Exploration stopped.":
            self.planner_stopped.set()

    def _on_frontiers(self, message):
        points = [marker for marker in message.markers if marker.action == 0 and marker.type == 8]
        self.frontiers_blacklisted = sum(marker.color.r > 0.9 for marker in points)
        self.frontier_count = len(points)

    def ready(self):
        return (
            self.map_stats is not None and self.ros.Time.now().to_sec() > 0
            and time.monotonic() - min(self._scan_at, self._status_at, self._odom_at) < SENSOR_MAX_AGE
        )

    def cancel_and_confirm_stop(self):
        started = time.monotonic()
        while (now := time.monotonic()) < started + 4.0:
            if self._cancel.get_num_connections():
                self._cancel.publish(self._empty_goal_id())
            if (
                not self.navigation_active
                and self._status_at > started
                and now - self._odom_at < 0.3
                and self._stationary_since
                and now - max(started, self._stationary_since) >= 0.4
            ):
                return True
            time.sleep(0.1)
        return False


def _stop_process(process):
    for command, timeout in ((lambda: process.send_signal(signal.SIGINT), 2), (process.terminate, 1)):
        if process.poll() is not None:
            return
        command()
        try:
            process.wait(timeout)
            return
        except subprocess.TimeoutExpired:
            pass
    process.kill()
    process.wait()


def _save_map(run_dir):
    try:
        subprocess.run(
            ["rosrun", "map_server", "map_saver", "-f", "map", "map:=/map"],
            cwd=run_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    yaml_path, pgm_path = run_dir / "map.yaml", run_dir / "map.pgm"
    if not yaml_path.is_file() or not pgm_path.is_file():
        return None
    return {"yaml": str(yaml_path), "pgm": str(pgm_path)}


def _result(status, reason, *, stopped, **data):
    return {
        "status": status,
        "error": None if status == "succeeded" else reason,
        "data": {
            "status": status,
            "termination": reason,
            "cancellation_acknowledged": stopped and status in {"cancelled", "timed_out"},
            "runtime_stopped": stopped,
            "resource_release_safe": stopped,
            **data,
        },
    }
