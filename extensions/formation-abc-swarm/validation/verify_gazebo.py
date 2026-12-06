#!/usr/bin/env python3
"""Run the installed upstream tracker on two isolated Gazebo TurtleBot3s.

Requires the ABC Swarm install space and robot-model workspace in the sourced
ROS environment. This program imports no FireClaw code. TF/odometry relays use
measured Gazebo feedback; gating these relays injects localization/packet loss.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
import traceback
import xmlrpc.client


PIN = "e0ec81ed65e03ac9bb285488124a7948cf46a330"
HERE = Path(__file__).resolve().parent


def emit(stage, **data):
    print(json.dumps(dict(stage=stage, **data), sort_keys=True), flush=True)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until(predicate, seconds, label):
    deadline = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.1)
    raise TimeoutError("{}: {}".format(label, last_error))


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[round((len(ordered) - 1) * fraction)]


class Processes:
    def __init__(self, output, env):
        self.output, self.env, self.items = output, env, []

    def start(self, name, command):
        log = (self.output / (name + ".log")).open("w")
        process = subprocess.Popen(command, env=self.env, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        self.items.append((name, process, log))
        emit("process_started", name=name, pid=process.pid)
        return process

    @staticmethod
    def stop(process):
        if process.poll() is not None:
            return
        for sig, timeout in ((signal.SIGINT, 15), (signal.SIGTERM, 5), (signal.SIGKILL, 3)):
            os.killpg(process.pid, sig)
            try:
                process.wait(timeout=timeout)
                return
            except subprocess.TimeoutExpired:
                pass
        raise RuntimeError("Process did not terminate: {}".format(process.pid))

    def cleanup(self):
        result = []
        for name, process, log in reversed(self.items):
            try:
                self.stop(process)
                result.append(dict(name=name, pid=process.pid, returncode=process.returncode))
            except Exception as exc:
                result.append(dict(name=name, pid=process.pid, error=str(exc)))
            log.close()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--abc-workspace", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--run-motion", action="store_true")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    ros_port, gazebo_port = free_port(), free_port()
    while gazebo_port == ros_port:
        gazebo_port = free_port()
    env = dict(os.environ)
    env.update(ROS_MASTER_URI="http://127.0.0.1:{}".format(ros_port),
               GAZEBO_MASTER_URI="http://127.0.0.1:{}".format(gazebo_port),
               ROS_HOSTNAME="127.0.0.1", ROS_IP="127.0.0.1",
               ROS_HOME=str(output / "ros-home"), ROS_LOG_DIR=str(output / "ros-logs"),
               GAZEBO_LOG_PATH=str(output / "gazebo-logs"), GAZEBO_MODEL_DATABASE_URI="",
               TURTLEBOT3_MODEL="burger")
    install = args.abc_workspace.resolve() / "install"
    env["PYTHONPATH"] = str(install / "lib/python3/dist-packages") + ":" + env.get("PYTHONPATH", "")
    env["ROS_PACKAGE_PATH"] = str(install / "share") + ":" + env.get("ROS_PACKAGE_PATH", "")
    os.environ.update({key: value for key, value in env.items()
                       if key.startswith(("ROS_", "GAZEBO_"))})
    processes = Processes(output, env)
    summary = dict(status="running", upstream_commit=PIN, seed=args.seed,
                   started_at=datetime.now(timezone.utc).isoformat(), time_source="simulation_clock",
                   harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                   real_hardware=False, isolated_ros_master=True, fireclaw_processes=0,
                   model_calls=0, run_motion=args.run_motion, checks=[],
                   profile=dict(offset_x=-0.6, offset_y=0.0, front_distance=0.1,
                                k_x=0.5, k_y=0.5, max_linear=0.15, max_angular=0.6,
                                tf_timeout=0.5, odom_timeout=0.5),
                   thresholds=dict(axle_error_p95_m=0.12, front_error_p95_m=0.08,
                                   minimum_center_distance_m=0.35,
                                   zero_command_deadline_ros_s=0.9,
                                   stationary_deadline_ros_s=1.3))
    state = None
    samples_file = (output / "samples.jsonl").open("w")
    try:
        tracker = install / "lib/abc_swarm/leader_follower_tracker.py"
        require(tracker.is_file(), "Missing installed ABC Swarm tracker")
        provenance = json.loads((HERE / "upstream.json").read_text())
        require(provenance["commit"] == PIN, "Unexpected provenance version")
        for name in ("leader_follower_control.py", "feedback.py"):
            installed = install / "lib/python3/dist-packages/abc_swarm" / name
            expected = provenance["files"]["src/abc_swarm/" + name]["sha256"]
            require(hashlib.sha256(installed.read_bytes()).hexdigest() == expected,
                    "Installed algorithm differs from pinned upstream: " + name)
        expected_body = provenance["files"]["nodes/leader_follower_tracker.py"]["body_sha256"]
        require(hashlib.sha256(tracker.read_bytes().partition(b"\n")[2]).hexdigest() == expected_body,
                "Installed tracker differs from pinned upstream")
        summary["tracker"] = str(tracker)
        summary["tracker_sha256"] = hashlib.sha256(tracker.read_bytes()).hexdigest()
        processes.start("roscore", ["roscore", "-p", str(ros_port)])
        master = xmlrpc.client.ServerProxy(env["ROS_MASTER_URI"])
        wait_until(lambda: master.getPid("/formation_validation")[0] == 1, 25, "private master")

        import rospy
        import tf
        from gazebo_msgs.msg import ModelStates
        from gazebo_msgs.srv import GetWorldProperties
        from geometry_msgs.msg import Twist
        from nav_msgs.msg import Odometry
        from std_msgs.msg import String

        # rospy selects its time source at init; set this before Gazebo launches.
        rospy.set_param("/use_sim_time", True)
        rospy.init_node("formation_validation", disable_signals=True)
        processes.start("gazebo", ["roslaunch", str(HERE / "two_robot_empty_world.launch"),
                                   "seed:={}".format(args.seed)])
        rospy.wait_for_service("/gazebo/get_world_properties", timeout=90)
        world = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        names = wait_until(lambda: (value.model_names if
            {"formation_leader", "formation_follower"}.issubset((value := world()).model_names)
            else None), 70, "two spawned robots")
        require(set(names) == {"ground_plane", "formation_leader", "formation_follower"},
                "Unexpected Gazebo model; isolation check failed")
        summary["models"] = names

        def planar(pose):
            q = pose.orientation
            return [pose.position.x, pose.position.y,
                    tf.transformations.euler_from_quaternion((q.x, q.y, q.z, q.w))[2]]

        class State:
            def __init__(self):
                self.lock = threading.Lock()
                self.odom, self.truth, self.commands, self.statuses, self.rows = {}, {}, [], [], []
                self.odom_enabled, self.tf_enabled = True, True
                self.phase, self.leader_command = "ready", (0.0, 0.0)
                self.last_relay, self.last_sample, self.last_truth = None, 0.0, 0.0
                self.last_tf = {}
                self.enabled_param = "/formation_validation/enabled"
                rospy.set_param(self.enabled_param, False)
                self.leader_pub = rospy.Publisher("/leader/cmd_vel", Twist, queue_size=1)
                self.odom_pub = rospy.Publisher("/formation_validation/leader_odom", Odometry, queue_size=1)
                self.broadcaster = tf.TransformBroadcaster()
                self.subscribers = [
                    rospy.Subscriber("/leader/odom", Odometry, self.odom_cb, "leader", queue_size=1),
                    rospy.Subscriber("/follower/odom", Odometry, self.odom_cb, "follower", queue_size=1),
                    rospy.Subscriber("/gazebo/model_states", ModelStates, self.truth_cb, queue_size=1),
                    rospy.Subscriber("/follower/cmd_vel", Twist, self.command_cb, queue_size=50),
                    rospy.Subscriber("/formation_tracker/status", String, self.status_cb, queue_size=20)]

            def odom_cb(self, message, role):
                with self.lock:
                    self.odom[role] = (time.monotonic(), message)

            def truth_cb(self, message):
                now = time.monotonic()
                if now - self.last_truth < 0.02:
                    return
                self.last_truth = now
                result = {}
                for role in ("leader", "follower"):
                    name = "formation_" + role
                    if name in message.name:
                        i = message.name.index(name)
                        twist = message.twist[i]
                        result[role] = dict(pose=planar(message.pose[i]),
                            linear=math.hypot(twist.linear.x, twist.linear.y), angular=twist.angular.z)
                with self.lock:
                    self.truth = result

            def command_cb(self, message):
                with self.lock:
                    self.commands.append(dict(wall=time.monotonic(), ros=rospy.get_time(),
                                              v=message.linear.x, w=message.angular.z))

            def status_cb(self, message):
                with self.lock:
                    self.statuses.append(dict(wall=time.monotonic(), ros=rospy.get_time(), value=message.data))

            def tick(self):
                with self.lock:
                    odom, truth = dict(self.odom), dict(self.truth)
                    last_command = dict(self.commands[-1]) if self.commands else None
                    status = self.statuses[-1]["value"] if self.statuses else None
                command = Twist()
                command.linear.x, command.angular.z = self.leader_command
                self.leader_pub.publish(command)
                if len(odom) == 2:
                    for role, (received, message) in odom.items():
                        require(time.monotonic() - received < 1.5, "Real simulator odometry missing")
                        tf_stamp = message.header.stamp.to_nsec()
                        if self.tf_enabled and self.last_tf.get(role) != tf_stamp:
                            pose = message.pose.pose
                            q = pose.orientation
                            self.broadcaster.sendTransform((pose.position.x, pose.position.y, 0),
                                (q.x, q.y, q.z, q.w), message.header.stamp,
                                "formation_validation/" + role, "formation_validation/world")
                            self.last_tf[role] = tf_stamp
                    leader = odom["leader"][1]
                    stamp = leader.header.stamp.to_nsec()
                    if self.odom_enabled and stamp != self.last_relay:
                        self.odom_pub.publish(leader)
                        self.last_relay = stamp
                now = time.monotonic()
                if len(truth) == 2 and now - self.last_sample >= 0.09:
                    self.last_sample = now
                    lx, ly, heading = truth["leader"]["pose"]
                    fx, fy, follower_heading = truth["follower"]["pose"]
                    dx, dy = fx - lx, fy - ly
                    c, s = math.cos(heading), math.sin(heading)
                    x, y, yaw = c * dx + s * dy, -s * dx + c * dy, follower_heading - heading
                    distance = math.hypot(dx, dy)
                    require(distance >= 0.35, "Center separation below validation limit")
                    if last_command:
                        require(abs(last_command["v"]) <= 0.150001 and abs(last_command["w"]) <= 0.600001,
                                "Controller output exceeds configured limits")
                    row = dict(wall=now, ros=rospy.get_time(), phase=self.phase,
                               leader=truth["leader"], follower=truth["follower"],
                               axle_error_m=math.hypot(x + 0.6, y),
                               front_error_m=math.hypot(x + 0.1 * math.cos(yaw) + 0.5,
                                                       y + 0.1 * math.sin(yaw)),
                               center_distance_m=distance, command=last_command, status=status)
                    self.rows.append(row)
                    samples_file.write(json.dumps(row) + "\n")
                time.sleep(1 / 30)

            def run(self, name, seconds, velocity=(0.0, 0.0)):
                self.phase, self.leader_command = name, velocity
                start, wall = rospy.get_time(), time.monotonic()
                first = len(self.rows)
                emit("phase_started", phase=name, duration_ros_s=seconds)
                while rospy.get_time() - start < seconds:
                    require(time.monotonic() - wall < seconds * 5 + 15, "Simulation clock stalled")
                    self.tick()
                rows = self.rows[first:]
                require(len(rows) >= seconds * 3, "Insufficient independent telemetry samples")
                emit("phase_finished", phase=name, samples=len(rows),
                     last_axle_error_m=rows[-1]["axle_error_m"],
                     last_front_error_m=rows[-1]["front_error_m"], status=rows[-1]["status"])
                return rows

        state = State()
        wait_until(lambda: len(state.odom) == 2 and len(state.truth) == 2 and rospy.get_time() > 0,
                   30, "actual odometry and model-state feedback")
        require(not rospy.rostime.is_wallclock(), "Validation must use the Gazebo simulation clock")
        for role in ("leader", "follower"):
            measured = planar(state.odom[role][1].pose.pose)
            ground_truth = state.truth[role]["pose"]
            require(math.hypot(measured[0] - ground_truth[0], measured[1] - ground_truth[1]) < 0.02,
                    "Odom pose must use the common Gazebo world frame")
        params = dict(leader_frame="formation_validation/leader", follower_frame="formation_validation/follower",
                      leader_odom_topic="/formation_validation/leader_odom", cmd_topic="/follower/cmd_vel",
                      enabled_param=state.enabled_param, **summary["profile"])
        for key, value in params.items():
            rospy.set_param("/formation_tracker/" + key, value)
        tracker_process = processes.start("tracker", ["/usr/bin/python3", str(tracker), "__name:=formation_tracker"])
        deadline = time.monotonic() + 12
        while not state.commands or not state.statuses:
            require(tracker_process.poll() is None, "Tracker exited during initialization; inspect tracker.log")
            require(time.monotonic() < deadline, "Tracker produced no initial command/status")
            state.tick()
        idle = state.run("disabled_startup", 3)
        require(tracker_process.poll() is None, "Tracker exited during disabled startup")
        require(state.commands and all(abs(c["v"]) + abs(c["w"]) < 1e-9 for c in state.commands),
                "Disabled startup produced motion command")
        for role in ("leader", "follower"):
            a, b = idle[0][role]["pose"], idle[-1][role]["pose"]
            require(math.hypot(b[0] - a[0], b[1] - a[1]) < 0.01, "Disabled robot moved")
        summary["checks"].append(dict(name="disabled_startup", status="passed"))
        system = master.getSystemState("/formation_validation")[2]
        publishers = {topic: nodes for topic, nodes in system[0]}
        summary["active_publisher_ownership"] = {topic: publishers.get(topic, [])
                                                for topic in ("/leader/cmd_vel", "/follower/cmd_vel")}
        require(publishers.get("/follower/cmd_vel") == ["/formation_tracker"],
                "Follower must have exactly one controller publisher")
        require(tracker_process.poll() is None, "Tracker exited before motion")
        if args.run_motion:
            rospy.set_param(state.enabled_param, True)
            acquisition = state.run("acquire_formation", 18)
            require(acquisition[-1]["front_error_m"] < 0.035, "Initial formation did not converge")
            summary["checks"].append(dict(name="acquire_formation", status="passed",
                initial_front_error_m=acquisition[0]["front_error_m"],
                final_front_error_m=acquisition[-1]["front_error_m"]))
            for name, duration, velocity in (("straight", 15, (0.08, 0.0)),
                    ("left_turn", 12, (0.07, 0.12)), ("right_turn", 12, (0.07, -0.12)),
                    ("straight_recovery", 10, (0.08, 0.0))):
                rows = state.run(name, duration, velocity)
                steady = [row for row in rows if row["ros"] >= rows[0]["ros"] + 3]
                axle = percentile([row["axle_error_m"] for row in steady], 0.95)
                front = percentile([row["front_error_m"] for row in steady], 0.95)
                require(axle < 0.12 and front < 0.08, "Tracking error exceeds declared tolerance: " + name)
                start, end = rows[0]["leader"]["pose"], rows[-1]["leader"]["pose"]
                follower_start, follower_end = rows[0]["follower"]["pose"], rows[-1]["follower"]["pose"]
                require(math.hypot(end[0] - start[0], end[1] - start[1]) > 0.45,
                        "Leader did not actually move")
                require(math.hypot(follower_end[0] - follower_start[0], follower_end[1] - follower_start[1]) > 0.4,
                        "Follower did not actually move")
                if "turn" in name:
                    heading_change = math.atan2(math.sin(end[2] - start[2]), math.cos(end[2] - start[2]))
                    require(heading_change * velocity[1] > 0.12, "Leader did not execute requested turn")
                summary["checks"].append(dict(name=name, status="passed", axle_error_p95_m=axle,
                                             front_error_p95_m=front, sample_count=len(steady)))
            hold = state.run("leader_stop_and_settle", 8)
            require(hold[-1]["front_error_m"] < 0.03 and hold[-1]["axle_error_m"] < 0.05,
                    "Final stationary formation did not settle")
            require(hold[-1]["follower"]["linear"] < 0.008 and abs(hold[-1]["follower"]["angular"]) < 0.03,
                    "Follower still moving at final formation")
            summary["checks"].append(dict(name="leader_stop_and_settle", status="passed",
                                         final_axle_error_m=hold[-1]["axle_error_m"]))

            def stop_check(name, change, expected_status, velocity=(0.06, 0.0)):
                rospy.set_param(state.enabled_param, True)
                state.run(name + "_moving", 3, (0.06, 0.0))
                require(state.rows[-1]["follower"]["linear"] > 0.025, "Fault injected into stationary follower")
                start, wall = rospy.get_time(), time.monotonic()
                change()
                rows = state.run(name, 2, velocity)
                commands = [c for c in state.commands if c["wall"] >= wall]
                zero = next((c for c in commands if abs(c["v"]) + abs(c["w"]) < 1e-9), None)
                require(zero is not None and zero["ros"] - start < 0.9, "No timely zero command: " + name)
                stationary = [row for row in rows if row["ros"] - start >= 1.3]
                require(stationary and all(row["follower"]["linear"] < 0.008 and
                    abs(row["follower"]["angular"]) < 0.03 for row in stationary), "Stop not observed: " + name)
                if expected_status:
                    require(any(expected_status in row["status"] for row in rows if row["status"]),
                            "Expected diagnostic missing: " + name)
                summary["checks"].append(dict(name=name, status="passed",
                    zero_command_latency_ros_s=zero["ros"] - start,
                    zero_command_latency_wall_s=zero["wall"] - wall,
                    final_measured_linear_mps=rows[-1]["follower"]["linear"],
                    final_measured_angular_rps=rows[-1]["follower"]["angular"]))

            stop_check("disable_while_moving", lambda: rospy.set_param(state.enabled_param, False),
                       "disabled", (0.0, 0.0))
            rospy.set_param(state.enabled_param, True)
            state.run("recover_after_disable", 8)
            stop_check("leader_odometry_loss", lambda: setattr(state, "odom_enabled", False), "leader odometry:")
            state.odom_enabled = True
            state.run("recover_after_odometry", 8)
            require(state.rows[-1]["status"] == "tracking", "Odometry recovery failed")
            stop_check("relative_tf_loss", lambda: setattr(state, "tf_enabled", False), "TF unavailable or stale")
            state.tf_enabled = True
            state.run("recover_after_tf", 8)
            require(state.rows[-1]["status"] == "tracking", "TF recovery failed")
            stop_check("graceful_tracker_shutdown", lambda: os.killpg(tracker_process.pid, signal.SIGINT),
                       None, (0.0, 0.0))
            tracker_process.wait(timeout=5)
            summary["tracker_shutdown_returncode"] = tracker_process.returncode

        system = master.getSystemState("/formation_validation")[2]
        publishers = {topic: nodes for topic, nodes in system[0]}
        summary["publisher_ownership"] = {topic: publishers.get(topic, [])
                                           for topic in ("/leader/cmd_vel", "/follower/cmd_vel")}
        require(not publishers.get("/follower/cmd_vel") or
                publishers["/follower/cmd_vel"] == ["/formation_tracker"], "Competing follower command publisher")
        summary.update(status="passed", minimum_center_distance_m=min(row["center_distance_m"] for row in state.rows),
                       samples=len(state.rows), statuses=state.statuses)
        (output / "commands.json").write_text(json.dumps(state.commands, indent=2) + "\n")
    except BaseException as exc:
        summary.update(status="failed", error_type=type(exc).__name__, error=str(exc))
        (output / "failure.txt").write_text(traceback.format_exc())
        emit("verification_failed", error_type=type(exc).__name__, error=str(exc))
    finally:
        if state is not None:
            try:
                rospy.set_param(state.enabled_param, False)
                # Cleanup is separate from the observed stop assertions above.
                # This emergency publisher exists only after verification ends.
                cleanup_pub = rospy.Publisher("/follower/cmd_vel", Twist, queue_size=1)
                state.leader_command = (0.0, 0.0)
                for _ in range(12):
                    state.leader_pub.publish(Twist())
                    cleanup_pub.publish(Twist())
                    time.sleep(0.05)
            except Exception as exc:
                summary["cleanup_stop_error"] = str(exc)
        summary["cleanup"] = processes.cleanup()
        if any("error" in item for item in summary["cleanup"]):
            summary["status"] = "failed"
        samples_file.close()
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        emit("finished", status=summary["status"], output_dir=str(output))
    return 0 if summary["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
