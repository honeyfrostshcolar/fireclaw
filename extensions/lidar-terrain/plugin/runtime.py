"""Bounded ROS1 request/reply client. All ROS imports are deferred to execution."""

from contextlib import ExitStack
from hashlib import sha256
import math
from pathlib import Path
import queue
import re
import threading
import time
from uuid import uuid4

ORIGIN = "fireclaw_lidar_origin"
TIMEOUT = 6.0


def _result(status, data=None, error=None):
    details = {"authority": "advisory", "motion_authorized": False,
               "runtime_stopped": True, "resource_release_safe": True, **(data or {})}
    if status == "cancelled":
        details["cancellation_acknowledged"] = True
    return {"status": status, "data": details, "error": error,
            "runtime_stopped": True, "resource_release_safe": True}


def _validate(name, args):
    if name in ("save_lidar_map", "inspect_lidar_terrain") and args == {}:
        return
    if name == "preview_terrain_path" and isinstance(args, dict) and set(args) == {"forward_m", "left_m"}:
        x, y = args["forward_m"], args["left_m"]
        if (all(type(v) in (float, int) and math.isfinite(v) for v in (x, y))
                and x >= 0.1 and 0.5 <= math.hypot(x, y) <= 3.0):
            return
    raise ValueError("invalid_lidar_arguments")


def _preview(msg):
    path = msg.path
    if path.header.frame_id != "vehicle" or not 2 <= len(path.poses) <= 512:
        raise ValueError("no_supported_path")
    points = [[p.pose.position.x, p.pose.position.y] for p in path.poses]
    if (any(not math.isfinite(math.hypot(*p)) or math.hypot(*p) > 3.01 for p in points)
            or math.hypot(*points[0]) > 0.1 or math.hypot(*points[-1]) < 0.3
            or any(math.dist(a, b) > 0.15 for a, b in zip(points, points[1:]))):
        raise ValueError("invalid_path_geometry")
    return {"frame_id": "vehicle", "stamp": path.header.stamp.to_sec(),
            "segment_xy_m": points, "goal_reached": False, "request_id": msg.request_id}


def _terrain(terrain, scan):
    from sensor_msgs.point_cloud2 import read_points

    if (terrain.header.frame_id != ORIGIN or not scan.header.frame_id
            or terrain.header.stamp != scan.header.stamp or not 0 < terrain.width * terrain.height <= 300000):
        raise ValueError("invalid_terrain_sample")
    ground = raised = hazard = unknown = 0
    for (intensity,) in read_points(terrain, field_names=("intensity",)):
        if not math.isfinite(intensity) or intensity < 0:
            raise ValueError("invalid_terrain_cost")
        # CMU encodes unsampled cells at vehicleHeight (1.5 m) in this launch.
        if intensity >= 1.5:
            unknown += 1
        elif intensity >= 0.15:
            hazard += 1
        elif intensity >= 0.08:
            raised += 1
        else:
            ground += 1
    ranges = [r for r in scan.ranges if math.isfinite(r) and scan.range_min <= r <= scan.range_max]
    if not ranges or not (ground + raised + hazard):
        raise ValueError("insufficient_terrain_evidence")
    return {"frame_id": ORIGIN, "stamp": terrain.header.stamp.to_sec(),
            "ground_samples": ground, "raised_samples": raised,
            "obstacle_or_drop_samples": hazard, "unknown_samples": unknown,
            "scan_frame": scan.header.frame_id, "finite_beams": len(ranges),
            "nearest_return_m": min(ranges)}


