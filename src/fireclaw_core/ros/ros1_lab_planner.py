"""Noetic worker on a disposable, loopback-only ROS graph. Python 3.8 compatible.

The graph has no chassis driver. Only the guarded real-side worker can consume
the dated velocity proposals sent over the private socket.
"""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import select
import socket
import sys
import threading
import time


def _receive_samples(relay, cfg, observed):
    import rospy
    import tf2_ros
    from geometry_msgs.msg import Transform, TransformStamped
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import LaserScan

    scan_pub = rospy.Publisher("/scan", LaserScan, queue_size=1)
    odom_pub = rospy.Publisher("/odom", Odometry, queue_size=1)
    frames = tf2_ros.TransformBroadcaster()
    laser_frame = tf2_ros.StaticTransformBroadcaster()
    static = None
    while not rospy.is_shutdown():
        try:
            data = relay.recv(262144)
        except OSError:
            return
        if not data:
            return
        scan, odom, base, laser = LaserScan(), Odometry(), TransformStamped(), Transform()
        for msg in (scan, odom, base, laser):
            size = int.from_bytes(data[:4], "big")
            msg.deserialize(data[4:4+size])
            data = data[4+size:]
        if (scan.header.frame_id.lstrip("/") != cfg["scan_frame"]
                or odom.header.frame_id.lstrip("/") != cfg["odom_frame"]
                or odom.child_frame_id.lstrip("/") != cfg["base_frame"]
                or not all(-0.05 <= time.time() - msg.header.stamp.to_sec() <= 0.35
                           for msg in (scan, odom, base))):
            continue
        if static is None:
            static = TransformStamped()
            static.header.frame_id = cfg["base_frame"]
            static.child_frame_id = cfg["scan_frame"]
            static.header.stamp = scan.header.stamp
            static.transform = laser
            laser_frame.sendTransform(static)
        frames.sendTransform(base)
        odom_pub.publish(odom)
        scan_pub.publish(scan)
        observed["samples"] = time.monotonic()


def _snapshot(master, tf, cfg, observed):
    import rospy

    publishers, subscribers, _ = master.getSystemState()
    pub, sub = dict(publishers), dict(subscribers)
    types = dict(master.getTopicTypes())
    if (pub.get("/map") != ["/slam_gmapping"] or not observed.get("grid")
            or pub.get("/move_base/status") != ["/move_base"]
            or pub.get("/fireclaw_lab/proposal") != ["/move_base"]
            or pub.get("/scan") != [rospy.get_name()] or pub.get("/odom") != [rospy.get_name()]
            or "/cmd_vel" in pub or "/cmd_vel" in sub or "/clock" in pub):
        raise ValueError("等待隔离环境中的建图与导航节点。")
    pose = tf.lookup_transform("map", cfg["base_frame"], rospy.Time(0))
    now = time.monotonic()
    if (now - observed.get("samples", 0) > 0.35 or now - observed.get("status", 0) > 1.0
            or not -0.2 <= time.time() - pose.header.stamp.to_sec() <= 0.5):
        raise ValueError("激光、里程计、导航状态或地图定位已过期。")
    p, q = pose.transform.translation, pose.transform.rotation
    yaw = math.atan2(2*(q.w*q.z+q.x*q.y), 1-2*(q.y*q.y+q.z*q.z))
    return dict(status="ready", at=now, pose=dict(frame_id="map", x=p.x, y=p.y, yaw=yaw),
                publishers={key: pub[key] for key in ("/scan", "/odom", "/move_base/status", "/map")},
                types={key: types[key] for key in ("/scan", "/odom", "/move_base/status", "/map")})


def _cell(grid, x, y):
    """The lab's private gmapping frame is axis aligned. Unknown is never free."""
    meta = grid.info
    if abs(meta.origin.orientation.w) < .999999 or not 0 < meta.resolution <= .10:
        raise ValueError("Invalid grid geometry")
    col = math.floor((x - meta.origin.position.x) / meta.resolution)
    row = math.floor((y - meta.origin.position.y) / meta.resolution)
    if not (0 <= col < meta.width and 0 <= row < meta.height):
        return -1
    return grid.data[row * meta.width + col]


