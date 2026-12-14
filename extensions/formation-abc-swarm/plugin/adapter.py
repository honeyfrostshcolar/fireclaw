"""Trusted, lazy ROS adapter. Importing/registering this module starts nothing."""
from __future__ import annotations

from collections import deque
import importlib
import json
import math
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / 'ros_ws'
for directory in (WORKSPACE / 'src/abc_formation_runtime/src', WORKSPACE / 'devel/lib/python3/dist-packages'):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
from abc_formation_runtime.protocol import Binding, PROFILE_ID, PROFILE, validated_tf_stamp
from abc_formation_runtime.obstacle_avoidance import scan_points
from abc_formation_runtime.evaluation import POLICY, RUNTIME_CONTRACT, RESULT_FIELDS, FEEDBACK_FIELDS
from .coordinator import FormationCoordinator, inspect_deployment


def evaluation_values(message: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    values = {name: getattr(message, name) for name in fields}
    return {name: None if isinstance(value, float) and not math.isfinite(value) else value
            for name, value in values.items()}


def evaluation_message(values: Mapping[str, Any], stopped: bool) -> str:
    parts = ['队形已达标' if values.get('formation_achieved') else '队形尚未达标',
             '领航目标已抵达' if values.get('navigation_goal_reached') else '领航目标尚未抵达',
             '停车已确认' if stopped else '停车尚未确认']
    if values.get('formation_process_passed') is False:
        parts.append('过程误差未达标')
    return '；'.join(parts) + '。'


def result(status: str, reason: str, *, stopped: bool = True, **data: Any) -> dict[str, Any]:
    return dict(status=status, reason_code=reason, runtime_stopped=stopped,
                resource_release_safe=stopped,
                formation_achieved=False, navigation_goal_reached=False,
                evaluation_status='not_evaluated',
                cancellation_acknowledged=stopped and status in {'cancelled', 'timed_out'}, **data)


class Ros1FormationBackend:
    def __init__(self, binding: Binding, *, startup_timeout: float = 15.0,
                 monitor_teams: bool = False, coordinator_config: Mapping[str, Any] | None = None):
        self.binding = binding
        self.startup_timeout = float(startup_timeout)
        self.lock = threading.RLock()
        self.execution_lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.finished = threading.Event()
        self.finished.set()
        self.process: subprocess.Popen | None = None
        self.log: Any = None
        self.ros: Any = None
        self.client: Any = None
        self.states: dict[str, tuple[float, Any]] = {}
        self.own_odom: tuple[float, Any] | None = None
        self.odometry: dict[str, tuple[float, Any]] = {}
        self.scans: dict[str, tuple[float, Any]] = {}
        self.observations: dict[str, tuple[float, Any, str]] = {}
        self.grid_snapshot: tuple[Any, float, bool] | None = None
        self.active: str | None = None
        self.last_result: dict[str, Any] | None = None
        self.uncertain = False
        self.binding_conflicts: set[str] = set()
        self.active_team: tuple[str, ...] = ()
        self.monitor_teams = monitor_teams
        self.coordinator_config = dict(coordinator_config) if coordinator_config else {}
        self._coordinator = FormationCoordinator(binding, self.coordinator_config) if monitor_teams else None
        self.handover_pub: Any = None
        self.advice: dict[str, tuple[float, dict[str, Any]]] = {}
        self.full_advice: dict[str, tuple[float, dict[str, Any]]] = {}

    def _prepare(self) -> Any:
        with self.lock:
            if self.ros is not None:
                return self.ros
            rospy = importlib.import_module('rospy')
            actionlib = importlib.import_module('actionlib')
            messages = importlib.import_module('abc_formation_runtime.msg')
            odometry = importlib.import_module('nav_msgs.msg').Odometry
            laser_scan = importlib.import_module('sensor_msgs.msg').LaserScan
            if not rospy.core.is_initialized():
                rospy.init_node('fireclaw_formation_tools', anonymous=True, disable_signals=True)
            self.client = actionlib.SimpleActionClient(self.binding.endpoint() + '/execute', messages.FormationAction)
            self.lease_pub = rospy.Publisher(self.binding.endpoint() + '/lease', messages.ParticipantLease, queue_size=1)
            self.subscribers = [rospy.Subscriber(self.binding.root + '/leader_advice',
                importlib.import_module('std_msgs.msg').String, self._advice_cb, queue_size=2)]
            if self.monitor_teams:
                occupancy_grid = importlib.import_module('nav_msgs.msg').OccupancyGrid
                map_topic = str(self.coordinator_config.get('map_topic')
                                or self.binding.coordinator.get('map_topic', '/map'))
                self.subscribers.append(rospy.Subscriber(map_topic, occupancy_grid,
                    self._map_cb, queue_size=1, buff_size=8 * 1024 * 1024))
                self.handover_pub = rospy.Publisher(self.binding.root + '/handover',
                    messages.LeaderHandover, queue_size=2)
            for member in self.binding.raw['members']:
                identity = member['robot_id']
                self.subscribers.append(rospy.Subscriber(self.binding.endpoint(identity) + '/state',
                    messages.ParticipantState, self._state_cb, identity, queue_size=1))
                self.subscribers.append(rospy.Subscriber(member['odom_topic'], odometry, self._odom_cb, identity, queue_size=1))
                self.subscribers.append(rospy.Subscriber(member['scan_topic'], laser_scan, self._scan_cb, identity, queue_size=1))
                if self.monitor_teams:
                    self.subscribers.append(rospy.Subscriber(self.binding.endpoint(identity) + '/observation',
                        messages.FormationObservation, self._observation_cb, identity, queue_size=1))
            self.listener = importlib.import_module('tf').TransformListener()
            self.messages, self.ros = messages, rospy
            return rospy

    def _state_cb(self, message: Any, identity: str) -> None:
        if message.robot_id == identity:
            with self.lock:
                if message.binding_digest != self.binding.common_digest:
                    self.binding_conflicts.add(identity)
                    self.states.pop(identity, None)
                    return
                self.states[identity] = (time.monotonic(), message)

    def _odom_cb(self, message: Any, identity: str) -> None:
        with self.lock:
            value = (time.monotonic(), message)
            self.odometry[identity] = value
            if identity == self.binding.local_id:
                self.own_odom = value

    def _fresh_state(self, identity: str | None = None) -> Any:
        with self.lock:
            value = self.states.get(identity or self.binding.local_id)
        return value[1] if value and time.monotonic() - value[0] <= .75 else None

    def _scan_cb(self, message: Any, identity: str) -> None:
        with self.lock:
            old = self.scans.get(identity)
            if not old or message.header.stamp > old[1].header.stamp:
                self.scans[identity] = (time.monotonic(), message)

    def _observation_cb(self, message: Any, identity: str) -> None:
        if (getattr(message, 'binding_digest', '') != self.binding.common_digest
                or getattr(message, 'leader_id', None) != identity):
            return
        op_id = getattr(message, 'operation_id', '')
        if not op_id:
            return
        with self.lock:
            previous = self.observations.get(op_id)
            if previous and (message.handover_epoch < previous[1].handover_epoch
                             or message.header.stamp.to_sec() < previous[1].header.stamp.to_sec()):
                return
            self.observations[op_id] = (time.monotonic(), message, identity)

    def _map_cb(self, message: Any) -> None:
        static = bool(self.coordinator_config.get('static_map',
                      self.binding.coordinator.get('static_map', False)))
        with self.lock:
            self.grid_snapshot = (message, time.monotonic(), static)

    def ros_time(self) -> float:
        return self.ros.get_time() if self.ros is not None else time.monotonic()

    def get_observation(self, operation_id: str | None) -> tuple[float, Any, str] | None:
        if not operation_id:
            return None
        with self.lock:
            return self.observations.get(operation_id)

    def get_grid_snapshot(self) -> tuple[Any, float, bool] | None:
        with self.lock:
            return self.grid_snapshot

    def get_full_advice(self, operation_id: str | None = None) -> dict[str, Any] | None:
        with self.lock:
            now = time.monotonic()
            for op_key, (received, data) in self.full_advice.items():
                if operation_id and op_key != operation_id:
                    continue
                if now - received <= 2.5:
                    return dict(data)
        return None

    def record_coordinator_advice(self, data: Mapping[str, Any]) -> None:
        op_id = data.get('operation_id')
        if not isinstance(op_id, str) or not op_id:
            return
        now = time.monotonic()
        with self.lock:
            self.full_advice[op_id] = (now, dict(data))
            keys = ('status', 'operation_id', 'instance_id', 'goal_digest', 'leader_id', 'robot_ids',
                    'suggested_leader_id', 'stamp', 'history_frames', 'handover_epoch',
                    'handover_locked', 'role_order')
            entry = {k: data[k] for k in keys if k in data}
            self.advice[op_id] = (now, entry)

    def dispatch_handover(self, proposal: Mapping[str, Any], *, mission_elapsed_s: float = 0.0,
                          stage_elapsed_s: float = 0.0, coordinator_id: str = 'mission_agent') -> None:
        if self.handover_pub is None:
            raise RuntimeError('coordinator_handover_publisher_unavailable')
        pose2d = getattr(self, '_pose2d_cls', None) or importlib.import_module('geometry_msgs.msg').Pose2D
        msg = self.messages.LeaderHandover(
            binding_digest=self.binding.common_digest,
            operation_id=proposal['operation_id'],
            goal_digest=proposal['goal_digest'],
            instance_id=coordinator_id,
            proposal_digest=proposal['proposal_digest'],
            from_epoch=int(proposal['from_epoch']),
            handover_epoch=int(proposal['handover_epoch']),
            from_leader_id=proposal['from_leader_id'],
            to_leader_id=proposal['to_leader_id'],
            role_order=list(proposal['role_order']),
            route_poses=[pose2d(float(x), float(y), float(yaw)) for x, y, yaw in proposal['route_poses']],
            map_revision=str(proposal.get('map_revision', '')),
            advice_stamp=float(proposal.get('advice_stamp', 0.)),
            mission_elapsed_s=float(mission_elapsed_s),
            stage_elapsed_s=float(stage_elapsed_s),
        )
        msg.header.frame_id = self.binding.raw['map_frame']
        msg.header.stamp = self.ros.Time.now()
        self.handover_pub.publish(msg)

    def inspect_deployment(self, operation_id: str | None = None) -> dict[str, Any]:
        latest_full = self.get_full_advice(operation_id or self.active)
        sync = None
        if self._coordinator is not None and self.ros is not None:
            try:
                sync = self._coordinator.summarize_team(self, operation_id).get('sync_metrics')
            except Exception:
                sync = None
        return inspect_deployment(self.binding, coordinator_config=self.coordinator_config,
                                  latest_advice=latest_full, sync_metrics=sync)

    def summarize_team(self, operation_id: str | None = None) -> dict[str, Any]:
        if self._coordinator is None:
            raise RuntimeError('coordinator_requires_mission_agent')
        return self._coordinator.summarize_team(self, operation_id)

    def plan_routes(self, operation_id: str | None = None) -> dict[str, Any]:
        if self._coordinator is None:
            raise RuntimeError('coordinator_requires_mission_agent')
        return self._coordinator.plan_routes(self, operation_id)

    def infer_leader(self, operation_id: str | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
        if self._coordinator is None:
            raise RuntimeError('coordinator_requires_mission_agent')
        return self._coordinator.infer_leader(self, operation_id, force_refresh=force_refresh)

    def assign_leader(self, operation_id: str, leader_id: str, *, proposal: Mapping[str, Any] | None = None,
                      role_order: list[str] | None = None,
                      route_poses: list[list[float]] | None = None) -> dict[str, Any]:
        if self._coordinator is None:
            raise RuntimeError('coordinator_requires_mission_agent')
        return self._coordinator.assign_leader(self, operation_id, leader_id, proposal=proposal,
                                               role_order=role_order, route_poses=route_poses)

    def _advice_cb(self, message: Any) -> None:
        """Surface a small, bounded preview only for the current authorized team."""
        if len(message.data) > 65536:
            return
        try:
            data = json.loads(message.data)
        except (ValueError, RecursionError):
            return
        with self.lock:
            if (not isinstance(data, dict) or data.get('leader_id') not in self.binding.robot_ids
                    or data.get('binding_digest') != self.binding.common_digest):
                return
            leader = data['leader_id']
            op_id = data.get('operation_id')
            if data.get('status') == 'unavailable':
                if op_id in self.advice and self.advice[op_id][1]['leader_id'] == leader:
                    self.advice.pop(op_id)
                return
            try:
                team = self.binding.selection(data.get('robot_ids'))
            except ValueError:
                return
            if (data.get('status') != 'advisory' or len(team) != 3 or leader not in team
                    or not isinstance(op_id, str) or not op_id
                    or (not self.monitor_teams and (op_id != self.active
                                                    or tuple(team) != self.active_team))
                    or data.get('suggested_leader_id') not in team
                    or type(data.get('history_frames')) is not int or not 1 <= data['history_frames'] <= 5
                    or type(data.get('stamp')) not in (float, int)
                    or not 0 < data['stamp'] < 1e12):
                return
            if self.monitor_teams:
                self.full_advice[op_id] = time.monotonic(), dict(data)
            keys = ('status', 'operation_id', 'instance_id', 'goal_digest', 'leader_id', 'robot_ids',
                    'suggested_leader_id', 'stamp', 'history_frames')
            entry = {key: data.get(key) for key in keys}
            for optional in ('handover_epoch', 'handover_locked', 'role_order'):
                if optional in data:
                    entry[optional] = data[optional]
            self.advice[op_id] = time.monotonic(), entry

    def _current_advice(self, operation_id: str | None) -> dict[str, Any] | None:
        with self.lock:
            if self.ros is None:
                return None
            matches = []
            for received, data in self.advice.values():
                if ((operation_id and data['operation_id'] != operation_id)
                        or time.monotonic()-received > 2.5 or not -.1 <= self.ros.get_time()-data['stamp'] <= 2.5):
                    continue
                for identity in data['robot_ids']:
                    state = self._fresh_state(identity)
                    state_leader = getattr(state, 'handover_leader_id', '') if state else ''
                    if (not state or not state.ready or state.phase != 'moving'
                            or state.operation_id != data['operation_id'] or state.goal_digest != data['goal_digest']
                            or (state_leader and state_leader != data['leader_id'])
                            or ('handover_epoch' in data and getattr(state, 'handover_epoch', 0) != data['handover_epoch'])
                            or (identity == data['leader_id'] and state.instance_id != data['instance_id'])):
                        break
                else:
                    matches.append(data)
            # Ambiguous concurrent missions require an explicit operation_id.
            if len(matches) == 1:
                return {k: v for k, v in matches[0].items() if k not in ('instance_id', 'goal_digest')}
            return None

    def status(self, operation_id: str | None = None) -> dict[str, Any]:
        state = self._fresh_state()
        advice = self._current_advice(operation_id or self.active)
        if self.monitor_teams and advice:
            return dict(status='observing', operation_id=advice['operation_id'], robot_ids=advice['robot_ids'],
                        leader_id=advice['leader_id'], handover_epoch=advice.get('handover_epoch', 0),
                        role_order=advice.get('role_order', advice['robot_ids']),
                        phase='moving', profile_id=PROFILE_ID, vehicle_profile=self.binding.vehicle.name,
                        leader_advice=advice, runtime='ready')
        if operation_id and operation_id not in {self.active, (self.last_result or {}).get('operation_id')}:
            return dict(status='unknown', operation_id=operation_id)
        return dict(status='running' if self.active else 'idle', robot_id=self.binding.local_id,
            runtime='ready' if state else 'not_started' if self.process is None else 'unavailable',
            phase=state.phase if state else None, operation_id=self.active,
            leader_id=(getattr(state, 'handover_leader_id', '') or None) if state else None,
            handover_epoch=getattr(state, 'handover_epoch', 0) if state else 0,
            handover_state=getattr(state, 'handover_state', 'none') if state else None,
            role_order=list(getattr(state, 'handover_role_order', ())) if state else [],
            profile_id=PROFILE_ID, vehicle_profile=self.binding.vehicle.name, robot_ids=list(self.active_team),
            candidate_ids=list(self.binding.robot_ids), leader_advice=advice,
            requires_stop_recovery=self.uncertain, last_result=self.last_result,
            evaluation_policy=dict(POLICY), evaluation_contract=RUNTIME_CONTRACT)

    def on_robot_event(self, event: Mapping[str, Any]) -> None:
        payload = event.get('payload', {})
        if (event.get('type') == 'resource_admission.recovered' and isinstance(payload, Mapping)
                and payload.get('robot_id') == self.binding.local_id and payload.get('status') == 'recovered'):
            with self.lock:
                if self.active is None and self.finished.is_set():
                    self.uncertain = False

    def candidates(self) -> dict[str, Any]:
        return self._inspect(self.binding.robot_ids, discovery=True)

    def assess(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        goal = self.binding.goal(dict(arguments))
        report = self._inspect(goal['robot_ids'])
        report['reference_goal'] = goal['reference_goal']
        return report

    def _inspect(self, robot_ids, *, discovery: bool = False) -> dict[str, Any]:
        report = dict(advisory=True, profile_id=PROFILE_ID, robot_ids=list(robot_ids),
                      vehicle_profile=self.binding.vehicle.name, leader_limits=vars(self.binding.vehicle.leader).copy(),
                      requires_participant_authorization=True, fixed_order=self.binding.raw.get('fixed_order', False),
                      workspace_bounds=self.binding.raw['workspace_bounds'], spacing_m=POLICY['distance_m'])
        try:
            rospy = self._prepare()
            scene = rospy.get_param('/fireclaw/scene_id', '')
            valid = rospy.get_param('/use_sim_time', False) is True and scene == self.binding.raw['scene_id']
            evidence = []
            deadline = time.monotonic() + 1.0
            while True:
                evidence = self._member_evidence(robot_ids)
                if all(item['fresh'] for item in evidence) or time.monotonic() >= deadline:
                    break
                time.sleep(.05)
            for item in evidence:
                identity = item['robot_id']
                state = self._fresh_state(identity)
                reason = ('binding_mismatch' if identity in self.binding_conflicts else
                          'scene_not_validated' if not valid else
                          'stop_unconfirmed' if identity == self.binding.local_id and self.uncertain else
                          'feedback_unavailable_or_stale' if not item['fresh'] else
                          'participant_busy_or_unready' if state and
                          (state.phase not in ('idle', 'terminal') or not state.ready) else '')
                item.update(eligible=not reason, reason_code=reason or 'eligible_in_validated_scene')
            eligible = [item['robot_id'] for item in evidence if item['eligible']]
            report.update(members=evidence, eligible_ids=eligible, runtime=self.status()['runtime'])
            if discovery:
                return dict(report, status='candidates', scene_valid=valid)
            return dict(report, status='assessed', eligible=len(eligible) == len(robot_ids),
                        reason_code=next((i['reason_code'] for i in evidence if not i['eligible']),
                                         'eligible_in_validated_scene'))
        except Exception as exc:
            return dict(report, status='unavailable', eligible=False, eligible_ids=[],
                        reason_code='ros_runtime_unavailable', error_type=type(exc).__name__)

    def _member_evidence(self, robot_ids=None) -> list[dict[str, Any]]:
        from abc_formation_runtime.vendor.feedback import odometry_error
        evidence = []
        for identity in self.binding.robot_ids if robot_ids is None else robot_ids:
            member = self.binding.members[identity]
            with self.lock:
                odom = self.odometry.get(member['robot_id'])
                scan = self.scans.get(member['robot_id'])
            item = dict(robot_id=member['robot_id'], fresh=False)
            try:
                if odom is None:
                    raise ValueError('No odometry')
                received, message = odom
                velocity = message.twist.twist
                if message.child_frame_id.lstrip('/') != member['base_frame']:
                    raise ValueError('Unexpected odometry frame')
                if odometry_error(message.header.stamp.to_sec(), self.ros.get_time(),
                                  time.monotonic() - received, velocity.linear.x, velocity.angular.z):
                    raise ValueError('Stale odometry')
                stamp = self.listener.getLatestCommonTime(self.binding.raw['map_frame'], member['base_frame'])
                now_stamp = self.ros.Time.now()
                now_ros = now_stamp.to_sec()
                age = now_ros - stamp.to_sec()
                query = validated_tf_stamp(stamp, now_stamp)
                translation, rotation = self.listener.lookupTransform(
                    self.binding.raw['map_frame'], member['base_frame'], query)
                if (not all(math.isfinite(v) for v in (*translation, *rotation))
                        or abs(sum(v*v for v in rotation) - 1) > .001):
                    raise ValueError('Invalid TF')
                qx, qy, qz, qw = rotation
                yaw = math.atan2(2*(qw*qz + qx*qy), 1-2*(qy*qy + qz*qz))
                if scan is None:
                    raise ValueError('No laser scan')
                scan_received, laser = scan
                if (time.monotonic() - scan_received > .5
                        or not -.1 <= now_ros - laser.header.stamp.to_sec() <= .5
                        or laser.header.frame_id.lstrip('/') != member['scan_frame']):
                    raise ValueError('Stale/unexpected laser scan')
                scan_points(laser.ranges, laser.angle_min, laser.angle_increment,
                            laser.range_min, laser.range_max)
                self.listener.lookupTransform(self.binding.raw['map_frame'], member['scan_frame'], laser.header.stamp)
                item.update(fresh=True, frame_id=self.binding.raw['map_frame'],
                            pose=dict(x=translation[0], y=translation[1], yaw=yaw), pose_age_seconds=age,
                            laser_age_seconds=now_ros - laser.header.stamp.to_sec())
                if not self.binding.inside(translation):
                    item['fresh'] = False
                    item['feedback_error'] = 'Pose outside validated workspace'
            except Exception as exc:
                item.update(error_type=type(exc).__name__, feedback_error=str(exc)[:240])
            evidence.append(item)
        return evidence

    def _ensure_ready(self, cancelled: Any) -> None:
        rospy = self._prepare()
        # Give an already running latched state publisher time to connect.
        # Never replace a same-named node whose health/binding is unknown.
        discover_until = time.monotonic() + .4
        while self._fresh_state() is None and time.monotonic() < discover_until:
            if self.binding_conflicts.intersection(self.active_team or (self.binding.local_id,)):
                raise RuntimeError('existing_runtime_binding_mismatch')
            if callable(cancelled) and cancelled():
                raise InterruptedError('cancelled_before_goal')
            time.sleep(.04)
        if self.binding_conflicts.intersection(self.active_team or (self.binding.local_id,)):
            raise RuntimeError('existing_runtime_binding_mismatch')
        state = self._fresh_state()
        if state is None:
            existing = rospy.get_master().lookupNode('/' + self.binding.node_name)
            if existing[0] == 1:
                raise RuntimeError('existing_runtime_not_healthy')
            executable = WORKSPACE / 'devel/lib/abc_formation_runtime/formation_participant.py'
            if not executable.is_file():
                raise RuntimeError('formation_runtime_not_built')
            if self.process is not None:
                if self.process.poll() is None:
                    raise RuntimeError('formation_runtime_heartbeat_missing')
                self.process = None
            ros_home = Path(os.environ.get('ROS_HOME', str(Path.home() / '.ros')))
            directory = ros_home / 'formation' / self.binding.node_name
            directory.mkdir(parents=True, exist_ok=True)
            config = directory / (self.binding.local_digest + '.json')
            config.write_text(json.dumps(self.binding.raw, sort_keys=True) + '\n')
            env = dict(os.environ)
            paths = [str(WORKSPACE / 'devel/lib/python3/dist-packages'),
                     str(WORKSPACE / 'src/abc_formation_runtime/src')]
            env['PYTHONPATH'] = ':'.join(paths + [env.get('PYTHONPATH', '')])
            if self.log is not None:
                self.log.close()
            self.log = (directory / 'runtime.log').open('a')
            self.process = subprocess.Popen(['/usr/bin/python3', str(executable), '--binding', str(config),
                '--robot-id', self.binding.local_id], env=env, stdout=self.log,
                stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if callable(cancelled) and cancelled():
                raise InterruptedError('cancelled_before_goal')
            if self.process is not None and self.process.poll() is not None:
                raise RuntimeError('formation_runtime_exited_during_startup')
            state = self._fresh_state()
            if state and (state.ready or state.phase not in {'idle', 'terminal'}):
                if self.client.wait_for_server(rospy.Duration(.1)):
                    return
            time.sleep(.05)
        state = self._fresh_state()
        raise TimeoutError('formation_runtime_not_ready: ' + (state.reason_code if state else 'heartbeat_missing'))

    def cancel(self, operation_id: str) -> dict[str, Any]:
        with self.lock:
            if self.active != operation_id:
                return dict(status='not_active', operation_id=operation_id)
            self.cancel_event.set()
        return dict(status='cancel_requested', operation_id=operation_id)

    def _remember(self, value: dict[str, Any]) -> dict[str, Any]:
        self.last_result = value
        return value

    def _emergency_stop(self) -> bool:
        """Scoped to this authorized participant, used after runtime loss."""
        rospy = self.ros
        twist_type = importlib.import_module('geometry_msgs.msg').Twist
        publisher = rospy.Publisher(self.binding.local['cmd_topic'], twist_type, queue_size=1)
        samples: deque[tuple[float, float]] = deque()
        last_stamp = None
        deadline = time.monotonic() + 2.5
        confirmed = False
        try:
            while time.monotonic() < deadline:
                publisher.publish(twist_type())
                with self.lock:
                    odom = self.own_odom
                now = time.monotonic()
                if odom:
                    received, message = odom
                    stamp = message.header.stamp.to_sec()
                    velocity = message.twist.twist
                    fresh = (now - received <= .5 and -.1 <= rospy.get_time() - stamp <= .5)
                    stopped = (math.hypot(velocity.linear.x, velocity.linear.y) < .008 and abs(velocity.angular.z) < .03)
                    if fresh and stopped and stamp != last_stamp:
                        samples.append((now, stamp))
                        last_stamp = stamp
                        if len(samples) >= 3 and samples[-1][0] - samples[0][0] >= .4:
                            confirmed = True
                            break
                    elif not fresh or not stopped:
                        samples.clear()
                time.sleep(.05)
        finally:
            publisher.unregister()
        return confirmed

    def execute(self, arguments: Mapping[str, Any], *, feedback_sink: Any = None,
                cancellation_requested: Any = None) -> dict[str, Any]:
        values = self.binding.local_goal(dict(arguments))
        if not self.execution_lock.acquire(blocking=False):
            return result('failed', 'participant_busy')
        sent = False
        self.finished.clear()
        self.cancel_event.clear()
        self.active = values['operation_id']
        self.active_team = tuple(values['robot_ids'])
        try:
            if self.uncertain:
                return self._remember(result('lost', 'previous_stop_unconfirmed', stopped=False, operation_id=self.active))
            cancelled = lambda: self.cancel_event.is_set() or (callable(cancellation_requested) and cancellation_requested())
            self._ensure_ready(cancelled)
            if cancelled():
                return self._remember(result('cancelled', 'cancelled_before_goal', operation_id=self.active))
            goal = self.messages.FormationGoal()
            goal.operation_id, goal.robot_ids, goal.profile_id = self.active, values['robot_ids'], values['profile_id']
            if 'sequence' in values:
                seq = values['sequence']
                goal.sequence_id, goal.stage_index, goal.stage_count = seq['id'], seq['index'], seq['count']
            target = values['reference_goal']
            goal.reference_goal.header.frame_id = target['frame_id']
            goal.reference_goal.header.stamp = self.ros.Time.now()
            goal.reference_goal.pose.position.x, goal.reference_goal.pose.position.y = target['x'], target['y']
            goal.reference_goal.pose.orientation.z, goal.reference_goal.pose.orientation.w = math.sin(target['yaw'] / 2), math.cos(target['yaw'] / 2)
            goal.participant_token = secrets.token_hex(16)
            def feedback(message: Any) -> None:
                if callable(feedback_sink):
                    evaluation = evaluation_values(message, FEEDBACK_FIELDS)
                    feedback_sink(dict(phase=message.phase, operation_id=message.operation_id,
                        reason_code=message.reason_code, message=evaluation_message(evaluation, False),
                        goal_distance_m=message.goal_distance_m if math.isfinite(message.goal_distance_m) else None,
                        formation_error_m=message.formation_error_m if math.isfinite(message.formation_error_m) else None,
                        obstacle_avoidance_active=message.obstacle_avoidance_active,
                        obstacle_distance_m=message.obstacle_distance_m if math.isfinite(message.obstacle_distance_m) else None,
                        formation_hold=message.formation_hold, **evaluation))
            completed, response = threading.Event(), {}
            def done(_status, message):
                response['message'] = message
                completed.set()
            self.client.send_goal(goal, feedback_cb=feedback, done_cb=done)
            sent = True
            sequence, cancel_at, last_lease = 0, None, 0.0
            started = time.monotonic()
            terminal_seen = None
            while not completed.is_set():
                now = time.monotonic()
                # /status may report SUCCEEDED before /result is delivered.
                # Only actionlib's DONE callback certifies result receipt. Use
                # a wall deadline so a paused /clock cannot block this wait.
                if self.client.get_state() in {2, 3, 4, 5, 8, 9}:
                    terminal_seen = now if terminal_seen is None else terminal_seen
                    if now - terminal_seen > 1.0:
                        break
                if now - last_lease >= .1:
                    sequence += 1
                    self.lease_pub.publish(self.messages.ParticipantLease(operation_id=self.active,
                        participant_token=goal.participant_token, sequence=sequence))
                    last_lease = now
                if cancelled() and cancel_at is None:
                    self.client.cancel_goal()
                    cancel_at = now
                runtime_dead = self.process is not None and self.process.poll() is not None
                heartbeat_lost = now - started > 1 and self._fresh_state() is None
                if runtime_dead or heartbeat_lost or (cancel_at is not None and now - cancel_at > 4.5):
                    self.client.cancel_goal()
                    # Stop lease renewal before applying the local fallback.
                    local_stopped = self._emergency_stop()
                    self.uncertain = True
                    return self._remember(result('lost', 'runtime_lost_or_stop_unconfirmed', stopped=False,
                                  local_stop_confirmed=local_stopped, operation_id=self.active))
                time.sleep(.04)
            message = response.get('message')
            if message is None:
                self.client.cancel_goal()
                local_stopped = self._emergency_stop()
                self.uncertain = True
                return self._remember(result('lost', 'action_result_missing', stopped=False, operation_id=self.active,
                              local_stop_confirmed=local_stopped))
            evaluation = evaluation_values(message, RESULT_FIELDS)
            if message.status == 'succeeded' and not all(evaluation[key] for key in
                    ('formation_achieved', 'navigation_goal_reached', 'formation_process_passed')):
                raise RuntimeError('inconsistent_formation_success')
            output = dict(status=message.status, reason_code=message.reason_code,
                runtime_stopped=message.runtime_stopped, resource_release_safe=message.resource_release_safe,
                cancellation_acknowledged=message.cancellation_acknowledged,
                local_stop_confirmed=message.local_stop_confirmed,
                stop_sample_count=message.stop_sample_count, stop_observation_seconds=message.stop_observation_seconds,
                formation_goal_reached=message.status == 'succeeded' and message.runtime_stopped,
                avoidance_active_ticks=message.avoidance_active_ticks,
                min_obstacle_distance_m=message.min_obstacle_distance_m if math.isfinite(message.min_obstacle_distance_m) else None,
                goal_distance_m=message.goal_distance_m if math.isfinite(message.goal_distance_m) else None,
                formation_error_m=message.formation_error_m if math.isfinite(message.formation_error_m) else None,
                operation_id=self.active, profile_id=PROFILE_ID, robot_ids=values['robot_ids'],
                evaluation_policy=dict(POLICY), evaluation_contract=RUNTIME_CONTRACT,
                message=evaluation_message(evaluation, message.runtime_stopped), **evaluation)
            if message.final_pose.header.stamp.to_sec() > 0:
                pose = message.final_pose.pose
                output['pose'] = dict(x=pose.position.x, y=pose.position.y,
                    yaw=2 * math.atan2(pose.orientation.z, pose.orientation.w), frame_id=message.final_pose.header.frame_id)
            self.uncertain = not message.resource_release_safe
            self.last_result = output
            return output
        except InterruptedError:
            return self._remember(result('cancelled', 'cancelled_before_goal', operation_id=self.active))
        except Exception as exc:
            if sent:
                self.uncertain = True
                try:
                    self.client.cancel_goal()
                    self._emergency_stop()
                except Exception:
                    pass
            return self._remember(result('lost' if sent else 'failed', 'formation_backend_error', stopped=not sent,
                          operation_id=self.active, error_type=type(exc).__name__, message=str(exc)[:300]))
        finally:
            with self.lock:
                self.active = None
                self.active_team = ()
                self.advice.clear()
                self.full_advice.clear()
            self.finished.set()
            self.execution_lock.release()

    def close(self) -> None:
        self.cancel_event.set()
        if not self.finished.wait(6):
            return  # The child lease watchdog remains responsible for fail-safe stop.
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(timeout=3)
        if self.log is not None:
            self.log.close()
