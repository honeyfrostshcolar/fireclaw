"""Trusted bindings and bounded task parameters, usable without ROS."""
import hashlib
import json
import math
import re
from .controllers import normalize_algorithm
from .evaluation import POLICY, RUNTIME_CONTRACT


PROFILE_ID = 'column_0_6m'
PROFILE = dict(offset=(-0.6, 0.0), front_distance=0.1, k_x=0.5, k_y=0.5,
               max_linear=0.15, max_angular=0.6, leader_max_linear=0.08,
               leader_max_angular=0.12, position_tolerance=0.04, yaw_tolerance=0.08,
               formation_tolerance=POLICY['distance_tolerance_m'], feedback_timeout=0.5, lease_timeout=0.75,
               peer_timeout=0.75, stop_window=0.4, join_timeout=20.0,
               formation_progress_timeout=20.0,
               stop_timeout=4.0, task_timeout=180.0)
ID_PATTERN = r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,95}'
ROS_PATTERN = r'/(?:[A-Za-z_][A-Za-z0-9_]*)(?:/[A-Za-z_][A-Za-z0-9_]*)*'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def validated_tf_time(stamp, now):
    """Use current-time interpolation when TF arrives just before /clock.

    Keep the existing 0.5s stale limit and 0.1s clock-skew tolerance used by
    odometry_error. Never use a future pose as the current measured pose.
    """
    if (not finite(stamp) or not finite(now) or stamp <= 0 or now <= 0
            or now - stamp > .5 or stamp - now > .1):
        raise ValueError('TF timestamp outside freshness/clock-skew limits')
    return min(stamp, now)


def validated_tf_stamp(stamp, now):
    """Select a validated ROS timestamp without a lossy float round trip.

    Seconds are sufficient for the freshness policy, but the TF query must keep
    the original integer seconds/nanoseconds. Losing even 1 ns can put a query
    outside a single-sample TF buffer during participant startup.
    """
    validated_tf_time(stamp.to_sec(), now.to_sec())
    return stamp if stamp <= now else now


