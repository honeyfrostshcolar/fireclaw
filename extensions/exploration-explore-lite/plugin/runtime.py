"""Own a bounded run of upstream Explore Lite on the simulation or real-robot ROS graph."""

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
SIMULATION_STARTUP_TIMEOUT = 8.0
REAL_STARTUP_TIMEOUT = 12.0


class ExploreLiteRuntime:
    def __init__(
        self,
        output_dir: Path,
        *,
        mode: str = "simulation",
        allow_real_execution: bool = False,
        scan_topic: str = "/scan",
        odom_topic: str = "/odom",
        map_topic: str = "/map",
        cmd_vel_topic: str = "/cmd_vel",
        map_frame: str = "map",
        base_frame: str = "base_footprint",
        planner_frequency: float = 0.5,
        progress_timeout: float = 20.0,
    ):
        self.output_dir = output_dir
        self._mode = mode
        self._allow_real_execution = allow_real_execution
        self._scan_topic = scan_topic
        self._odom_topic = odom_topic
        self._map_topic = map_topic
        self._cmd_vel_topic = cmd_vel_topic
        self._map_frame = map_frame.lstrip("/")
        self._base_frame = base_frame.lstrip("/")
        self._planner_frequency = float(planner_frequency)
        self._progress_timeout = float(progress_timeout)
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
        if self._mode == "real" and not self._allow_real_execution:
            return _result("failed", "real_exploration_disabled", stopped=True)

        import rosnode
        import rospy

        if not rospy.core.is_initialized():
            return _result("failed", "ros1_runtime_unavailable", stopped=True)
        nodes = rosnode.get_node_names()
        use_sim_time = bool(rospy.get_param("/use_sim_time", False))
        if self._mode == "simulation":
            if "/gazebo" not in nodes or not use_sim_time:
                return _result("failed", "gazebo_simulation_required", stopped=True)
        elif self._mode == "real":
            if "/gazebo" in nodes:
                return _result("failed", "gazebo_detected_in_real_mode", stopped=True)
            if use_sim_time:
                return _result("failed", "sim_time_forbidden_in_real_mode", stopped=True)
        if f"/{NODE}" in nodes:
            return _result("failed", "explore_lite_node_already_exists", stopped=True)

        with RosRunMonitor(
            rospy,
            scan_topic=self._scan_topic,
            odom_topic=self._odom_topic,
            map_topic=self._map_topic,
            map_frame=self._map_frame,
        ) as monitor:
            # Allow slow ROS bringup on a small real robot without loosening
            # any feedback freshness requirement during motion.
            startup_timeout = (
                REAL_STARTUP_TIMEOUT if self._mode == "real"
                else SIMULATION_STARTUP_TIMEOUT
            )
            ready_by = time.monotonic() + startup_timeout
            while not monitor.ready():
                if cancelled():
                    return _result("cancelled", "cancelled_before_start", stopped=True)
                if time.monotonic() >= ready_by:
                    failure = (
                        "real_robot_feedback_unavailable"
                        if self._mode == "real"
                        else "simulation_feedback_unavailable"
                    )
                    return _result(
                        "failed", failure, stopped=True,
                        feedback=monitor.readiness_details(),
                        startup_timeout_seconds=startup_timeout,
                    )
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
                            f"_costmap_topic:={self._map_topic}",
                            f"_costmap_updates_topic:={self._map_topic}_updates",
                            f"_robot_base_frame:={self._base_frame}",
                            "_visualize:=true",
                            f"_planner_frequency:={self._planner_frequency}",
                            f"_progress_timeout:={self._progress_timeout}",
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

            snapshot = _save_map(run_dir, map_topic=self._map_topic) if stopped else None
            if not stopped:
                status, reason = "failed", "robot_stop_unconfirmed"
            elif status == "succeeded" and snapshot is None:
                status, reason = "failed", "map_save_failed"
            return _result(
                status, reason, stopped=stopped, run_dir=str(run_dir), map_files=snapshot,
                initial_map=before, final_map=monitor.map_stats, goals_sent=monitor.goals_sent,
                feedback_at_end=monitor.readiness_details(),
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
                failure = (
                    "real_robot_feedback_lost"
                    if self._mode == "real"
                    else "simulation_feedback_lost"
                )
                return "failed", failure
            if time.monotonic() >= deadline:
                return "timed_out", "exploration_budget_elapsed"
            self._publish_status(phase="exploring", map=monitor.map_stats, goals_sent=monitor.goals_sent)
            monitor.planner_stopped.wait(0.15)


class RosRunMonitor(ExitStack):
    def __init__(
        self,
        rospy,
        *,
        scan_topic: str = "/scan",
        odom_topic: str = "/odom",
        map_topic: str = "/map",
        map_frame: str = "map",
    ):
        super().__init__()
        self.ros = rospy
        self.scan_topic = scan_topic
        self.odom_topic = odom_topic
        self.map_topic = map_topic
        self.map_frame = map_frame.lstrip("/")
        self.map_stats = None
        self._last_map_frame = None
        self._last_map_known_cells = None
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
                (self.map_topic, OccupancyGrid, self._on_map),
                (self.scan_topic, LaserScan, self._on_scan),
                (self.odom_topic, Odometry, self._on_odom),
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
        self._last_map_frame = message.header.frame_id
        self._last_map_known_cells = known
        if known and message.header.frame_id.lstrip("/") == self.map_frame:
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

    def readiness_details(self):
        """Read-only diagnostics; never substitutes for ready() or stop proof."""
        now = time.monotonic()
        channels = {}
        blockers = []
        for topic, last_seen in (
            (self.scan_topic, self._scan_at),
            (self.odom_topic, self._odom_at),
            ("/move_base/status", self._status_at),
        ):
            age = max(0.0, now - last_seen) if last_seen else None
            fresh = age is not None and age < SENSOR_MAX_AGE
            channels[topic] = {
                "age_seconds": round(age, 3) if age is not None else None,
                "fresh": fresh,
            }
            if not fresh:
                blockers.append(f"feedback_missing_or_stale:{topic}")
        if self.map_stats is None:
            if self._last_map_frame is None:
                blockers.append(f"map_not_received:{self.map_topic}")
            elif self._last_map_frame.lstrip("/") != self.map_frame:
                blockers.append("map_frame_mismatch")
            else:
                blockers.append("map_has_no_known_cells")
        try:
            ros_time_valid = self.ros.Time.now().to_sec() > 0
        except Exception:
            ros_time_valid = False
        if not ros_time_valid:
            blockers.append("ros_time_invalid")
        return {
            "blockers": blockers,
            "channels": channels,
            "map_topic": self.map_topic,
            "expected_map_frame": self.map_frame,
            "observed_map_frame": self._last_map_frame,
            "observed_known_cells": self._last_map_known_cells,
            "navigation_active": self.navigation_active,
            "ros_time_valid": ros_time_valid,
        }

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


def _save_map(run_dir, *, map_topic: str = "/map"):
    try:
        subprocess.run(
            ["rosrun", "map_server", "map_saver", "-f", "map", f"map:={map_topic}"],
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
