"""Noetic worker for the local, operator-only vehicle lab. Keep Python 3.8 compatible."""
from __future__ import annotations

import json
import io
import math
import select
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

# Matched to real differential chassis min_vel_trans (0.10 m/s) deadband.
MAX_SPEED = 0.12
JOG_SECONDS = 2.0
MAX_RADIUS = 0.45
MAX_AGE = 0.35
HOLD = 0.5
PERMIT_TTL = 0.15
JOG_CLEARANCE = 0.10
EXPLORE_CLEARANCE = 0.30
EXPLORE_SECONDS = 25
RETURN_SECONDS = 35
MAX_TURN = 0.24


def _local(uri):
    from rosgraph.network import is_local_address
    host = urlsplit(uri).hostname
    return host and is_local_address(host)


def check_graph(master, cfg, own_node=None):
    pubs, subs, _ = master.getSystemState()
    pubs, subs = dict(pubs), dict(subs)
    topics = dict(master.getTopicTypes())
    scan, odom, cmd = (cfg[key + "_topic"] for key in ("scan", "odom", "cmd_vel"))
    if not _local(master.getUri()):
        raise ValueError("请在底盘所在电脑上使用本机 ROS Master。")
    if (master.hasParam("/use_sim_time") and master.getParam("/use_sim_time") is not False
            or "/clock" in pubs or any(t.startswith(("/gazebo/", "/move_base/")) for t in pubs)
            or any(n.split("/")[-1].startswith(("gazebo", "play_", "move_base", "rosbag"))
                   for nodes in pubs.values() for n in nodes)):
        raise ValueError("检测到仿真、回放或导航进程，实验小车不接管。")
    if (topics.get(scan) != "sensor_msgs/LaserScan" or topics.get(odom) != "nav_msgs/Odometry"
            or topics.get(cmd) != "geometry_msgs/Twist"
            or any(len(nodes) != 1 for nodes in (pubs.get(scan, []), pubs.get(odom, []), subs.get(cmd, [])))):
        raise ValueError("需要唯一的激光、里程计发布者和唯一的 Twist 底盘订阅者。")
    driver = subs[cmd][0]
    base_uri, laser_uri = master.lookupNode(driver), master.lookupNode(pubs[scan][0])
    if (pubs[odom][0] != driver or set(pubs.get(cmd, [])) - {own_node}
            or not _local(base_uri) or not _local(laser_uri)):
        raise ValueError("底盘与里程计来源不一致、来源非本机，或已有速度发布者。")
    return driver, base_uri, laser_uri


