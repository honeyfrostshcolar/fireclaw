"""Trusted bindings and bounded task parameters, usable without ROS."""
from dataclasses import asdict
import hashlib
import json
import math
import re
from .controllers import normalize_algorithm
from .evaluation import POLICY, RUNTIME_CONTRACT
from .vehicle import ABC, vehicle_from_config


PROFILE_ID = 'column_0_6m'
PROFILE = dict(offset=(-0.6, 0.0), front_distance=0.1, k_x=0.5, k_y=0.5,
               yaw_tolerance=0.08,
               formation_tolerance=POLICY['distance_tolerance_m'], feedback_timeout=0.5, lease_timeout=0.75,
               peer_timeout=0.75, stop_window=0.4, join_timeout=20.0,
               formation_progress_timeout=20.0,
               handover_confirm_timeout=2.0, handover_timeout=25.0,
               stop_timeout=4.0, task_timeout=180.0)
ID_PATTERN = r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,95}'
ROS_PATTERN = r'/(?:[A-Za-z_][A-Za-z0-9_]*)(?:/[A-Za-z_][A-Za-z0-9_]*)*'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def handover_digest(proposal):
    poses = [[round(float(v), 6) for v in pose] for pose in proposal['route_poses']]
    return digest(dict(
        binding_digest=str(proposal['binding_digest']),
        operation_id=str(proposal['operation_id']),
        goal_digest=str(proposal['goal_digest']),
        from_epoch=int(proposal['from_epoch']),
        handover_epoch=int(proposal['handover_epoch']),
        from_leader_id=str(proposal['from_leader_id']),
        to_leader_id=str(proposal['to_leader_id']),
        role_order=[str(r) for r in proposal['role_order']],
        route_poses=poses,
    ))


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


def _normalize_coordinator(raw):
    defaults = dict(placement='mission_agent', leader_switch_authority='advisory_relay',
                    torch_threads=1, map_topic='/map', static_map=False)
    if raw is None:
        return defaults
    allowed = set(defaults) | {'ppo_source', 'checkpoint', 'checkpoint_sha256'}
    if not isinstance(raw, dict) or not set(raw) <= allowed:
        raise ValueError('Invalid coordinator config keys')
    result = dict(defaults)
    if 'placement' in raw:
        if raw['placement'] not in ('mission_agent', 'designated_node'):
            raise ValueError('coordinator.placement must be mission_agent or designated_node')
        result['placement'] = raw['placement']
    if 'leader_switch_authority' in raw:
        if raw['leader_switch_authority'] not in ('advisory_relay', 'coordinator_only'):
            raise ValueError('coordinator.leader_switch_authority must be advisory_relay or coordinator_only')
        result['leader_switch_authority'] = raw['leader_switch_authority']
    if 'torch_threads' in raw:
        threads = raw['torch_threads']
        if type(threads) is not int or not 1 <= threads <= 32:
            raise ValueError('coordinator.torch_threads must be an integer in [1, 32]')
        result['torch_threads'] = threads
    if 'static_map' in raw:
        if not isinstance(raw['static_map'], bool):
            raise ValueError('coordinator.static_map must be boolean')
        result['static_map'] = raw['static_map']
    if 'map_topic' in raw:
        topic = raw['map_topic']
        if not isinstance(topic, str) or not re.fullmatch(ROS_PATTERN, topic):
            raise ValueError('coordinator.map_topic must be a valid ROS topic')
        result['map_topic'] = topic
    for key in ('ppo_source', 'checkpoint'):
        if key in raw:
            value = raw[key]
            if not isinstance(value, str) or len(value) > 512:
                raise ValueError('Invalid coordinator.' + key)
            result[key] = value
    if 'checkpoint_sha256' in raw:
        sha = raw['checkpoint_sha256']
        if not isinstance(sha, str) or (sha and not re.fullmatch(r'[0-9a-f]{64}', sha)):
            raise ValueError('coordinator.checkpoint_sha256 must be empty or 64-hex')
        result['checkpoint_sha256'] = sha
    return result