def _obstruction(grid, target, footprint):
    """Return an occupied cell center inside the chassis at the goal, if any."""
    x, y, yaw = (target[k] for k in ("x", "y", "yaw"))
    info = grid.info
    step = info.resolution
    if not .01 <= step <= .1:
        raise ValueError("Unsupported map resolution")
    c, s = math.cos(yaw), math.sin(yaw)
    center = info.origin.position
    ox = center.x + (math.floor((x - center.x) / step) + .5) * step
    oy = center.y + (math.floor((y - center.y) / step) + .5) * step
    span = math.ceil(.45 / step)
    for col in range(-span, span + 1):
        for row in range(-span, span + 1):
            a, b = ox + col*step, oy + row*step
            value = _cell(grid, a, b)
            if value < 65:
                continue
            px, py = c*(a-x) + s*(b-y), c*(b-y) - s*(a-x)
            inside = False
            for i, (ax, ay) in enumerate(footprint):
                bx, by = footprint[i-1]
                if (ay > py) != (by > py) and px < (bx-ax)*(py-ay)/(by-ay) + ax:
                    inside = not inside
            if inside:
                return dict(x=a, y=b, occupancy=value, resolution=step)
    return None


def _navigate(cfg, observed, snapshot, client, cancelled):
    """One GoalID from this process, on the private driverless graph only."""
    import rospy
    from move_base_msgs.msg import MoveBaseGoal

    target = cfg["target"]
    goal = MoveBaseGoal()
    goal.target_pose.header.frame_id = "map"
    goal.target_pose.header.stamp = rospy.Time.now()
    p = goal.target_pose.pose
    p.position.x, p.position.y = target["x"], target["y"]
    p.orientation.z = math.sin(target["yaw"] / 2)
    p.orientation.w = math.cos(target["yaw"] / 2)
    start = snapshot()["pose"]
    if (not all(math.isfinite(target[k]) for k in ("x", "y", "yaw"))
            or math.hypot(start["x"]-p.position.x, start["y"]-p.position.y) > 1.5
            or target["frame_id"] != "map"):
        raise ValueError("Waypoint outside field test")
    cell = _cell(observed["map"], target["x"], target["y"])
    data = dict(goals_sent=0, target=target, start=start, target_cell=cell, goal_reached=False,
                runtime_stopped=True, resource_release_safe=True)
    # Negative case never attempts a movement, including if the fixture is absent.
    if (cfg["negative"] or cell != 0 or _obstruction(observed["map"], target, cfg["footprint"])
            or cancelled.is_set()):
        return dict(status="failed", error="occupied" if cell >= 65 else "target_unverified", data=data)
    client.send_goal(goal)
    data.update(goals_sent=1, runtime_stopped=False, resource_release_safe=False)
    deadline = time.monotonic() + cfg["duration"]
    while not client.wait_for_result(rospy.Duration(.04)):
        if cancelled.is_set() or time.monotonic() >= deadline:
            client.cancel_goal()
            client.wait_for_result(rospy.Duration(2.))
            break
    state = client.get_state()
    safe = state in (2, 3, 4, 5, 8)
    data.update(runtime_stopped=safe, resource_release_safe=safe, goal_state=state)
    if state == 3 and not cancelled.is_set():
        pose = snapshot()["pose"]
        delta = pose["yaw"] - target["yaw"]
        xy = math.hypot(pose["x"]-target["x"], pose["y"]-target["y"])
        yaw = abs(math.atan2(math.sin(delta), math.cos(delta)))
        data.update(pose=pose, position_error=xy, yaw_error=yaw, goal_reached=xy <= .25 and yaw <= .35)
        if data["goal_reached"]:
            return dict(status="succeeded", data=data)
    return dict(status="failed", error="navigation_incomplete", data=data)


