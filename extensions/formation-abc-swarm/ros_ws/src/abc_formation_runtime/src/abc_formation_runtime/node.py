"""Independent ROS1 participant action server and measured stop witness."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import signal
import threading
import time
import uuid
import xmlrpc.client

import actionlib
from actionlib_msgs.msg import GoalStatusArray
from geometry_msgs.msg import Twist
from nav_msgs.msg import Odometry
from sensor_msgs.msg import LaserScan
import rospy
import tf
from rosgraph.rosenv import get_master_uri

from abc_formation_runtime.msg import (FormationAction, FormationFeedback, FormationResult,
                                       ParticipantLease, ParticipantState)
from .engine import Participant, StopWindow
from .obstacle_avoidance import LaserFeedback, scan_points
from .protocol import Binding, PROFILE, finite, validated_tf_stamp
from .vendor.feedback import odometry_error


class ShortTransport(xmlrpc.client.Transport):
    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = .7
        return connection


class Runtime:
    def __init__(self, binding):
        self.binding = binding
        self.instance = uuid.uuid4().hex
        self.lock = threading.RLock()
        self.quit = threading.Event()
        self.odom, self.navigation = {}, {}
        self.raw_scan, self.laser = None, LaserFeedback()
        self.peer, self.session, self.handle = None, None, None
        self.peer_commits = {}
        self.finishing = False
        self.token, self.lease_sequence, self.lease_received = None, -1, None
        self.seen = set()
        self.output = None
        self.stop_latch = StopWindow()
        self.sequence, self.last_publish = 0, 0.0
        self.infrastructure = dict(at=-1e9, scene_valid=False, conflict=False, nav_expected=set())
        self.listener = tf.TransformListener()
        self.state_pub = rospy.Publisher(binding.endpoint() + '/state', ParticipantState, queue_size=1, latch=True)
        self.subscribers = []
        for member in binding.raw['members']:
            identity = member['robot_id']
            self.subscribers.append(rospy.Subscriber(member['odom_topic'], Odometry,
                                                     self.odom_cb, identity, queue_size=1))
            self.subscribers.append(rospy.Subscriber(member['navigation_status_topic'], GoalStatusArray,
                                                     self.navigation_cb, identity, queue_size=1))
        self.subscribers.extend([
            rospy.Subscriber(binding.local['scan_topic'], LaserScan, self.scan_cb, queue_size=1),
            rospy.Subscriber(binding.endpoint(binding.peer['robot_id']) + '/state', ParticipantState,
                             self.peer_cb, queue_size=1),
            rospy.Subscriber(binding.endpoint() + '/lease', ParticipantLease, self.lease_cb, queue_size=1)])
        self.server = actionlib.ActionServer(binding.endpoint() + '/execute', FormationAction,
                                             self.goal_cb, self.cancel_cb, auto_start=False)
        self.server.start()
        self.monitor = threading.Thread(target=self.monitor_infrastructure, daemon=True)
        self.monitor.start()

    def monitor_infrastructure(self):
        # ROS master I/O never blocks the wall-clock motion/lease loop.
        master = xmlrpc.client.ServerProxy(get_master_uri(), transport=ShortTransport())
        while not self.quit.is_set():
            try:
                code, _, system = master.getSystemState(rospy.get_name())
                if code != 1:
                    raise RuntimeError('ROS master state unavailable')
                publishers = dict(system[0])
                scene = master.getParam(rospy.get_name(), '/fireclaw/scene_id')
                clock = master.getParam(rospy.get_name(), '/use_sim_time')
                valid = (scene[0] == 1 and scene[2] == self.binding.raw['scene_id']
                         and clock[0] == 1 and clock[2] is True)
                expected, conflict = set(), False
                for member in self.binding.raw['members']:
                    nav_name = member['navigation_status_topic'][:-len('/status')]
                    command_nodes = set(publishers.get(member['cmd_topic'], []))
                    own_nodes = {'/formation_' + hashlib.sha256(member['robot_id'].encode()).hexdigest()[:12]}
                    if command_nodes - own_nodes - {nav_name}:
                        conflict = True
                    if nav_name in command_nodes or member['navigation_status_topic'] in publishers:
                        expected.add(member['robot_id'])
                with self.lock:
                    self.infrastructure = dict(at=time.monotonic(), scene_valid=valid,
                                               conflict=conflict, nav_expected=expected)
            except Exception:
                pass  # Cache expiry makes the control loop stop deterministically.
            self.quit.wait(.4)

    def odom_cb(self, message, identity):
        with self.lock:
            self.odom[identity] = (time.monotonic(), message)

    def navigation_cb(self, message, identity):
        with self.lock:
            self.navigation[identity] = (time.monotonic(), message)

    def scan_cb(self, message):
        with self.lock:
            if self.raw_scan and message.header.stamp <= self.raw_scan[1].header.stamp:
                return
            self.raw_scan = (time.monotonic(), message)

    def laser_observation(self, raw, now, pose):
        with self.lock:
            return self._laser_observation(raw, now, pose)

    def _laser_observation(self, raw, now, pose):
        if raw:
            received, message = raw
            stamp = message.header.stamp.to_sec()
            if self.laser.stamp is None or stamp > self.laser.stamp:
                try:
                    if message.header.frame_id.lstrip('/') != self.binding.local['scan_frame']:
                        raise ValueError('Unexpected laser frame')
                    translation, rotation = self.listener.lookupTransform(
                        self.binding.raw['map_frame'], self.binding.local['scan_frame'], message.header.stamp)
                    if (not all(finite(v) for v in (*translation, *rotation))
                            or abs(sum(v*v for v in rotation) - 1) > .001):
                        raise ValueError('Invalid laser transform')
                    roll, pitch, yaw = tf.transformations.euler_from_quaternion(rotation)
                    if abs(roll) > .05 or abs(pitch) > .05:
                        raise ValueError('Planar laser transform required')
                    points = scan_points(message.ranges, message.angle_min, message.angle_increment,
                        message.range_min, message.range_max, (translation[0], translation[1], yaw))
                    self.laser.accept(stamp, received, points)
                except ValueError:
                    self.laser.accept(stamp, received, (), 'laser_scan_invalid')
                except tf.Exception as exc:
                    # A scan may arrive just before TF for its timestamp. Retry
                    # without renewing the old scan's lease or using a future pose.
                    rospy.logwarn_throttle(1., 'Laser TF pending for %s; stamp=%s; accepted=%s; %s' %
                        (self.binding.local_id, stamp, self.laser.stamp, str(exc)))
        return self.laser.observe(now, rospy.get_time(), pose)

    def peer_cb(self, message):
        if message.robot_id != self.binding.peer['robot_id'] or not message.instance_id:
            return
        age = rospy.get_time() - message.header.stamp.to_sec()
        if not -.1 <= age <= 1.0:
            return
        with self.lock:
            if (self.peer and self.peer['instance_id'] == message.instance_id
                    and message.header.seq <= self.peer['sequence']):
                return
            self.peer = dict(received_at=time.monotonic(), instance_id=message.instance_id,
                sequence=message.header.seq, robot_id=message.robot_id, binding_digest=message.binding_digest,
                operation_id=message.operation_id, goal_digest=message.goal_digest,
                phase=message.phase, reason_code=message.reason_code, ready=message.ready,
                formation_ready=message.formation_ready, done=message.done, stopped=message.stopped)
            if message.phase == 'terminal' and message.stopped:
                self.peer_commits[message.operation_id] = dict(self.peer)
                while len(self.peer_commits) > 32:
                    del self.peer_commits[next(iter(self.peer_commits))]

    def lease_cb(self, message):
        with self.lock:
            if (self.handle is not None and message.participant_token == self.token
                    and message.operation_id == self.session.arguments['operation_id']
                    and message.sequence > self.lease_sequence):
                self.lease_sequence, self.lease_received = message.sequence, time.monotonic()

    def observation(self, now):
        with self.lock:
            odom, nav, infrastructure = dict(self.odom), dict(self.navigation), dict(self.infrastructure)
            raw_scan = self.raw_scan
            # A callback can arrive between the caller's time sample and this
            # snapshot. Sample after copying it so fresh data cannot have a
            # negative wall age. The run loop separately bounds total latency.
            now = time.monotonic()
        poses, stamps, velocities, stop_velocities, odom_ok = [], [], [], [], []
        fault = ''
        for member in self.binding.raw['members']:
            item = odom.get(member['robot_id'])
            valid, velocity, stop_velocity, stamp = False, None, None, 0.0
            if item:
                received, message = item
                stamp = message.header.stamp.to_sec()
                twist = message.twist.twist
                issue = odometry_error(stamp, rospy.get_time(), now - received,
                                        twist.linear.x, twist.angular.z)
                valid = not issue and finite(twist.linear.y) and message.child_frame_id.lstrip('/') == member['base_frame']
                velocity = (twist.linear.x, twist.angular.z)
                stop_velocity = (math.hypot(twist.linear.x, twist.linear.y), twist.angular.z)
                if not valid:
                    fault = 'odometry_unavailable_or_stale'
            else:
                fault = 'odometry_unavailable_or_stale'
            pose = None
            age = None
            try:
                stamp_tf = self.listener.getLatestCommonTime(self.binding.raw['map_frame'], member['base_frame'])
                now_ros = rospy.Time.now()
                age = now_ros.to_sec() - stamp_tf.to_sec()
                query = validated_tf_stamp(stamp_tf, now_ros)
                translation, rotation = self.listener.lookupTransform(
                    self.binding.raw['map_frame'], member['base_frame'], query)
                if not all(finite(v) for v in (*translation, *rotation)):
                    raise ValueError('invalid TF')
                pose = (translation[0], translation[1], tf.transformations.euler_from_quaternion(rotation)[2])
            except (tf.Exception, ValueError) as exc:
                fault = 'tf_unavailable_or_stale'
                rospy.logwarn_throttle(1.0, 'TF feedback rejected for %s; age=%s; %s' %
                                      (member['robot_id'], age, str(exc)))
            poses.append(pose)
            stamps.append(stamp)
            velocities.append(velocity)
            stop_velocities.append(stop_velocity)
            odom_ok.append(valid)
        infrastructure_fresh = now - infrastructure['at'] <= 2.0
        navigation_busy = infrastructure['conflict']
        for member in self.binding.raw['members']:
            identity = member['robot_id']
            item = nav.get(identity)
            if identity in infrastructure['nav_expected'] and (not item or now - item[0] > .75):
                navigation_busy = True
            if item and any(status.status in (0, 1, 6, 7) for status in item[1].status_list):
                navigation_busy = True
        scene_valid = infrastructure_fresh and infrastructure['scene_valid']
        scan = self.laser_observation(raw_scan, now, poses[self.binding.index])
        if not scan['ok']:
            fault = scan['fault']
            if getattr(self, 'handle', None) is not None:
                rospy.logwarn_throttle(1., 'Laser feedback rejected for %s; fault=%s; '
                    'raw_stamp=%s; accepted_stamp=%s; ros_age=%s; wall_age=%s' %
                    (self.binding.local_id, fault, raw_scan[1].header.stamp.to_sec() if raw_scan else None,
                     self.laser.stamp, scan.get('age'),
                     time.monotonic()-self.laser.received if self.laser.received is not None else None))
        return dict(poses=poses, velocities=velocities, stop_velocities=stop_velocities,
            odom_stamps=stamps, odom_ok=odom_ok, fault=fault,
            scan=scan, scan_ok=scan['ok'],
            feedback_ok=all(odom_ok) and all(pose is not None for pose in poses) and
                        scene_valid and not navigation_busy and scan['ok'],
            navigation_busy=navigation_busy, scene_valid=scene_valid)

    def goal_cb(self, handle):
        with self.lock:
            if self.handle is not None or self.output is not None or self.finishing:
                self.reject(handle, 'participant_busy')
                return
            try:
                goal = handle.get_goal()
                pose, q = goal.reference_goal.pose, goal.reference_goal.pose.orientation
                if (abs(q.x) > 1e-8 or abs(q.y) > 1e-8
                        or not all(finite(v) for v in (q.z, q.w))
                        or abs(q.z * q.z + q.w * q.w - 1) > 1e-6):
                    raise ValueError('Planar unit quaternion required')
                arguments = self.binding.goal(dict(operation_id=goal.operation_id,
                    robot_ids=list(goal.robot_ids), profile_id=goal.profile_id,
                    reference_goal=dict(frame_id=goal.reference_goal.header.frame_id,
                        x=pose.position.x, y=pose.position.y, yaw=2 * math.atan2(q.z, q.w))))
                if not re.fullmatch(r'[0-9a-f]{32,64}', goal.participant_token):
                    raise ValueError('Invalid participant lease token')
                if arguments['operation_id'] in self.seen or len(self.seen) >= 4096:
                    raise ValueError('Operation was already submitted or history is full')
                observation = self.observation(time.monotonic())
                if not observation['feedback_ok']:
                    raise ValueError('Participant feedback/scene/navigation is not ready')
                self.session = Participant(self.binding, arguments, time.monotonic())
                self.token, self.lease_sequence, self.lease_received = goal.participant_token, -1, None
                self.seen.add(arguments['operation_id'])
                self.handle = handle
                handle.set_accepted('Waiting for both authorized participants')
            except (TypeError, ValueError, KeyError) as exc:
                self.reject(handle, 'goal_rejected: ' + str(exc))

    @staticmethod
    def reject(handle, reason):
        result = FormationResult(status='failed', reason_code=reason,
                                 runtime_stopped=True, resource_release_safe=True)
        handle.set_rejected(result, reason)

    def cancel_cb(self, handle):
        with self.lock:
            if self.handle and handle.get_goal_id().id == self.handle.get_goal_id().id:
                self.session.request_stop('cancel_requested', time.monotonic())

    def publish_command(self, command):
        if self.output is None:
            self.output = rospy.Publisher(self.binding.local['cmd_topic'], Twist, queue_size=1)
        message = Twist()
        message.linear.x, message.angular.z = command
        self.output.publish(message)

    def publish_state(self, observation):
        self.sequence += 1
        message = ParticipantState()
        message.header.seq, message.header.stamp = self.sequence, rospy.Time.now()
        message.instance_id, message.robot_id = self.instance, self.binding.local_id
        message.binding_digest = self.binding.common_digest
        if self.session:
            state = self.session.state()
            for name in ('operation_id', 'goal_digest', 'phase', 'reason_code', 'ready', 'formation_ready', 'done', 'stopped'):
                setattr(message, name, state[name])
            if self.session.terminal is not None:
                # Preserve the previous outcome/stop witness, but advertise
                # current readiness for a NEW independently authorized goal.
                # A past sensor fault must not freeze readiness after recovery.
                message.ready = (observation['feedback_ok']
                                 and self.session.terminal['resource_release_safe']
                                 and self.output is None and not self.finishing)
        else:
            message.phase, message.ready = 'idle', observation['feedback_ok']
            message.reason_code = ('navigation_conflict' if observation['navigation_busy'] else
                                   'scene_not_validated' if not observation['scene_valid'] else observation['fault'])
        self.state_pub.publish(message)

    def finish(self, observation):
        self.finishing = True
        values = self.session.terminal
        result = FormationResult()
        for key, value in values.items():
            setattr(result, key, value if value is not None else float('nan'))
        pose = observation['poses'][self.binding.index]
        if pose is not None:
            result.final_pose.header.frame_id = self.binding.raw['map_frame']
            result.final_pose.header.stamp = rospy.Time.from_sec(observation['odom_stamps'][self.binding.index])
            result.final_pose.pose.position.x, result.final_pose.pose.position.y = pose[:2]
            result.final_pose.pose.orientation.z, result.final_pose.pose.orientation.w = math.sin(pose[2] / 2), math.cos(pose[2] / 2)
        with self.lock:
            handle, self.handle = self.handle, None
        if values['local_stop_confirmed'] and self.output is not None:
            self.output.unregister()
            self.output = None
        if values['status'] == 'succeeded':
            handle.set_succeeded(result, values['reason_code'])
        elif values['status'] == 'cancelled':
            handle.set_canceled(result, values['reason_code'])
        else:
            handle.set_aborted(result, values['reason_code'])
        self.stop_latch = StopWindow()
        self.finishing = False

    def run(self):
        shutdown_at = None
        try:
            while not rospy.is_shutdown():
                observed_at = time.monotonic()
                observation = self.observation(observed_at)
                feedback_pair, finish = None, False
                with self.lock:
                    # Callbacks may receive a new peer during observation().
                    # Compare its receive time with a time sampled AFTER taking
                    # the state lock, never the earlier observation start time.
                    now = time.monotonic()
                    if self.quit.is_set():
                        if shutdown_at is None:
                            shutdown_at = now
                        if self.handle:
                            self.session.request_stop('runtime_shutdown', now)
                        elif self.output is None:
                            break
                        if now - shutdown_at > PROFILE['stop_timeout'] + 1:
                            break
                    if self.handle:
                        lease_fresh = self.lease_received is not None and now - self.lease_received <= PROFILE['lease_timeout']
                        peer = self.peer
                        if peer and peer.get('operation_id') != self.session.arguments['operation_id']:
                            peer = self.peer_commits.get(self.session.arguments['operation_id'], peer)
                        try:
                            command = self.session.tick(now, observation, peer, lease_fresh)
                        except Exception as exc:
                            rospy.logerr('Formation controller failed: %s', type(exc).__name__)
                            self.session.request_stop('controller_failure', now)
                            command = self.session.tick(now, observation, peer, lease_fresh)
                        actual_now = time.monotonic()
                        if self.session.motion_output_owned and (actual_now - observed_at > .2 or self.lease_received is None
                                or actual_now - self.lease_received > PROFILE['lease_timeout']):
                            self.session.request_stop('client_lease_expired', actual_now)
                            command = (0.0, 0.0)
                        if self.session.motion_output_owned or self.output is not None:
                            self.publish_command(command)
                        feedback = FormationFeedback(operation_id=self.session.arguments['operation_id'],
                            phase=self.session.phase, reason_code=self.session.reason,
                            formation_achieved=self.session.formation_achieved,
                            navigation_goal_reached=self.session.navigation_goal_reached,
                            formation_geometry_ok=self.session.geometry_ok,
                            formation_distance_m=self.session.metrics['formation_distance_m'] if self.session.metrics else float('nan'),
                            formation_distance_error_m=self.session.metrics['formation_distance_error_m'] if self.session.metrics else float('nan'),
                            formation_lateral_error_m=self.session.metrics['formation_lateral_error_m'] if self.session.metrics else float('nan'),
                            goal_distance_m=self.session.goal_distance if self.session.goal_distance is not None else float('nan'),
                            formation_error_m=self.session.front_error if self.session.front_error is not None else float('nan'),
                            peer_ready=bool(self.peer and self.peer.get('ready')),
                            obstacle_avoidance_active=self.session.avoidance_active,
                            obstacle_distance_m=self.session.obstacle_distance,
                            formation_hold=self.session.formation_hold)
                        feedback_pair = (self.handle, feedback)
                        finish = self.session.terminal is not None
                    elif self.output is not None:
                        self.publish_command((0.0, 0.0))
                        i = self.binding.index
                        if self.stop_latch.update(now, observation['odom_stamps'][i],
                                                  observation['stop_velocities'][i], observation['odom_ok'][i]):
                            self.session.stopped = True
                            self.output.unregister()
                            self.output = None
                    if finish or now - self.last_publish >= .09:
                        self.publish_state(observation)
                        self.last_publish = now
                # ActionServer invokes callbacks under its own lock. Never
                # acquire that lock while holding the participant state lock.
                if feedback_pair:
                    feedback_pair[0].publish_feedback(feedback_pair[1])
                if finish:
                    self.finish(observation)
                time.sleep(.05)
        finally:
            self.quit.set()
            if self.output is not None:
                for _ in range(6):
                    self.publish_command((0.0, 0.0))
                    time.sleep(.05)
                self.output.unregister()
            self.state_pub.unregister()
            rospy.signal_shutdown('participant stopped')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binding', type=Path, required=True)
    parser.add_argument('--robot-id', required=True)
    args = parser.parse_args(rospy.myargv()[1:])
    binding = Binding(json.loads(args.binding.read_text()), args.robot_id)
    rospy.init_node(binding.node_name, disable_signals=True)
    runtime = Runtime(binding)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: runtime.quit.set())
    runtime.run()