class Binding:
    """Trusted candidate pool. Each operation selects its own ordered column."""
    def __init__(self, raw, local_robot_id, algorithm=None):
        required = {'group_id', 'scene_id', 'map_frame', 'workspace_bounds', 'members'}
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {
                'algorithm', 'fixed_order', 'vehicle_profile', 'leader_handover', 'coordinator'}:
            raise ValueError('Invalid formation binding keys')
        if not isinstance(raw.get('fixed_order', False), bool):
            raise ValueError('fixed_order must be boolean')
        if not isinstance(raw.get('leader_handover', False), bool):
            raise ValueError('leader_handover must be boolean')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(raw['group_id'])):
            raise ValueError('group_id must be a ROS name segment')
        for key in ('scene_id', 'map_frame'):
            if not isinstance(raw[key], str) or not raw[key] or len(raw[key]) > 96:
                raise ValueError('Invalid ' + key)
        if raw['map_frame'].startswith('/') or any(c.isspace() for c in raw['map_frame']):
            raise ValueError('map_frame must be an unprefixed TF frame id')
        members = raw['members']
        if not isinstance(members, list) or len(members) < 2:
            raise ValueError('At least two configured candidates are required')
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
            if len({member[key] for member in members}) != len(members):
                raise ValueError('Members must have distinct ' + key)
        bounds = raw['workspace_bounds']
        if (not isinstance(bounds, list) or len(bounds) != 4 or not all(finite(v) for v in bounds)
                or not bounds[0] < bounds[1] or not bounds[2] < bounds[3]):
            raise ValueError('workspace_bounds must be [xmin, xmax, ymin, ymax]')
        self.raw = json.loads(json.dumps(raw, allow_nan=False))
        self.leader_handover = bool(self.raw.get('leader_handover', False))
        self.coordinator = _normalize_coordinator(self.raw.get('coordinator'))
        if 'coordinator' in self.raw:
            self.raw['coordinator'] = dict(self.coordinator)
        self.vehicle = vehicle_from_config(raw.get('vehicle_profile', ABC.name))
        self.algorithm = normalize_algorithm(algorithm if algorithm is not None else raw.get('algorithm'))
        self.raw['algorithm'] = self.algorithm
        self.robot_ids = tuple(member['robot_id'] for member in members)
        if local_robot_id not in self.robot_ids:
            raise ValueError('local_robot_id must be one configured member')
        self.local_id = local_robot_id
        self.index = self.robot_ids.index(local_robot_id)
        self.members = {m['robot_id']: m for m in self.raw['members']}
        self.local = self.members[local_robot_id]
        # Only handover authority is shared. Machine-local checkpoint/source
        # paths and CPU thread counts need not exist on any robot.
        shared = dict(self.raw, coordinator={key: self.coordinator[key]
                      for key in ('placement', 'leader_switch_authority')})
        self.common_digest = digest(dict(binding=shared, controller_profile=PROFILE, vehicle=asdict(self.vehicle),
                                         evaluation=POLICY, runtime_contract=RUNTIME_CONTRACT))
        self.local_digest = digest(dict(common_digest=self.common_digest, local_robot_id=local_robot_id,
                                        coordinator=self.coordinator))
        self.root = '/formation/' + self.raw['group_id']
        self.node_name = 'formation_' + hashlib.sha256(local_robot_id.encode()).hexdigest()[:12]

    def endpoint(self, robot_id=None):
        identity = robot_id or self.local_id
        if identity not in self.robot_ids:
            raise ValueError('Unknown participant')
        return self.root + '/participant_' + hashlib.sha256(identity.encode()).hexdigest()[:12]

    def inside(self, pose, margin=0.15):
        xmin, xmax, ymin, ymax = self.raw['workspace_bounds']
        if not self.vehicle.legacy_abc:
            margin = max(margin, self.vehicle.radius_m)
        return xmin + margin <= pose[0] <= xmax - margin and ymin + margin <= pose[1] <= ymax - margin

    def selection(self, robot_ids):
        if (not isinstance(robot_ids, list) or len(robot_ids) < 2
                or not all(isinstance(r, str) and r in self.members for r in robot_ids)
                or len(set(robot_ids)) != len(robot_ids)):
            raise ValueError('robot_ids must select at least two distinct configured candidates')
        if self.raw.get('fixed_order') and robot_ids != [r for r in self.robot_ids if r in robot_ids]:
            raise ValueError('robot_ids must preserve configured order')
        return list(robot_ids)

    def local_goal(self, arguments):
        values = self.goal(arguments)
        if self.local_id not in values['robot_ids']:
            raise ValueError('Local robot is not a selected participant')
        return values

    def goal(self, arguments):
        expected = {'operation_id', 'robot_ids', 'profile_id', 'reference_goal'}
        if not isinstance(arguments, dict) or set(arguments) - {'sequence'} != expected:
            raise ValueError('Expected exactly operation_id, robot_ids, profile_id, reference_goal and optional sequence')
        operation = arguments['operation_id']
        if not isinstance(operation, str) or not re.fullmatch(ID_PATTERN, operation):
            raise ValueError('Invalid operation_id')
        selected = self.selection(arguments['robot_ids'])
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
        for rank, identity in enumerate(selected[1:], 1):
            offset = rank * POLICY['distance_m']
            slot = (goal['x'] - offset * math.cos(goal['yaw']), goal['y'] - offset * math.sin(goal['yaw']))
            if not self.inside(slot, margin=0.3):
                raise ValueError('Follower target envelope is outside the validated workspace: ' + identity)
        result = dict(operation_id=operation, robot_ids=selected, profile_id=PROFILE_ID,
                      reference_goal=dict(frame_id=goal['frame_id'], x=float(goal['x']),
                                          y=float(goal['y']), yaw=float(goal['yaw'])))
        if 'sequence' in arguments:
            seq = arguments['sequence']
            if (len(selected) != 3 or not isinstance(seq, dict) or set(seq) != {'id', 'index', 'count'}
                    or not isinstance(seq['id'], str) or not re.fullmatch(ID_PATTERN, seq['id'])
                    or type(seq['index']) is not int or type(seq['count']) is not int
                    or not 2 <= seq['count'] <= 8 or not 0 <= seq['index'] < seq['count']
                    or (seq['index'] == 0) != (seq['id'] == operation)):
                raise ValueError('Invalid formation sequence metadata')
            result['sequence'] = dict(seq)
        return result


