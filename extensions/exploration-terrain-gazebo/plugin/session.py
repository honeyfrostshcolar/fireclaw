"""Short-lived access to a specific simulator, never a production ROS driver."""
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import time

import numpy as np


@dataclass(frozen=True)
class Session:
    master: str
    run_id: str
    output: Path

    def isolated(self):
        match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", self.master)
        if not match or not 1024 <= int(match[1]) <= 65535 or int(match[1]) == 11311:
            return False
        return (os.environ.get("ROS_MASTER_URI") == self.master
                and re.fullmatch("[a-f0-9]{32}", self.run_id) is not None
                and os.environ.get("FIRECLAW_TERRAIN_RUN") == self.run_id)

    @property
    def channel(self):
        return "/terrain_sim/run_" + self.run_id + "/wheels"


def pose_of(pose):
    p, q = pose.position, pose.orientation
    return (p.x, p.y, p.z, math.atan2(2 * (q.w*q.z + q.x*q.y), 1 - 2*(q.y*q.y + q.z*q.z)))


def costs(message):
    fields = {f.name: f.offset for f in message.fields if f.datatype == 7 and f.count == 1}
    if (not {"x", "y", "z", "intensity"} <= fields.keys()
            or message.header.frame_id != "fireclaw_lidar_origin" or message.is_bigendian
            or message.height != 1 or not 0 < message.width <= 120000
            or message.row_step != message.width * message.point_step
            or len(message.data) != message.row_step):
        raise ValueError("invalid_terrain")
    names = ["x", "y", "z", "intensity"]
    dtype = np.dtype({"names": names, "formats": ["<f4"] * 4, "itemsize": message.point_step,
                      "offsets": [fields[k] for k in names]})
    points = np.frombuffer(message.data, dtype=dtype)
    array = np.column_stack([points[key] for key in names])
    if not np.isfinite(array).all() or np.any(array[:, 3] < 0):
        raise ValueError("invalid_terrain")
    return array


class Simulator:
    """Synchronize CMU data and odometry. No ground truth enters control."""

    def __init__(self, session, resources):
        import rospy
        import message_filters
        from geometry_msgs.msg import TwistStamped
        from sensor_msgs.msg import PointCloud2
        from nav_msgs.msg import Odometry

        self.session = session
        self.rospy = rospy
        self.packet = None
        self.command_type = TwistStamped
        if not session.isolated() or not rospy.get_param("/use_sim_time", False):
            raise RuntimeError("isolated_simulator_required")
        self.check_graph()
        self.pub = rospy.Publisher(session.channel, TwistStamped, queue_size=1)
        resources.callback(self.pub.unregister)
        odom = message_filters.Subscriber("/fireclaw_lidar/odometry", Odometry, queue_size=2)
        terrain = message_filters.Subscriber("/fireclaw_lidar/terrain", PointCloud2, queue_size=2)
        resources.callback(odom.unregister)
        resources.callback(terrain.unregister)
        self.pairs = message_filters.TimeSynchronizer([odom, terrain], 8)
        self.pairs.registerCallback(self.receive)

    def check_graph(self):
        graph = self.rospy.get_master().getSystemState()[2]
        if not self.session.isolated() or dict(graph[1]).get(self.session.channel) != ["/gazebo"]:
            raise RuntimeError("unexpected_simulator_subscriber")
        expected = {"/terrain_sim/points": "/gazebo", "/fireclaw_lidar/registered": "/fireclaw_lidar/mapper",
                    "/fireclaw_lidar/odometry": "/fireclaw_lidar/mapper",
                    "/fireclaw_lidar/terrain": "/fireclaw_lidar/analysis",
                    "/fireclaw_lidar/preview": "/fireclaw_lidar/planner"}
        if hasattr(self, "pub"):
            expected[self.session.channel] = self.rospy.get_name()
        if any(dict(graph[0]).get(topic) != [node] for topic, node in expected.items()):
            raise RuntimeError("simulation_pipeline_changed")

    def receive(self, odom, terrain):
        if (odom._connection_header.get("callerid") != "/fireclaw_lidar/mapper"
                or terrain._connection_header.get("callerid") != "/fireclaw_lidar/analysis"
                or odom.header.frame_id != "fireclaw_lidar_origin" or odom.child_frame_id != "terrain_lidar"
                or terrain.header.frame_id != odom.header.frame_id):
            return
        stamp = odom.header.stamp.to_sec()
        if self.packet and stamp <= self.packet[0]:
            return
        self.packet = (stamp, time.monotonic(), pose_of(odom.pose.pose), terrain)

    def read(self):
        packet = self.packet
        if (not packet or time.monotonic() - packet[1] > 0.9
                or not -0.03 <= self.rospy.Time.now().to_sec() - packet[0] <= 0.6
                or not all(map(math.isfinite, packet[2]))):
            raise RuntimeError("stale_terrain_or_pose")
        return packet

    def command(self, linear=0., yaw=0.):
        if (linear or yaw) and (not self.session.isolated() or self.pub.get_num_connections() != 1):
            raise RuntimeError("simulator_link_lost")
        message = self.command_type()
        message.header.frame_id = self.session.run_id
        message.header.stamp = self.rospy.Time.now()
        message.twist.linear.x, message.twist.angular.z = linear, yaw
        self.pub.publish(message)

    def stop(self):
        self.command()
        start = time.monotonic()
        previous = None
        while time.monotonic() - start < 2.0:
            time.sleep(0.06)
            self.command()
            sample = self.read()
            if previous is None:
                previous = sample
            elif sample[0] - previous[0] >= 0.25:
                if (math.dist(previous[2][:2], sample[2][:2]) < 0.015
                        and abs(previous[2][3] - sample[2][3]) < 0.03):
                    return True
                previous = sample
        return False