class Binding:
    """One trusted deployment pair; member order fixes leader then follower."""
    def __init__(self, raw, local_robot_id, algorithm=None):
        required = {'group_id', 'scene_id', 'map_frame', 'workspace_bounds', 'members'}
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {'algorithm'}:
            raise ValueError('Invalid formation binding keys')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(raw['group_id'])):
            raise ValueError('group_id must be a ROS name segment')
        for key in ('scene_id', 'map_frame'):
            if not isinstance(raw[key], str) or not raw[key] or len(raw[key]) > 96:
                raise ValueError('Invalid ' + key)
        if raw['map_frame'].startswith('/') or any(c.isspace() for c in raw['map_frame']):
            raise ValueError('map_frame must be an unprefixed TF frame id')
        members = raw['members']
        if not isinstance(members, list) or len(members) != 2:
            raise ValueError('Exactly two configured members are required')
        for member in members:
            if not isinstance(member, dict) or set(member) != {
                    'robot_id', 'base_frame', 'odom_topic', 'cmd_topic', 'navigation_status_topic',
                    'scan_topic', 'scan_frame'}:
                raise ValueError('Invalid member binding')
            if not isinstance(member['robot_id'], str) or not re.fullmatch(ID_PATTERN, member['robot_id']):
                raise ValueError('Invalid robot_id')
            for field in ('base_frame', 'scan_frame'):
                frame = member[field]
                if not isinstance(frame, str) or not re.fullmatch(ROS_PATTERN, '/' + frame):
                    raise ValueError('Invalid ' + field)
            for field in ('odom_topic', 'cmd_topic', 'navigation_status_topic', 'scan_topic'):
                if not isinstance(member[field], str) or not re.fullmatch(ROS_PATTERN, member[field]):
                    raise ValueError('Invalid ROS topic binding: ' + field)
            if not member['navigation_status_topic'].endswith('/status'):
                raise ValueError('navigation_status_topic must end with /status')
        for key in ('robot_id', 'base_frame', 'odom_topic', 'cmd_topic', 'navigation_status_topic', 'scan_topic', 'scan_frame'):
            if members[0][key] == members[1][key]:
                raise ValueError('Members must have distinct ' + key)
        bounds = raw['workspace_bounds']
        if (not isinstance(bounds, list) or len(bounds) != 4 or not all(finite(v) for v in bounds)
                or not bounds[0] < bounds[1] or not bounds[2] < bounds[3]):
            raise ValueError('workspace_bounds must be [xmin, xmax, ymin, ymax]')
        self.raw = json.loads(json.dumps(raw, allow_nan=False))
        self.algorithm = normalize_algorithm(algorithm if algorithm is not None else raw.get('algorithm'))
        self.raw['algorithm'] = self.algorithm
        self.robot_ids = tuple(member['robot_id'] for member in members)
        if local_robot_id not in self.robot_ids:
            raise ValueError('local_robot_id must be one configured member')
        self.local_id = local_robot_id
        self.index = self.robot_ids.index(local_robot_id)
        self.local = self.raw['members'][self.index]
        self.peer = self.raw['members'][1 - self.index]
        self.common_digest = digest(dict(binding=self.raw, controller_profile=PROFILE,
                                         evaluation=POLICY, runtime_contract=RUNTIME_CONTRACT))
        self.local_digest = digest(dict(common_digest=self.common_digest, local_robot_id=local_robot_id))
        self.root = '/formation/' + self.raw['group_id']
        self.node_name = 'formation_' + hashlib.sha256(local_robot_id.encode()).hexdigest()[:12]

    def endpoint(self, robot_id=None):
        identity = robot_id or self.local_id
        if identity not in self.robot_ids:
            raise ValueError('Unknown participant')
        return self.root + '/participant_' + hashlib.sha256(identity.encode()).hexdigest()[:12]

    def inside(self, pose, margin=0.15):
        xmin, xmax, ymin, ymax = self.raw['workspace_bounds']
        return xmin + margin <= pose[0] <= xmax - margin and ymin + margin <= pose[1] <= ymax - margin

    def goal(self, arguments):
        expected = {'operation_id', 'robot_ids', 'profile_id', 'reference_goal'}
        if not isinstance(arguments, dict) or set(arguments) != expected:
            raise ValueError('Expected exactly operation_id, robot_ids, profile_id, reference_goal')
        operation = arguments['operation_id']
        if not isinstance(operation, str) or not re.fullmatch(ID_PATTERN, operation):
            raise ValueError('Invalid operation_id')
        if arguments['robot_ids'] != list(self.robot_ids):
            raise ValueError('robot_ids must match the configured leader/follower order')
        if arguments['profile_id'] != PROFILE_ID:
            raise ValueError('Unknown formation profile')
        goal = arguments['reference_goal']
        if (not isinstance(goal, dict) or set(goal) != {'frame_id', 'x', 'y', 'yaw'}
                or goal['frame_id'] != self.raw['map_frame']
                or not all(finite(goal[key]) for key in ('x', 'y', 'yaw'))
                or abs(goal['yaw']) > math.pi):
            raise ValueError('Expected a finite reference_goal in the configured map frame')
        if not self.inside((goal['x'], goal['y'])):
            raise ValueError('reference_goal is outside the validated workspace')
        slot = (goal['x'] - 0.6 * math.cos(goal['yaw']), goal['y'] - 0.6 * math.sin(goal['yaw']))
        if not self.inside(slot, margin=0.3):
            raise ValueError('Follower target envelope is outside the validated workspace')
        result = dict(operation_id=operation, robot_ids=list(self.robot_ids), profile_id=PROFILE_ID,
                      reference_goal=dict(frame_id=goal['frame_id'], x=float(goal['x']),
                                          y=float(goal['y']), yaw=float(goal['yaw'])))
        return result


def input_schema(binding):
    return dict(type='object', additionalProperties=False,
        required=['operation_id', 'robot_ids', 'profile_id', 'reference_goal'], properties={
            'operation_id': dict(type='string', pattern=ID_PATTERN, maxLength=96),
            'robot_ids': dict(type='array', minItems=2, maxItems=2,
                             items=dict(type='string', enum=list(binding.robot_ids))),
            'profile_id': dict(type='string', enum=[PROFILE_ID]),
            'reference_goal': dict(type='object', additionalProperties=False,
                required=['frame_id', 'x', 'y', 'yaw'], properties={
                    'frame_id': dict(type='string', enum=[binding.raw['map_frame']]),
                    'x': dict(type='number'), 'y': dict(type='number'),
                    'yaw': dict(type='number', minimum=-math.pi, maximum=math.pi)})})