def input_schema(binding, *, execution=False):
    selection = dict(type='array', minItems=2, maxItems=len(binding.robot_ids), uniqueItems=True,
                     items=dict(type='string', enum=list(binding.robot_ids)),
                     description='Choose the team size and members for this task. First ID leads, remaining IDs follow in order.')
    if binding.raw.get('fixed_order'):
        selection['description'] += ' Preserve the relative order in the configured candidate list.'
        if len(binding.robot_ids) == 2:
            selection['enum'] = [list(binding.robot_ids)]
    schema = dict(type='object', additionalProperties=False,
        required=['operation_id', 'robot_ids', 'profile_id', 'reference_goal'], properties={
            'operation_id': dict(type='string', pattern=ID_PATTERN, maxLength=96),
            'robot_ids': selection,
            'profile_id': dict(type='string', enum=[PROFILE_ID]),
            'reference_goal': dict(type='object', additionalProperties=False,
                required=['frame_id', 'x', 'y', 'yaw'], properties={
                    'frame_id': dict(type='string', enum=[binding.raw['map_frame']]),
                    'x': dict(type='number'), 'y': dict(type='number'),
                    'yaw': dict(type='number', minimum=-math.pi, maximum=math.pi)})})
    if execution:
        schema['properties']['sequence'] = dict(type='object', additionalProperties=False,
            required=['id', 'index', 'count'], properties=dict(
                id=dict(type='string', pattern=ID_PATTERN), index=dict(type='integer', minimum=0, maximum=7),
                count=dict(type='integer', minimum=2, maximum=8)))
    return schema