def _run(control, relay, cfg):
    import rosgraph
    import rospy
    import tf2_ros
    from actionlib_msgs.msg import GoalStatusArray
    from geometry_msgs.msg import Twist
    from nav_msgs.msg import OccupancyGrid
    from move_base_msgs.msg import MoveBaseActionGoal

    master = rosgraph.Master("/fireclaw_lab_planner")
    deadline = time.monotonic() + 15
    while True:
        try:
            uri = master.getUri()
            if master.hasParam("/fireclaw_lab/id") and master.getParam("/fireclaw_lab/id") == cfg["run_id"]:
                break
        except (OSError, KeyError):
            if time.monotonic() >= deadline:
                raise
        if time.monotonic() >= deadline:
            raise TimeoutError("Private ROS master unavailable.")
        time.sleep(0.1)
    if uri.rstrip("/") != cfg["uri"]:
        raise ValueError("Private ROS master identity mismatch.")
    rospy.init_node("fireclaw_lab_planner", disable_signals=True)
    buffer = tf2_ros.Buffer()
    listener = tf2_ros.TransformListener(buffer)
    observed = {}
    cancelled = threading.Event()
    spec = importlib.util.spec_from_file_location("exploration_runtime", cfg["runtime"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    class SupervisedRuntime(module.ExploreLiteRuntime):
        def _wait(self, *args, **kwargs):
            try:
                return super()._wait(*args, **kwargs)
            finally:
                # End motion before the plugin waits for action cancellation
                # and map_saver. The guard still checks braking independently.
                cancelled.set()
                try:
                    relay.send(b"done", socket.MSG_DONTWAIT)
                except OSError:
                    # The guard may have stopped first, e.g. on a lost scan.
                    pass

    # This runtime can only ever post goals to the disposable, driverless graph.
    runtime = SupervisedRuntime(Path(cfg["output"]), mode="real",
                                allow_real_execution=True, base_frame=cfg["base_frame"])

    navigation = cfg.get("navigation") is True
    if navigation:
        if not cfg.get("footprint"):
            raise ValueError("Missing navigation footprint. Restart both ends after updating.")
        import actionlib
        from move_base_msgs.msg import MoveBaseAction
        client = actionlib.SimpleActionClient("/move_base", MoveBaseAction)

    def on_goal(msg):
        expected = rospy.get_name() if navigation else "/" + module.NODE
        if msg._connection_header.get("callerid") != expected:
            cancelled.set()
        else:
            observed["goal"] = msg.goal_id.id

    def on_status(msg):
        if msg._connection_header.get("callerid") == "/move_base":
            observed["status"] = time.monotonic()
            observed["active"] = {g.goal_id.id for g in msg.status_list if g.status in (0, 1)}

    def on_grid(msg):
        observed["grid"] = (msg._connection_header.get("callerid") == "/slam_gmapping"
                            and msg.header.frame_id == "map" and msg.data.count(-1) < len(msg.data))
        if observed["grid"]:
            observed["map"] = msg
        elif navigation:
            cancelled.set()

    def propose(msg):
        now = time.monotonic()
        if (msg._connection_header.get("callerid") != "/move_base"
                or any((msg.linear.y, msg.linear.z, msg.angular.x, msg.angular.y))
                or now - observed.get("samples", 0) > 0.35
                or now - observed.get("status", 0) > 1.0):
            cancelled.set()
            return
        if cancelled.is_set() or (not navigation and runtime.status().get("phase") != "exploring"):
            return
        active = observed.get("goal") in observed.get("active", ())
        try:
            relay.send(json.dumps([now, msg.linear.x if active else 0., msg.angular.z if active else 0.],
                                  allow_nan=False).encode(),
                       socket.MSG_DONTWAIT)
        except (OSError, ValueError):
            cancelled.set()

    subscriptions = [
        rospy.Subscriber("/move_base/status", GoalStatusArray, on_status, queue_size=1),
        rospy.Subscriber("/move_base/goal", MoveBaseActionGoal, on_goal, queue_size=1),
        rospy.Subscriber("/map", OccupancyGrid, on_grid, queue_size=1),
        rospy.Subscriber("/fireclaw_lab/proposal", Twist, propose, queue_size=1),
    ]
    threading.Thread(target=_receive_samples, args=(relay, cfg, observed), daemon=True).start()
    if navigation and not client.wait_for_server(rospy.Duration(15.)):
        raise ValueError("Navigation action unavailable")
    deadline = time.monotonic() + 30
    while True:
        try:
            snapshot = _snapshot(master, buffer, cfg, observed)
            break
        except (ValueError, KeyError, tf2_ros.TransformException):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.15)
    while True:
        control.sendall(json.dumps(snapshot, allow_nan=False).encode())
        action = control.recv(512)
        if not action:
            return
        snapshot = _snapshot(master, buffer, cfg, observed)
        if action == b"probe":
            continue
        if navigation:
            cfg["target"] = json.loads(action)
            if "inspect" in cfg["target"]:
                planned = cfg["target"]["inspect"]
                grid = observed["map"]
                snapshot["target_cell"] = _cell(grid, planned["x"], planned["y"])
                snapshot["obstruction"] = _obstruction(grid, planned, cfg["footprint"])
                continue
        if (not navigation and action != b"run") or cancelled.is_set() or observed.get("active"):
            raise ValueError("Navigation is not idle.")
        break

    def cancel():
        try:
            control.recv(64)
        finally:
            cancelled.set()

    threading.Thread(target=cancel, daemon=True).start()
    if navigation:
        try:
            result = _navigate(cfg, observed, lambda: _snapshot(master, buffer, cfg, observed),
                               client, cancelled)
        finally:
            cancelled.set()
            try:
                relay.send(b"done", socket.MSG_DONTWAIT)
            except OSError:
                pass
    else:
        result = runtime.execute({"duration_seconds": cfg["duration"]}, cancellation_requested=cancelled.is_set)
    control.sendall(json.dumps(result, allow_nan=False).encode())


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as control, socket.socket(fileno=int(sys.argv[2])) as relay:
        try:
            _run(control, relay, json.loads(control.recv(16384)))
        except Exception as exc:
            control.sendall(json.dumps(dict(status="blocked", detail=str(exc) or type(exc).__name__)).encode())