def _clearance(scan, transform, radius, minimum=JOG_CLEARANCE):
    pos, q = transform.translation, transform.rotation
    norm = q.x*q.x + q.y*q.y + q.z*q.z + q.w*q.w
    if not (0.99 <= norm <= 1.01 and math.isfinite(pos.x) and math.isfinite(pos.y)
            and math.isfinite(scan.angle_min) and math.isfinite(scan.angle_increment)
            and 0 < abs(scan.angle_increment) <= 0.1
            and 0 <= scan.range_min < scan.range_max < math.inf):
        raise ValueError("激光参数或安装位姿无效。")
    # Project even an upside-down laser's x/y axes into the base plane.
    ax, ay = 1 - 2*(q.y*q.y + q.z*q.z), 2*(q.x*q.y + q.w*q.z)
    bx, by = 2*(q.x*q.y - q.w*q.z), 1 - 2*(q.x*q.x + q.z*q.z)
    if abs(ax*by - ay*bx) < 0.98:
        raise ValueError("需要水平安装的二维雷达。")
    front, visible = set(), 0
    nearest = math.inf
    for i, distance in enumerate(scan.ranges):
        angle = scan.angle_min + i * scan.angle_increment
        c, s = math.cos(angle), math.sin(angle)
        dx, dy = ax*c + bx*s, ay*c + by*s
        if not (0 < distance and scan.range_min <= distance <= scan.range_max):
            continue
        visible += 1
        x, y = pos.x + distance*dx, pos.y + distance*dy
        nearest = min(nearest, math.hypot(x, y) - radius)
        bearing = math.degrees(math.atan2(dy, dx))
        if -30 <= bearing < 30:
            front.add(int((bearing + 30) // 10))
    if visible < 12 or len(front) < 6:
        raise ValueError("前方激光有效回波不足，请核对雷达与遮挡。")
    if nearest < minimum:
        raise ValueError(f"雷达检测到距车体外接圆不足 {minimum:g} 米的物体。")
    return nearest


class Feedback:
    def __init__(self, cfg, lookup):
        self.cfg = cfg
        self.lookup = lookup
        self.scan = self.odom = None
        self.still_since = None
        self.samples = 0
        self.moved = False
        self.lock = threading.Lock()

    def on_scan(self, msg):
        # A scan often precedes the corresponding TF by one odometry period.
        # Wait on the sensor callback, never on the velocity publishing loop.
        received = time.monotonic()
        try:
            transform = self.lookup(msg.header.stamp)
        except Exception:
            transform = None
        self.scan = received, msg, transform

    def on_odom(self, msg):
        now = time.monotonic()
        t = msg.twist.twist
        linear = math.hypot(t.linear.x, t.linear.y)
        with self.lock:
            if linear <= 0.01 and abs(t.angular.z) <= 0.02:
                if (not self.odom or now - self.odom[0] > MAX_AGE
                        or msg.header.stamp <= self.odom[1].header.stamp):
                    self.still_since = None
                if self.still_since is None:
                    self.still_since, self.samples = now, 0
                self.samples += 1
            else:
                self.still_since, self.samples = None, 0
                if math.isfinite(linear) and (linear > 0.01 or abs(t.angular.z) > 0.02):
                    self.moved = True
            self.odom = now, msg

    def _fresh(self, item, frame):
        if not item or time.monotonic() - item[0] > MAX_AGE:
            raise ValueError(f"等待新鲜数据  {frame}")
        msg = item[1]
        if msg.header.frame_id.lstrip("/") != frame:
            raise ValueError(f"坐标系不符，配置 {frame}，收到 {msg.header.frame_id!r}")
        age = time.time() - msg.header.stamp.to_sec()
        if not -0.05 <= age <= MAX_AGE:
            raise ValueError(f"时间戳异常  {frame}，接收时间减去消息时间为 {age:.3f} 秒")
        return msg

    def stationary(self, after=0):
        with self.lock:
            msg = self._fresh(self.odom, self.cfg["odom_frame"])
            if msg.child_frame_id.lstrip("/") != self.cfg["base_frame"]:
                raise ValueError("里程计车体坐标系不符。")
            return (self.still_since is not None and self.samples >= 3
                    and self.odom[0] - max(self.still_since, after) >= HOLD)

    def validate(self, stationary=True):
        cfg = self.cfg
        odom = self._fresh(self.odom, cfg["odom_frame"])
        sample = self.scan
        scan = self._fresh(sample, cfg["scan_frame"])
        if odom.child_frame_id.lstrip("/") != cfg["base_frame"]:
            raise ValueError(f"里程计车体坐标系不符，收到 {odom.child_frame_id!r}")
        twist = odom.twist.twist
        exploring = self.cfg.get("explore") is True
        min_vx = -0.05 if exploring else -0.02
        max_vx = 0.28 if exploring else 0.22
        max_vy = 0.05 if exploring else 0.03
        max_wz = 0.50 if exploring else 0.25
        if not (min_vx <= twist.linear.x <= max_vx and abs(twist.linear.y) <= max_vy
                and abs(twist.angular.z) <= max_wz):
            raise ValueError(
                f"检测到异常运动 (vx={twist.linear.x:.3f}, vy={twist.linear.y:.3f}, wz={twist.angular.z:.3f})。"
            )
        if stationary and not self.stationary():
            raise ValueError("等待里程计连续确认静止。")
        if sample[2] is None:
            raise ValueError("未收到车体到雷达的有效 TF。")
        return _clearance(scan, sample[2], cfg["radius"],
                          EXPLORE_CLEARANCE if exploring else JOG_CLEARANCE)


def _permit(link, last):
    while select.select([link], [], [], 0)[0]:
        data = link.recv(64)
        if data in (b"", b"stop"):
            return None
        if data == b"done":
            raise StopIteration
        last = float(data)
    if last is None or not 0 <= time.monotonic() - last <= PERMIT_TTL:
        return None
    return last


def _brake(publisher, feedback, twist_type):
    started = time.monotonic()
    while time.monotonic() - started < 2.5:
        publisher.publish(twist_type())
        try:
            if feedback.stationary(after=started):
                return True
        except ValueError:
            pass
        time.sleep(0.05)
    return False


def _pulse(publisher, feedback, twist_type, permitted, speed):
    command = twist_type()
    command.linear.x = min(MAX_SPEED, speed)
    deadline = time.monotonic() + JOG_SECONDS
    status, detail = "jog_stopped", "点动结束，里程计已确认停稳。"
    feedback.moved = False
    try:
        while time.monotonic() < deadline:
            feedback.validate(stationary=False)
            if publisher.get_num_connections() != 1 or not permitted():
                raise ValueError("控制许可、底盘连接或 ROS 状态发生变化。")
            if time.monotonic() >= deadline:
                break
            publisher.publish(command)
            time.sleep(max(0, min(0.04, deadline - time.monotonic())))
    except Exception as exc:
        status, detail = "interrupted", str(exc)
    finally:
        # No master calls or operator I/O between the last nonzero and braking.
        stopped = _brake(publisher, feedback, twist_type)
    if not stopped:
        status, detail = "stop_unconfirmed", "里程计未确认停稳，立即使用独立遥控器停车。"
    elif not feedback.moved and status == "jog_stopped":
        status, detail = "no_motion_observed", "已停稳，未观察到运动。请核对驱动，勿自动重试。"
    return dict(status=status, detail=detail, stopped=stopped, motion_observed=feedback.moved)


def _relay_samples(relay, feedback, buffer, ros):
    # Only measured scan, odometry and their transforms cross into the private graph.
    # Dropping a late frame is preferable to blocking the control loop.
    cfg = feedback.cfg
    previous = None
    while not ros.is_shutdown():
        time.sleep(0.02)
        sample = feedback.scan
        if not sample or sample is previous or not sample[2]:
            continue
        try:
            scan = feedback._fresh(sample, cfg["scan_frame"])
            odom = feedback._fresh(feedback.odom, cfg["odom_frame"])
            tf = buffer.lookup_transform(cfg["odom_frame"], cfg["base_frame"],
                                         scan.header.stamp, ros.Duration(0.1))
            payload = io.BytesIO()
            for msg in (scan, odom, tf, sample[2]):
                block = io.BytesIO()
                msg.serialize(block)
                payload.write(block.tell().to_bytes(4, "big"))
                payload.write(block.getvalue())
            relay.send(payload.getvalue(), socket.MSG_DONTWAIT)
            previous = sample
        except (BlockingIOError, ValueError):
            continue
        except OSError:
            return
        except Exception:
            # A missing TF prevents a fresh proposal and expires the permit.
            continue


def _proposal(relay, cfg, twist_type, last):
    # No raw Twist passthrough. Only forward motion and yaw are admissible.
    fresh = False
    for _ in range(16):
        if not select.select([relay], [], [], 0)[0]:
            break
        packet = relay.recv(512)
        if packet == b"done":
            raise StopIteration
        last = json.loads(packet)
        fresh = True
    if last is None:
        return None, twist_type()
    stamp, x, yaw = last
    if (not all(type(v) in (int, float) and math.isfinite(v) for v in last)
            or not 0 <= x <= min(MAX_SPEED, cfg["speed"]) + 1e-6
            or abs(yaw) > min(MAX_TURN, cfg["turn"]) + 1e-6):
        raise ValueError("导航输出无效或超出实验限速。")
    if not 0 <= time.monotonic() - stamp <= 0.30:
        if fresh:
            raise ValueError("导航速度建议已过期。")
        return None, twist_type()
    msg = twist_type()
    msg.linear.x = min(x, MAX_SPEED, cfg["speed"])
    msg.angular.z = math.copysign(min(abs(yaw), MAX_TURN, cfg["turn"]), yaw)
    return last, msg


def _odom_pose(odom):
    p, q = odom.pose.pose.position, odom.pose.pose.orientation
    if (not .99 <= q.x*q.x+q.y*q.y+q.z*q.z+q.w*q.w <= 1.01
            or not math.isfinite(p.x) or not math.isfinite(p.y)):
        return None
    return [p.x, p.y, math.atan2(2*(q.w*q.z+q.x*q.y), 1-2*(q.y*q.y+q.z*q.z))]


def _follow(publisher, feedback, twist_type, permitted, relay):
    last = None
    started = None
    active_motion_seconds = 0.0
    last_loop = time.monotonic()
    feedback.moved = False
    seconds = RETURN_SECONDS if feedback.cfg.get("return_leg") is True else EXPLORE_SECONDS
    deadline = time.monotonic() + seconds + 12
    status, detail = "explore_stopped", "实验已停稳。"
    try:
        while time.monotonic() < deadline:
            feedback.validate(stationary=started is None)
            if feedback.cfg.get("course_origin") is not None:
                here = _odom_pose(feedback.odom[1])
                x, y = feedback.cfg["course_origin"][:2]
                if not here or math.hypot(here[0]-x, here[1]-y) > 1.35:
                    raise ValueError("验收路线越界或里程计丢失。")
            last, msg = _proposal(relay, feedback.cfg, twist_type, last)
            if publisher.get_num_connections() != 1:
                raise ValueError("底盘速度订阅连接数量发生变化。")
            if not permitted():
                raise ValueError("控制许可已撤销。")
            now = time.monotonic()
            dt = max(0.0, now - last_loop)
            last_loop = now
            if now >= deadline:
                break
            if msg.linear.x or msg.angular.z:
                if started is None:
                    started = now
                    deadline = min(deadline, now + seconds)
                active_motion_seconds += dt
            else:
                active_motion_seconds = 0.0
            if active_motion_seconds > 3.0 and not feedback.moved:
                raise ValueError("已发出导航指令，未观察到实际运动。")
            publisher.publish(msg)
            time.sleep(max(0, min(0.04, deadline - now)))
    except StopIteration:
        pass
    except Exception as exc:
        status, detail = "interrupted", str(exc)
    finally:
        stopped = _brake(publisher, feedback, twist_type)
    if not stopped:
        status, detail = "stop_unconfirmed", "里程计未确认停稳，立即使用独立遥控器停车。"
    return dict(status=status, detail=detail, stopped=stopped,
                motion_observed=feedback.moved, motion_requested=started is not None)


def _serve(link, cfg, relay=None):
    import rosgraph
    import rospy
    import tf2_ros
    from geometry_msgs.msg import Twist
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import LaserScan

    master = rosgraph.Master("/fireclaw_lab_probe")
    if not _local(rosgraph.get_master_uri()):
        raise ValueError("请在本机 ROS Master 上运行实验。")
    identity = check_graph(master, cfg)
    rospy.init_node("fireclaw_lab", anonymous=True, disable_signals=True, disable_rosout=True)
    buffer = tf2_ros.Buffer()
    listener = tf2_ros.TransformListener(buffer)
    feedback = Feedback(cfg, lambda stamp: buffer.lookup_transform(
        cfg["base_frame"], cfg["scan_frame"], stamp, rospy.Duration(0.1),
    ).transform)
    odom = rospy.Subscriber(cfg["odom_topic"], Odometry, feedback.on_odom, queue_size=1)
    scan = rospy.Subscriber(cfg["scan_topic"], LaserScan, feedback.on_scan, queue_size=1)
    deadline = time.monotonic() + 6
    while True:
        try:
            clearance = feedback.validate()
            break
        except ValueError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    if check_graph(master, cfg) != identity:
        raise ValueError("检查期间 ROS 数据来源发生变化。")
    if (relay is not None) != (cfg.get("explore") is True):
        raise ValueError("Invalid lab channel.")
    if relay is not None:
        threading.Thread(target=_relay_samples, args=(relay, feedback, buffer, rospy), daemon=True).start()
    start_pose = _odom_pose(feedback.odom[1])
    if cfg.get("course_origin") == "here":
        if start_pose is None:
            raise ValueError("里程计起点无效。")
        cfg["course_origin"] = start_pose
    ready = dict(status="lab_inputs_ready", driver=identity[0], odom_pose=start_pose,
                 detail=f"传感器和底盘接口就绪  {identity[0]}，最近有效回波距车体外接圆 {clearance:.2f} 米。未测试停车能力。")
    link.sendall(json.dumps(ready).encode())
    # Read-only clients close this channel. No velocity publisher exists yet.
    if not select.select([link], [], [], 120 if relay is not None else 50)[0]:
        return
    last = _permit(link, None)
    if last is None:
        return dict(status="cancelled", command_sent=False, detail="未获得有效点动许可。")
    if (check_graph(master, cfg) != identity or not 0 < cfg["speed"] <= MAX_SPEED
            or not 0 < cfg["radius"] <= MAX_RADIUS):
        raise ValueError("实验车或运行参数已变更。")
    feedback.validate()
    output = rospy.Publisher(cfg["cmd_vel_topic"], Twist, queue_size=1, latch=False)
    node = rospy.get_name()
    state = [time.monotonic(), False, ""]
    graph_lost = threading.Event()

    def watch_graph():
        # Never block the control loop on the ROS master.
        while not rospy.is_shutdown():
            try:
                if check_graph(master, cfg, node) != identity:
                    state[2] = "底盘或激光来源发生变化。"
                    graph_lost.set()
                    return
                state[0] = time.monotonic()
                state[1] = True
            except Exception as exc:
                state[2] = str(exc) or type(exc).__name__
                graph_lost.set()
                return
            time.sleep(0.08)

    def permitted():
        nonlocal last
        current = _permit(link, last)
        now = time.monotonic()
        if current is None:
            raise ValueError(f"现场许可已撤销或超时，距上次许可 {now - last:.3f} 秒。")
        last = current
        if rospy.is_shutdown() or graph_lost.is_set():
            raise ValueError(state[2] or "ROS 正在关闭。")
        if now - state[0] > 0.25:
            raise ValueError(f"ROS 接口复查超时，距上次检查 {now - state[0]:.3f} 秒。")
        return True

    threading.Thread(target=watch_graph, daemon=True).start()
    deadline = time.monotonic() + 1.5
    while not state[1] or output.get_num_connections() != 1:
        if not permitted() or time.monotonic() >= deadline:
            raise ValueError("底盘连接或操作许可超时。")
        time.sleep(0.03)
    feedback.validate()
    if not permitted():
        raise ValueError("未获得有效点动许可。")
    try:
        if relay is not None:
            result = _follow(output, feedback, Twist, permitted, relay)
            if result["stopped"]:
                result["odom_pose"] = _odom_pose(feedback.odom[1])
            return result
        return _pulse(output, feedback, Twist, permitted, cfg["speed"])
    except Exception:
        return dict(status="stop_unconfirmed", stopped=False,
                    detail="底盘命令通道异常，请立即使用独立遥控器停车。")


def _main():
    with socket.socket(fileno=int(sys.argv[1])) as link:
        cfg = json.loads(link.recv(8192))
        try:
            relay = socket.socket(fileno=int(sys.argv[2])) if len(sys.argv) == 3 else None
            result = _serve(link, cfg, relay)
        except ImportError as exc:
            result = dict(status="blocked", command_sent=False,
                          detail=f"请在车端已加载 ROS Noetic 的终端重试。{exc}")
        except Exception as exc:
            result = dict(status="blocked", command_sent=False, detail=str(exc) or type(exc).__name__)
        try:
            if not result:
                return
            link.sendall(json.dumps(result).encode())
            # The supervisor sends short-lived permits until it gets this
            # result. Closing with unread packets would reset the socket.
            # A planner finishing cancellation and map_saver still needs
            # fresh stationary odometry. No velocity loop runs after result.
            link.settimeout(10 if len(sys.argv) == 3 else 1)
            while link.recv(64):
                pass
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass


if __name__ == "__main__":
    _main()
