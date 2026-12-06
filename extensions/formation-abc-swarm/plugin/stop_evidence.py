"""Simulation-only recovery witness; never starts a formation participant."""
from datetime import datetime, timedelta, timezone
import importlib
import math
import threading
import time

from fireclaw_plugin_sdk import RUNTIME_STATIONARITY_EVIDENCE_CLASS
from abc_formation_runtime.engine import StopWindow


class FormationStopEvidence:
    provider_id = 'formation-abc-swarm'
    evidence_class = RUNTIME_STATIONARITY_EVIDENCE_CLASS
    hardware_owned = False

    def __init__(self, backend):
        self.backend = backend
        self.binding = backend.binding

    def _report(self, robot_id, status, details):
        now = datetime.now(timezone.utc)
        return dict(provider_id=self.provider_id, evidence_class=self.evidence_class,
            robot_id=robot_id, status=status, deployment_mode='simulation', dry_run=False,
            observed_at=now.isoformat(), expires_at=(now + timedelta(seconds=15)).isoformat(), details=details)

    def _graph(self, ros):
        code, _, state = ros.get_master().getSystemState()
        if code != 1:
            raise ValueError('ROS master state unavailable')
        publishers, subscribers = dict(state[0]), dict(state[1])
        endpoint = self.binding.endpoint() + '/execute'
        nodes = set(publishers.get(endpoint + '/status', ())) | set(subscribers.get(endpoint + '/goal', ()))
        if nodes - {'/' + self.binding.node_name}:
            raise ValueError('Unexpected formation action server owner')
        lookup = ros.get_master().lookupNode('/' + self.binding.node_name)
        present = bool(nodes or lookup[0] == 1)
        allowed = {ros.get_name(), '/' + self.binding.node_name,
                   self.binding.local['navigation_status_topic'][:-len('/status')]}
        foreign = set(publishers.get(self.binding.local['cmd_topic'], ())) - allowed
        return present, foreign

    def collect_stop_evidence(self, *, robot_id, reason=None):
        if robot_id != self.binding.local_id:
            raise ValueError('Stop witness is bound to the local robot identity')
        details = dict(runtime='ros1_formation', odom_topic=self.binding.local['odom_topic'],
            cmd_vel_topic=self.binding.local['cmd_topic'], reason=reason,
            stationary_samples=0, stop_reasserted=False)
        if not self.backend.execution_lock.acquire(blocking=False):
            return self._report(robot_id, 'unknown', {**details, 'error_code': 'formation_operation_active'})
        handles = []
        try:
            ros = self.backend._prepare()
            if ros.get_param('/use_sim_time', False) is not True:
                raise ValueError('Simulation clock is required')
            twist_type = importlib.import_module('geometry_msgs.msg').Twist
            status_type = importlib.import_module('actionlib_msgs.msg').GoalStatusArray
            state, lock = {}, threading.Lock()
            def on_status(message):
                with lock:
                    state['status'] = (time.monotonic(), message)
            handles.append(ros.Subscriber(self.binding.endpoint() + '/execute/status',
                status_type, on_status, queue_size=10))
            publisher = ros.Publisher(self.binding.local['cmd_topic'], twist_type, queue_size=1)
            handles.append(publisher)
            self.backend.client.cancel_all_goals()
            window, saw_motion = StopWindow(), False
            deadline, graph_at = time.monotonic() + 3., -math.inf
            present = True
            while time.monotonic() < deadline:
                publisher.publish(twist_type())
                details['stop_reasserted'] = True
                now = time.monotonic()
                if now - graph_at >= .15:
                    present, foreign = self._graph(ros)
                    if foreign:
                        return self._report(robot_id, 'unknown', {**details,
                            'error_code': 'unverified_command_publisher', 'publishers': sorted(foreign)})
                    graph_at = now
                with self.backend.lock:
                    odom = self.backend.own_odom
                with lock:
                    status = state.get('status')
                fresh, stamp, velocity = False, 0., None
                if odom:
                    received, message = odom
                    stamp = message.header.stamp.to_sec()
                    twist = message.twist.twist
                    linear = (twist.linear.x, twist.linear.y, twist.linear.z)
                    angular = (twist.angular.x, twist.angular.y, twist.angular.z)
                    finite = all(type(v) in (int, float) and math.isfinite(v) for v in (*linear, *angular, stamp))
                    if finite:
                        velocity = (math.sqrt(sum(v*v for v in linear)), math.sqrt(sum(v*v for v in angular)))
                        fresh = (stamp > 0 and 0 <= now - received <= .5
                            and -.1 <= ros.get_time() - stamp <= .5
                            and message.child_frame_id.lstrip('/') == self.binding.local['base_frame'])
                inactive = not present
                if present and status:
                    received, message = status
                    inactive = (0 <= now - received <= .5 and -.1 <= ros.get_time() - message.header.stamp.to_sec() <= .5
                        and not any(item.status in (0, 1, 6, 7) for item in message.status_list))
                if fresh and velocity and (velocity[0] >= .008 or velocity[1] >= .03):
                    saw_motion = True
                if window.update(now, stamp, velocity, fresh and inactive) and window.span >= .4:
                    details.update(stationary_samples=len(window.samples), observation_seconds=window.span,
                        runtime_presence='present_inactive' if present else 'absent', active_goal_count=0,
                        linear_speed=velocity[0], angular_speed=velocity[1])
                    return self._report(robot_id, 'stopped', details)
                time.sleep(.04)
            return self._report(robot_id, 'moving' if saw_motion else 'unknown',
                {**details, 'error_code': 'robot_motion_observed' if saw_motion else 'stop_evidence_timeout'})
        except Exception as exc:
            return self._report(robot_id, 'unknown', {**details,
                'error_code': 'stop_evidence_collection_failed', 'exception_class': type(exc).__name__})
        finally:
            for handle in handles:
                handle.unregister()
            self.backend.execution_lock.release()
