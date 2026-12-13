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
    def __init__(self, binding: Binding, *, startup_timeout: float = 15.0):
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
        self.active: str | None = None
        self.last_result: dict[str, Any] | None = None
        self.uncertain = False
        self.binding_conflict = False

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
            self.subscribers = []
            for member in self.binding.raw['members']:
                identity = member['robot_id']
                self.subscribers.append(rospy.Subscriber(self.binding.endpoint(identity) + '/state',
                    messages.ParticipantState, self._state_cb, identity, queue_size=1))
                self.subscribers.append(rospy.Subscriber(member['odom_topic'], odometry, self._odom_cb, identity, queue_size=1))
                self.subscribers.append(rospy.Subscriber(member['scan_topic'], laser_scan, self._scan_cb, identity, queue_size=1))
            self.listener = importlib.import_module('tf').TransformListener()
            self.messages, self.ros = messages, rospy
            return rospy

    def _state_cb(self, message: Any, identity: str) -> None:
        if message.robot_id == identity and message.binding_digest != self.binding.common_digest:
            self.binding_conflict = True
        elif message.robot_id == identity:
            with self.lock:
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

    def status(self, operation_id: str | None = None) -> dict[str, Any]:
        state = self._fresh_state()
        if operation_id and operation_id not in {self.active, (self.last_result or {}).get('operation_id')}:
            return dict(status='unknown', operation_id=operation_id)
        return dict(status='running' if self.active else 'idle', robot_id=self.binding.local_id,
            runtime='ready' if state else 'not_started' if self.process is None else 'unavailable',
            phase=state.phase if state else None, operation_id=self.active,
            profile_id=PROFILE_ID, robot_ids=list(self.binding.robot_ids),
            requires_stop_recovery=self.uncertain, last_result=self.last_result,
            evaluation_policy=dict(POLICY), evaluation_contract=RUNTIME_CONTRACT)

    def on_robot_event(self, event: Mapping[str, Any]) -> None:
        payload = event.get('payload', {})
        if (event.get('type') == 'resource_admission.recovered' and isinstance(payload, Mapping)
                and payload.get('robot_id') == self.binding.local_id and payload.get('status') == 'recovered'):
            with self.lock:
                if self.active is None and self.finished.is_set():
                    self.uncertain = False

    def assess(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        goal = self.binding.goal(dict(arguments))
        try:
            rospy = self._prepare()
            scene = rospy.get_param('/fireclaw/scene_id', '')
            valid = rospy.get_param('/use_sim_time', False) is True and scene == self.binding.raw['scene_id']
            evidence = []
            deadline = time.monotonic() + 1.0
            while True:
                evidence = self._member_evidence()
                if all(item['fresh'] for item in evidence) or time.monotonic() >= deadline:
                    break
                time.sleep(.05)
            live = all(item['fresh'] for item in evidence)
            return dict(status='assessed', eligible=valid and live and not self.uncertain and not self.binding_conflict,
                reason_code='binding_mismatch' if self.binding_conflict else 'scene_not_validated' if not valid else 'feedback_unavailable_or_stale' if not live else 'eligible_in_validated_scene',
                advisory=True, profile_id=PROFILE_ID, reference_goal=goal['reference_goal'],
                robot_ids=list(self.binding.robot_ids), requires_participant_authorization=True,
                members=evidence, runtime=self.status()['runtime'])
        except Exception as exc:
            return dict(status='unavailable', eligible=False, advisory=True,
                        reason_code='ros_runtime_unavailable', error_type=type(exc).__name__)

    def _member_evidence(self) -> list[dict[str, Any]]:
        from abc_formation_runtime.vendor.feedback import odometry_error
        evidence = []
        for member in self.binding.raw['members']:
            with self.lock:
                odom = self.odometry.get(member['robot_id'])
                scan = self.scans.get(member['robot_id'])
            item = dict(robot_id=member['robot_id'], fresh=False)
            try:
                if odom is None:
                    raise ValueError('No odometry')
                received, message = odom
                velocity = message.twist.twist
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
                if not all(math.isfinite(v) for v in (*translation, *rotation)):
                    raise ValueError('Invalid TF')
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
                            pose=dict(x=translation[0], y=translation[1]), pose_age_seconds=age,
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
            if self.binding_conflict:
                raise RuntimeError('existing_runtime_binding_mismatch')
            if callable(cancelled) and cancelled():
                raise InterruptedError('cancelled_before_goal')
            time.sleep(.04)
        if self.binding_conflict:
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
        values = self.binding.goal(dict(arguments))
        if not self.execution_lock.acquire(blocking=False):
            return result('failed', 'participant_busy')
        sent = False
        self.finished.clear()
        self.cancel_event.clear()
        self.active = values['operation_id']
        try:
            if self.uncertain:
                return self._remember(result('lost', 'previous_stop_unconfirmed', stopped=False, operation_id=self.active))
            cancelled = lambda: self.cancel_event.is_set() or (callable(cancellation_requested) and cancellation_requested())
            self._ensure_ready(cancelled)
            if cancelled():
                return self._remember(result('cancelled', 'cancelled_before_goal', operation_id=self.active))
            goal = self.messages.FormationGoal()
            goal.operation_id, goal.robot_ids, goal.profile_id = self.active, values['robot_ids'], values['profile_id']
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
                operation_id=self.active, profile_id=PROFILE_ID, robot_ids=list(self.binding.robot_ids),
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
            self.active = None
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
