"""Independent ROS1 participant action server and measured stop witness."""
import argparse
from collections import deque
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
from geometry_msgs.msg import Pose2D, Twist
from nav_msgs.msg import Odometry
from sensor_msgs.msg import LaserScan
from std_msgs.msg import String
import rospy
import tf
from rosgraph.rosenv import get_master_uri

from abc_formation_runtime.msg import (FormationAction, FormationFeedback, FormationResult, FormationObservation,
                                       LeaderHandover, ParticipantLease, ParticipantState)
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
        self.peers, self.session, self.handle = {}, None, None
        self.peer_commits = {}
        self.finishing = False
        self.token, self.lease_sequence, self.lease_received = None, -1, None
        self.seen = set()
        self.output = None
        self.stop_latch = StopWindow()
        self.sequence, self.last_publish = 0, 0.0
        self.infrastructure = dict(at=-1e9, scene_valid=False, conflicts=set(), nav_expected=set())
        self.listener = tf.TransformListener()
        self.state_pub = rospy.Publisher(binding.endpoint() + '/state', ParticipantState, queue_size=1, latch=True)
        self.observation_pub = rospy.Publisher(binding.endpoint() + '/observation', FormationObservation, queue_size=1)
        self.handover_pub = rospy.Publisher(binding.root + '/handover', LeaderHandover, queue_size=2)
        self.sequence_start = None
        self.pending_advice = None
        self.pending_handovers = deque(maxlen=8)
        self.subscribers = []
        for member in binding.raw['members']:
            identity = member['robot_id']
            self.subscribers.append(rospy.Subscriber(member['odom_topic'], Odometry,
                                                     self.odom_cb, identity, queue_size=1))
            self.subscribers.append(rospy.Subscriber(member['navigation_status_topic'], GoalStatusArray,
                                                     self.navigation_cb, identity, queue_size=1))
            if identity != binding.local_id:
                self.subscribers.append(rospy.Subscriber(binding.endpoint(identity) + '/state',
                                                         ParticipantState, self.peer_cb, identity, queue_size=1))
        self.subscribers.extend([
            rospy.Subscriber(binding.local['scan_topic'], LaserScan, self.scan_cb, queue_size=1),
            rospy.Subscriber(binding.endpoint() + '/lease', ParticipantLease, self.lease_cb, queue_size=1),
            rospy.Subscriber(binding.root + '/leader_advice', String, self.advice_cb, queue_size=2),
            rospy.Subscriber(binding.root + '/handover', LeaderHandover, self.handover_cb, queue_size=4)])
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
                expected, conflicts = set(), set()
                for member in self.binding.raw['members']:
                    nav_name = member['navigation_status_topic'][:-len('/status')]
                    command_nodes = set(publishers.get(member['cmd_topic'], []))
                    own_nodes = {'/formation_' + hashlib.sha256(member['robot_id'].encode()).hexdigest()[:12]}
                    if command_nodes - own_nodes - {nav_name}:
                        conflicts.add(member['robot_id'])
                    if nav_name in command_nodes or member['navigation_status_topic'] in publishers:
                        expected.add(member['robot_id'])
                with self.lock:
                    self.infrastructure = dict(at=time.monotonic(), scene_valid=valid,
                                               conflicts=conflicts, nav_expected=expected)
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

    def peer_cb(self, message, identity):
        if message.robot_id != identity or not message.instance_id:
            return
        age = rospy.get_time() - message.header.stamp.to_sec()
        if not -.1 <= age <= 1.0:
            return
        with self.lock:
            previous = self.peers.get(identity)
            if (previous and previous['instance_id'] == message.instance_id
                    and message.header.seq <= previous['sequence']):
                return
            self.peers[identity] = dict(received_at=time.monotonic(), instance_id=message.instance_id,
                sequence=message.header.seq, robot_id=message.robot_id, binding_digest=message.binding_digest,
                operation_id=message.operation_id, goal_digest=message.goal_digest,
                phase=message.phase, reason_code=message.reason_code, ready=message.ready,
                formation_ready=message.formation_ready, done=message.done, stopped=message.stopped,
                handover_epoch=message.handover_epoch, handover_state=message.handover_state,
                handover_target_epoch=message.handover_target_epoch,
                handover_proposal_digest=message.handover_proposal_digest,
                handover_leader_id=message.handover_leader_id,
                handover_role_order=list(message.handover_role_order),
                handover_ready=message.handover_ready)
            if (self.handle and identity in self.session.peer_ids and message.phase == 'terminal'
                    and message.stopped and self.session.matches(self.peers[identity])):
                self.peer_commits[identity] = self.peers[identity]

    def advice_cb(self, message):
        if not self.binding.leader_handover or len(message.data) > 65536:
            return
        try:
            data = json.loads(message.data)
        except (ValueError, RecursionError):
            return
        if (not isinstance(data, dict) or data.get('status') != 'advisory'
                or data.get('binding_digest') != self.binding.common_digest):
            return
        with self.lock:
            self.pending_advice = (time.monotonic(), data)

    def handover_cb(self, message):
        if not self.binding.leader_handover or not message.instance_id:
            return
        config = self.binding.coordinator
        if (config['leader_switch_authority'] == 'coordinator_only'
                and message.instance_id != 'coordinator:' + config['placement']):
            return
        if message.header.frame_id != self.binding.raw['map_frame']:
            return
        age = rospy.get_time() - message.header.stamp.to_sec()
        if not -.1 <= age <= 1.0:
            return
        with self.lock:
            self.pending_handovers.append((time.monotonic(), message))

    def lease_cb(self, message):
        with self.lock:
            if (self.handle is not None and message.participant_token == self.token
                    and message.operation_id == self.session.arguments['operation_id']
                    and message.sequence > self.lease_sequence):
                self.lease_sequence, self.lease_received = message.sequence, time.monotonic()

    def observation(self, robot_ids):
        members = [self.binding.members[r] for r in robot_ids]
        with self.lock:
            odom, nav, infrastructure = dict(self.odom), dict(self.navigation), dict(self.infrastructure)
            raw_scan = self.raw_scan
            # A callback can arrive between the caller's time sample and this
            # snapshot. Sample after copying it so fresh data cannot have a
            # negative wall age. The run loop separately bounds total latency.
            now = time.monotonic()
        poses, stamps, velocities, stop_velocities, odom_ok = [], [], [], [], []
        pose_stamps = []
        fault = ''
        for member in members:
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
            pose_stamps.append(query.to_sec() if pose is not None else 0.)
            stamps.append(stamp)
            velocities.append(velocity)
            stop_velocities.append(stop_velocity)
            odom_ok.append(valid)
        infrastructure_fresh = now - infrastructure['at'] <= 2.0
        navigation_busy = bool(infrastructure['conflicts'].intersection(robot_ids))
        for member in members:
            identity = member['robot_id']
            item = nav.get(identity)
            if identity in infrastructure['nav_expected'] and (not item or now - item[0] > .75):
                navigation_busy = True
            if item and any(status.status in (0, 1, 6, 7) for status in item[1].status_list):
                navigation_busy = True
        scene_valid = infrastructure_fresh and infrastructure['scene_valid']
        scan = self.laser_observation(raw_scan, now, poses[robot_ids.index(self.binding.local_id)])
        if not scan['ok']:
            fault = scan['fault']
            if getattr(self, 'handle', None) is not None:
                rospy.logwarn_throttle(1., 'Laser feedback rejected for %s; fault=%s; '
                    'raw_stamp=%s; accepted_stamp=%s; ros_age=%s; wall_age=%s' %
                    (self.binding.local_id, fault, raw_scan[1].header.stamp.to_sec() if raw_scan else None,
                     self.laser.stamp, scan.get('age'),
                     time.monotonic()-self.laser.received if self.laser.received is not None else None))
        return dict(poses=poses, velocities=velocities, stop_velocities=stop_velocities,
            odom_stamps=stamps, pose_stamps=pose_stamps, odom_ok=odom_ok, fault=fault,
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
                raw = dict(operation_id=goal.operation_id,
                    robot_ids=list(goal.robot_ids), profile_id=goal.profile_id,
                    reference_goal=dict(frame_id=goal.reference_goal.header.frame_id,
                        x=pose.position.x, y=pose.position.y, yaw=2 * math.atan2(q.z, q.w)))
                if goal.sequence_id or goal.stage_index or goal.stage_count:
                    raw['sequence'] = dict(id=goal.sequence_id, index=goal.stage_index, count=goal.stage_count)
                arguments = self.binding.local_goal(raw)
                if not re.fullmatch(r'[0-9a-f]{32,64}', goal.participant_token):
                    raise ValueError('Invalid participant lease token')
                if arguments['operation_id'] in self.seen or len(self.seen) >= 4096:
                    raise ValueError('Operation was already submitted or history is full')
                observation = self.observation(arguments['robot_ids'])
                if not observation['scene_valid'] or observation['navigation_busy']:
                    raise ValueError('Scene not validated or navigation conflict')
                # Idle readiness covers this robot only. A newly started node
                # can still be waiting for a selected peer's first TF/odom.
                # Joining is bounded, never owns motion and advertises ready
                # only after the complete selected snapshot is fresh.
                if not observation['feedback_ok']:
                    rospy.logwarn('Joining with pending team feedback on %s: %s',
                                  self.binding.local_id, observation['fault'])
                self.session = Participant(self.binding, arguments, time.monotonic())
                seq = arguments.get('sequence')
                if not seq or seq['index'] == 0:
                    self.sequence_start = (arguments['operation_id'], self.session.started)
                self.peer_commits.clear()
                self.pending_advice = None
                self.pending_handovers.clear()
                self.token, self.lease_sequence, self.lease_received = goal.participant_token, -1, None
                self.seen.add(arguments['operation_id'])
                self.handle = handle
                handle.set_accepted('Waiting for all selected participants')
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
            for name in ('operation_id', 'goal_digest', 'phase', 'reason_code', 'ready', 'formation_ready', 'done', 'stopped',
                         'handover_epoch', 'handover_state', 'handover_target_epoch', 'handover_proposal_digest',
                         'handover_leader_id', 'handover_role_order', 'handover_ready'):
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

    def publish_observation(self, observation, now):
        # The controller never waits for, or consumes, a policy result.
        session = self.session
        is_leader = getattr(session, 'is_leader', session.index == 0)
        if (not is_leader or len(session.robot_ids) != 3
                or not self.observation_pub.get_num_connections()):
            return
        args = session.arguments
        seq = args.get('sequence', dict(id=args['operation_id'], index=0, count=1))
        goal = args['reference_goal']
        stage_started = getattr(session, 'stage_started', session.started)
        handover_state = getattr(session, 'handover_state', 'none')
        msg = FormationObservation(binding_digest=self.binding.common_digest, goal_digest=session.goal_digest,
            operation_id=args['operation_id'], instance_id=self.instance, robot_ids=list(session.robot_ids),
            leader_id=self.binding.local_id, phase=session.phase, sequence_id=seq['id'],
            leader_relative_slots=(not self.binding.vehicle.legacy_abc
                                   and (session.backing or session.target_ok or handover_state == 'reforming')),
            handover_epoch=getattr(session, 'handover_epoch', 0),
            handover_locked=getattr(session, 'handover_locked', False),
            role_order=list(getattr(session, 'role_robot_ids', session.robot_ids)),
            stage_index=seq['index'], stage_count=seq['count'], stage_elapsed_s=now-stage_started,
            mission_budget_s=seq['count']*PROFILE['task_timeout'], dwell_remaining_s=0.,
            reference_goal=Pose2D(goal['x'], goal['y'], goal['yaw']))
        msg.header.frame_id = self.binding.raw['map_frame']
        msg.header.stamp = rospy.Time.now()
        if self.sequence_start and self.sequence_start[0] == seq['id']:
            msg.mission_elapsed_s = now-self.sequence_start[1]
            msg.valid = (session.phase == 'moving' and session.ready and session.peers_ready
                         and observation['feedback_ok'])
        if msg.valid:
            msg.poses = [Pose2D(*pose) for pose in observation['poses']]
            msg.pose_stamps, msg.odom_stamps = observation['pose_stamps'], observation['odom_stamps']
            msg.linear_speeds, msg.yaw_rates = map(list, zip(*observation['velocities']))
        self.observation_pub.publish(msg)

    def publish_handover(self):
        proposal = self.session.handover_proposal
        if not proposal:
            return
        msg = LeaderHandover(
            binding_digest=self.binding.common_digest,
            operation_id=proposal['operation_id'],
            goal_digest=proposal['goal_digest'],
            instance_id=self.instance,
            proposal_digest=proposal['proposal_digest'],
            from_epoch=proposal['from_epoch'],
            handover_epoch=proposal['handover_epoch'],
            from_leader_id=proposal['from_leader_id'],
            to_leader_id=proposal['to_leader_id'],
            role_order=list(proposal['role_order']),
            route_poses=[Pose2D(x, y, yaw) for x, y, yaw in proposal['route_poses']],
            map_revision=str(proposal.get('map_revision', '')),
            advice_stamp=float(proposal.get('advice_stamp', 0.)),
            mission_elapsed_s=float(proposal.get('mission_elapsed_s', 0.)),
            stage_elapsed_s=float(proposal.get('stage_elapsed_s', 0.)),
        )
        msg.header.frame_id = self.binding.raw['map_frame']
        msg.header.stamp = rospy.Time.now()
        self.handover_pub.publish(msg)

    def _process_handover_inputs(self, observation, now):
        while self.pending_handovers:
            received_at, msg = self.pending_handovers.popleft()
            if not 0 <= now - received_at <= PROFILE['feedback_timeout']:
                continue
            if (msg.binding_digest != self.binding.common_digest
                    or msg.operation_id != self.session.arguments['operation_id']
                    or msg.goal_digest != self.session.goal_digest):
                continue
            proposal = dict(
                binding_digest=msg.binding_digest,
                operation_id=msg.operation_id,
                goal_digest=msg.goal_digest,
                from_epoch=int(msg.from_epoch),
                handover_epoch=int(msg.handover_epoch),
                from_leader_id=msg.from_leader_id,
                to_leader_id=msg.to_leader_id,
                role_order=list(msg.role_order),
                route_poses=[(p.x, p.y, p.theta) for p in msg.route_poses],
                proposal_digest=msg.proposal_digest,
                map_revision=msg.map_revision,
                advice_stamp=msg.advice_stamp,
                mission_elapsed_s=msg.mission_elapsed_s,
                stage_elapsed_s=msg.stage_elapsed_s,
                header_stamp=msg.header.stamp.to_sec(),
            )
            if not self.session.receive_handover_proposal(proposal, observation['poses'], now):
                if self.session.phase == 'stopping':
                    rospy.logwarn('Handover proposal rejected on %s: %s',
                                  self.binding.local_id, self.session.reason)
        if self.pending_advice is not None:
            received_at, data = self.pending_advice
            self.pending_advice = None
            if (self.binding.leader_handover
                    and self.binding.coordinator.get('leader_switch_authority', 'advisory_relay') != 'coordinator_only'
                    and self.session.is_leader
                    and self.session.phase == 'moving' and not self.session.handover_locked
                    and not self.session.target_ok and not self.session.done
                    and observation['feedback_ok'] and self.session.peers_ready
                    and 0 <= now - received_at <= PROFILE['feedback_timeout']
                    and -.1 <= rospy.get_time() - data.get('stamp', -1.) <= 2.0):
                raw_prop = data.get('handover_proposal')
                if (isinstance(raw_prop, dict)
                        and data.get('operation_id') == self.session.arguments['operation_id']
                        and data.get('goal_digest') == self.session.goal_digest
                        and data.get('leader_id') == self.binding.local_id):
                    seq = self.session.arguments.get('sequence', dict(id=self.session.arguments['operation_id']))
                    mission_elapsed = (now - self.sequence_start[1]
                                       if self.sequence_start and self.sequence_start[0] == seq['id']
                                       else now - self.session.stage_started)
                    proposal = dict(raw_prop,
                        binding_digest=self.binding.common_digest,
                        operation_id=self.session.arguments['operation_id'],
                        goal_digest=self.session.goal_digest,
                        mission_elapsed_s=mission_elapsed,
                        stage_elapsed_s=now - self.session.stage_started)
                    try:
                        self.session.propose_handover(proposal, observation['poses'], now)
                    except ValueError as exc:
                        rospy.logwarn_throttle(2., 'Ignoring stale/invalid handover advice: %s', str(exc))

    def finish(self, observation):
        self.finishing = True
        values = self.session.terminal
        result = FormationResult()
        for key, value in values.items():
            setattr(result, key, value if value is not None else float('nan'))
        pose = observation['poses'][self.session.index]
        if pose is not None:
            result.final_pose.header.frame_id = self.binding.raw['map_frame']
            result.final_pose.header.stamp = rospy.Time.from_sec(observation['odom_stamps'][self.session.index])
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
                with self.lock:
                    session = self.session if self.handle or self.output is not None else None
                observation = self.observation(session.robot_ids if session else (self.binding.local_id,))
                feedback_pair, finish = None, False
                with self.lock:
                    # A new goal may have changed the membership and slot order
                    # during TF lookup. Never tick it with the idle/previous poses.
                    if self.handle and session is not self.session:
                        continue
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
                        peers = {r: self.peers.get(r) for r in self.session.peer_ids}
                        if self.session.phase == 'stopping':
                            for identity, commit in self.peer_commits.items():
                                current = peers[identity]
                                if (current and current['instance_id'] == commit['instance_id']
                                        and current['operation_id'] != commit['operation_id']):
                                    peers[identity] = commit
                        before_epoch = self.session.handover_epoch
                        if self.binding.leader_handover:
                            self._process_handover_inputs(observation, now)
                        try:
                            command = self.session.tick(now, observation, peers, lease_fresh)
                        except Exception as exc:
                            rospy.logerr('Formation controller failed: %s', type(exc).__name__)
                            self.session.request_stop('controller_failure', now)
                            command = self.session.tick(now, observation, peers, lease_fresh)
                        if self.session.handover_epoch > before_epoch and self.session.handover_proposal:
                            prop = self.session.handover_proposal
                            if prop.get('mission_elapsed_s', 0.) > 0 and prop.get('stage_elapsed_s', 0.) > 0:
                                elapsed_since = max(0., rospy.get_time() - prop.get('header_stamp', rospy.get_time()))
                                seq = self.session.arguments.get('sequence', dict(id=self.session.arguments['operation_id']))
                                self.sequence_start = (seq['id'], now - (prop['mission_elapsed_s'] + elapsed_since))
                                self.session.stage_started = now - (prop['stage_elapsed_s'] + elapsed_since)
                        if (self.session.phase == 'moving' and self.session.handover_state == 'confirming'
                                and self.session.is_leader and self.session.handover_proposal):
                            self.publish_handover()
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
                            peer_ready=self.session.peers_ready,
                            obstacle_avoidance_active=self.session.avoidance_active,
                            obstacle_distance_m=self.session.obstacle_distance,
                            formation_hold=self.session.formation_hold)
                        feedback_pair = (self.handle, feedback)
                        finish = self.session.terminal is not None
                    elif self.output is not None:
                        self.publish_command((0.0, 0.0))
                        i = self.session.index
                        if self.stop_latch.update(now, observation['odom_stamps'][i],
                                                  observation['stop_velocities'][i], observation['odom_ok'][i]):
                            self.session.stopped = True
                            self.output.unregister()
                            self.output = None
                    if finish or now - self.last_publish >= .09:
                        self.publish_state(observation)
                        if self.handle:
                            try:
                                self.publish_observation(observation, now)
                            except Exception as exc:
                                rospy.logwarn_throttle(5., 'Observation publication failed: %s' % type(exc).__name__)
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