class LidarRuntime:
    def __init__(self, config):
        topic = config.get("point_cloud_topic", "")
        if not re.fullmatch(r"(/[A-Za-z0-9_]+)*/fireclaw_lidar/registered", topic):
            raise ValueError("Bind point_cloud_topic to the overlay registered cloud")
        self.namespace = topic.rsplit("/", 1)[0]
        self.directory = Path(config.get("output_dir", "results/lidar-maps")).expanduser().resolve()
        self._lock = threading.Lock()
        self._publishers = {}
        self._closed = False

    def start(self):
        with self._lock:
            self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            for publisher in self._publishers.values():
                publisher.unregister()
            self._publishers.clear()

    def _sender(self, rospy, topic, kind):
        # Keep the two non-actuating request channels alive for this Gateway.
        # Repeated registration while a ROS TCP handshake is pending can race.
        with self._lock:
            if self._closed:
                raise RuntimeError("lidar_runtime_closed")
            if topic not in self._publishers:
                self._publishers[topic] = rospy.Publisher(topic, kind, queue_size=1)
            return self._publishers[topic]

    def execute(self, name, arguments, *, cancellation_requested=None, **_kwargs):
        cancelled = cancellation_requested or (lambda: False)
        try:
            _validate(name, arguments)
            if cancelled():
                raise InterruptedError
            samples = self._request(name, arguments, cancelled)
            if cancelled():
                raise InterruptedError
            if name == "save_lidar_map":
                data = self._save(samples["map_snapshot"])
            elif name == "inspect_lidar_terrain":
                data = _terrain(samples["terrain"], samples["scan"])
            else:
                data = _preview(samples["preview"])
            return _result("succeeded", data)
        except InterruptedError:
            return _result("cancelled", error="cancelled_by_fireclaw")
        except ImportError:
            return _result("failed", error="ros1_lidar_overlay_unavailable")
        except (TimeoutError, ValueError, RuntimeError) as exc:
            return _result("failed", error=str(exc))
        except OSError:
            return _result("failed", error="lidar_io_failed")
        except Exception as exc:
            return _result("failed", error="lidar_runtime_error:" + type(exc).__name__)

    def _request(self, name, args, cancelled):
        import rospy
        from fireclaw_lidar_terrain.msg import MapSnapshot, Preview, PreviewRequest
        from sensor_msgs.msg import LaserScan, PointCloud2
        from std_msgs.msg import String

        if not rospy.core.is_initialized():
            raise RuntimeError("ros1_not_initialized")
        request_id = uuid4().hex
        sender = None
        ns = self.namespace + "/"
        if name == "save_lidar_map":
            outputs = {"map_snapshot": (MapSnapshot, "mapper")}
            sender = ("map_request", String(data=request_id))
        elif name == "preview_terrain_path":
            outputs = {"preview": (Preview, "planner")}
            request = PreviewRequest(request_id=request_id, forward=args["forward_m"], left=args["left_m"])
            request.header.frame_id = "vehicle"
            sender = ("preview_request", request)
        else:
            outputs = {"terrain": (PointCloud2, "analysis"), "scan": (LaserScan, "projection")}

        messages = queue.Queue(maxsize=8)

        def receive(message, topic):
            if message._connection_header.get("callerid") != ns + outputs[topic][1]:
                return
            if sender and message.request_id != request_id:
                return
            try:
                messages.put_nowait((topic, message))
            except queue.Full:
                pass

        deadline = time.monotonic() + TIMEOUT
        with ExitStack() as resources:
            for topic, (kind, _) in outputs.items():
                sub = rospy.Subscriber(ns + topic, kind, receive, callback_args=topic,
                                       queue_size=2, buff_size=2**24)
                resources.callback(sub.unregister)
            if sender:
                target, message = sender
                publisher = self._sender(rospy, ns + target, type(message))
            pending = {}
            next_send = 0
            while time.monotonic() < deadline and not rospy.is_shutdown():
                if cancelled():
                    raise InterruptedError
                if sender and time.monotonic() >= next_send and publisher.get_num_connections():
                    if name == "preview_terrain_path":
                        message.header.stamp = rospy.Time.now()
                    publisher.publish(message)
                    next_send = time.monotonic() + 0.75
                try:
                    topic, sample = messages.get(timeout=0.05)
                except queue.Empty:
                    continue
                header = sample.path.header if topic == "preview" else sample.header
                stamp = header.stamp
                if stamp.to_sec() <= 0 or not -0.05 <= (rospy.Time.now() - stamp).to_sec() <= 1.0:
                    continue
                # Projected and terrain data must be from the same registered scan.
                group = pending.setdefault(stamp.to_nsec(), {})
                group[topic] = sample
                if len(group) == len(outputs):
                    return group
                if len(pending) > 6:
                    del pending[min(pending)]
        raise TimeoutError("lidar_runtime_timeout")

    def _save(self, msg):
        raw = bytes(msg.octomap_bt)
        pose = msg.lidar_pose.position
        xyz = [pose.x, pose.y, pose.z]
        if (msg.header.frame_id != ORIGIN or msg.scans < 2 or msg.nodes < 1
                or not all(map(math.isfinite, xyz)) or not 0 < msg.resolution <= 1
                or not 64 < len(raw) <= 16 * 1024 * 1024
                or not raw.startswith(b"# Octomap OcTree binary file")
                or b"\nid OcTree\n" not in raw[:512] or b"\ndata\n" not in raw[:512]):
            raise ValueError("invalid_octomap_snapshot")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.directory / ("lidar-" + uuid4().hex + ".bt")
        with path.open("xb") as stream:
            stream.write(raw)
        return {"frame_id": ORIGIN, "stamp": msg.header.stamp.to_sec(), "map_file": str(path),
                "resolution_m": msg.resolution, "scans": msg.scans, "nodes": msg.nodes,
                "lidar_xyz_m": xyz, "sha256": sha256(raw).hexdigest(), "request_id": msg.request_id}
