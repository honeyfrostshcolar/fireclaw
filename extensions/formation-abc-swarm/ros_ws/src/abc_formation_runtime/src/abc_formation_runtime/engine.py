"""Deterministic participant protocol around a plugin-selected controller.

Time arguments are monotonic wall time. ROS and FireClaw are deliberately absent.
Both independently authorized participants must join the same goal before either
may command motion. Terminal success/cancellation require a shared stop barrier.
"""
from collections import deque
import math

from .protocol import PROFILE, digest
from .obstacle_avoidance import APF, PotentialField
from .controllers import create_controller
from .evaluation import POLICY, TrackingQuality, column_metrics, evaluation_status


def angle(value):
    return math.atan2(math.sin(value), math.cos(value))


def geometry(poses):
    leader, follower = poses
    dx, dy = follower[0] - leader[0], follower[1] - leader[1]
    c, s = math.cos(leader[2]), math.sin(leader[2])
    x, y, yaw = c * dx + s * dy, -s * dx + c * dy, angle(follower[2] - leader[2])
    front_error = math.hypot(x + .1 * math.cos(yaw) + .5, y + .1 * math.sin(yaw))
    return (x, y, yaw), front_error, math.hypot(x + .6, y), math.hypot(dx, dy)


class StopWindow:
    def __init__(self):
        self.samples = deque()
        self.last_stamp = None

    def update(self, now, stamp, velocity, fresh):
        if (not fresh or velocity is None or abs(velocity[0]) >= .008 or abs(velocity[1]) >= .03):
            self.samples.clear()
            self.last_stamp = stamp
            return False
        if self.last_stamp is None or stamp > self.last_stamp:
            self.last_stamp = stamp
            self.samples.append((now, stamp))
        elif stamp < self.last_stamp:
            self.samples.clear()
            self.last_stamp = stamp
            return False
        while len(self.samples) > 2 and now - self.samples[1][0] > PROFILE['stop_window'] + .25:
            self.samples.popleft()
        return len(self.samples) >= 3 and now - self.samples[0][0] >= PROFILE['stop_window']

    @property
    def span(self):
        return self.samples[-1][0] - self.samples[0][0] if len(self.samples) > 1 else 0.0


class Participant:
    def __init__(self, binding, arguments, now):
        self.binding = binding
        self.controller = create_controller(binding.algorithm)
        self.arguments = binding.goal(arguments)
        self.goal_digest = digest(self.arguments)
        goal = self.arguments['reference_goal']
        self.goal_pose = (goal['x'], goal['y'], goal['yaw'])
        self.started = now
        self.phase, self.reason = 'joining', ''
        self.ready = self.formation_ready = self.done = self.stopped = False
        self.peer_seen = self.joint_started = self.motion_output_owned = False
        self.peer_instance = None
        self.formed_since = self.arrived_since = self.stop_started = None
        self.point_phase = None
        self.follower_point_phase = None
        self.final_pose_capture = False
        self.stop_windows = [StopWindow(), StopWindow()]
        self.command = (0.0, 0.0)
        self.front_error = self.axle_error = self.goal_distance = None
        self.terminal = None
        self.avoidance = PotentialField()
        self.avoidance_active = self.formation_hold = False
        self.avoidance_ticks = 0
        self.min_obstacle_distance = math.inf
        self.obstacle_distance = math.inf
        self.blocked_anchor = self.blocked_since = None
        self.forming_best_error = self.forming_progress_at = None
        self.metrics = None
        self.geometry_ok = self.target_ok = False
        self.formation_achieved = self.navigation_goal_reached = False
        self.goal_since = None
        self.quality = TrackingQuality()
        self.process_closed = False

    def update_evaluation(self, now, observation, poses, relative, distance):
        fresh = (relative is not None and all(observation.get('odom_ok', [False, False])))
        self.metrics = column_metrics(relative, distance) if fresh else None
        self.geometry_ok = bool(self.metrics and self.metrics['formation_geometry_ok'])
        self.target_ok = bool(fresh and self.goal_distance <= POLICY['goal_position_tolerance_m']
            and abs(angle(poses[0][2] - self.goal_pose[2])) <= POLICY['goal_yaw_tolerance_rad'])
        if self.phase != 'stopping':
            self.formed_since = (now if self.formed_since is None else self.formed_since) if self.geometry_ok else None
            self.goal_since = (now if self.goal_since is None else self.goal_since) if self.target_ok else None
            self.formation_achieved = (self.formed_since is not None
                and now - self.formed_since >= POLICY['hold_seconds'])
            self.navigation_goal_reached = (self.goal_since is not None
                and now - self.goal_since >= POLICY['hold_seconds'])

    def evaluation(self, stopped=False):
        formation = self.formation_achieved and (self.geometry_ok if stopped else True)
        target = self.navigation_goal_reached and (self.target_ok if stopped else True)
        metrics = self.metrics or dict(formation_distance_m=None, formation_distance_error_m=None,
            formation_lateral_error_m=None, follower_behind=False, formation_geometry_ok=False)
        return dict(formation_achieved=formation, navigation_goal_reached=target,
            evaluation_status=evaluation_status(formation, target, self.quality.passed, stopped),
            **{key: value for key, value in metrics.items() if key != 'process_ok'},
            **self.quality.result())

    def request_stop(self, reason, now):
        if self.terminal is not None:
            return
        # Cancellation/fault arriving before the stop barrier beats completion.
        if self.reason == 'goal_reached' or not self.reason:
            self.reason = reason
        if self.phase != 'stopping':
            self.phase, self.stop_started = 'stopping', now
            self.stop_windows = [StopWindow(), StopWindow()]
        self.command = (0.0, 0.0)

    def matches(self, peer):
        return (peer is not None and peer.get('operation_id') == self.arguments['operation_id']
                and peer.get('goal_digest') == self.goal_digest
                and peer.get('binding_digest') == self.binding.common_digest)

    def tick(self, now, observation, peer=None, lease_fresh=False):
        if self.terminal is not None:
            return self.command
        peer_fresh = peer is not None and 0 <= now - peer.get('received_at', -1e6) <= PROFILE['peer_timeout']
        matches = peer_fresh and self.matches(peer)
        if matches:
            self.peer_seen = True
            instance = peer.get('instance_id')
            if self.peer_instance is not None and self.peer_instance != instance:
                self.request_stop('peer_runtime_restarted', now)
            self.peer_instance = instance
        good = observation.get('feedback_ok', False) and observation.get('scan_ok', False)
        self.ready = bool(good and lease_fresh)
        poses, velocities = observation.get('poses'), observation.get('velocities')
        distance = None
        if poses and all(pose is not None for pose in poses):
            relative, self.front_error, self.axle_error, distance = geometry(poses)
            self.goal_distance = math.hypot(poses[0][0] - self.goal_pose[0], poses[0][1] - self.goal_pose[1])
            if distance < .35:
                self.request_stop('minimum_separation', now)
            if any(not self.binding.inside(pose) for pose in poses):
                self.request_stop('workspace_boundary', now)
        else:
            relative = None
        self.update_evaluation(now, observation, poses, relative, distance)

        if not lease_fresh and now - self.started > 1.0:
            self.request_stop('client_lease_expired', now)
        if now - self.started > PROFILE['task_timeout']:
            self.request_stop('task_deadline_exceeded', now)
        if observation.get('navigation_busy'):
            self.request_stop('navigation_conflict', now)
        if not observation.get('scene_valid', False):
            self.request_stop('scene_not_validated', now)
        if self.phase in ('forming', 'moving'):
            if not good:
                self.request_stop(observation.get('fault') or
                                  ('laser_scan_unavailable' if not observation.get('scan_ok') else 'feedback_unavailable'), now)
            if not peer_fresh:
                self.request_stop('peer_heartbeat_expired', now)
            elif not self.matches(peer):
                self.request_stop('peer_operation_changed', now)
            elif not peer.get('ready') and peer.get('phase') not in ('stopping', 'terminal'):
                self.request_stop('peer_not_ready', now)
        if matches and peer.get('phase') in ('stopping', 'terminal'):
            reason = peer.get('reason_code') or 'peer_stopped'
            if reason == 'goal_reached':
                arrived = good and self.target_ok and self.geometry_ok and self.quality.passed
                self.request_stop('goal_reached' if arrived else 'peer_finished_before_arrival', now)
            else:
                self.request_stop(reason, now)

        if self.phase == 'joining':
            if peer_fresh and peer.get('operation_id') and peer.get('phase') not in ('idle', 'terminal'):
                if peer.get('operation_id') != self.arguments['operation_id']:
                    self.request_stop('peer_busy_with_other_operation', now)
                elif not self.matches(peer):
                    self.request_stop('peer_goal_mismatch', now)
            if now - self.started > PROFILE['join_timeout']:
                self.request_stop('peer_join_timeout', now)
            if self.phase == 'joining' and self.ready and matches and peer.get('ready'):
                self.phase, self.joint_started = 'forming', True
                self.motion_output_owned = True

        if self.phase == 'forming':
            error = (self.metrics['formation_distance_error_m'] + self.metrics['formation_lateral_error_m']
                     + (0. if self.metrics['follower_behind'] else POLICY['distance_m']))
            if self.forming_best_error is None or error < self.forming_best_error - .02:
                self.forming_best_error, self.forming_progress_at = error, now
            elif now - self.forming_progress_at > PROFILE['formation_progress_timeout']:
                self.request_stop('formation_initialization_blocked', now)
            self.formation_ready = self.formation_achieved
            if self.phase == 'forming' and ((self.formation_ready and matches and peer.get('formation_ready'))
                                          or (matches and peer.get('phase') == 'moving')):
                self.phase = 'moving'
                self.follower_point_phase = None

        if self.phase == 'moving' and not self.process_closed:
            # Initial forming and the final dwell are not travel quality data.
            # Waiting at the goal cannot wash out an earlier bad trajectory.
            self.process_closed = self.target_ok
            if not self.process_closed:
                self.quality.observe(now, self.metrics)

        if self.phase in ('forming', 'moving'):
            attractive = None
            if self.binding.index == 0:
                if not self.metrics['process_ok']:
                    self.formation_hold = True
                elif self.geometry_ok:
                    self.formation_hold = False
                if self.phase == 'forming' or self.formation_hold:
                    self.command = (0.0, 0.0)
                else:
                    v, w, self.point_phase = self.controller.pose_velocity(poses[0], self.goal_pose,
                        max_linear=PROFILE['leader_max_linear'], max_angular=PROFILE['leader_max_angular'],
                        position_tolerance=PROFILE['position_tolerance'], yaw_tolerance=PROFILE['yaw_tolerance'],
                        previous_phase=self.point_phase)
                    self.command = (v, w)
                    if self.point_phase in ('aligning', 'approaching'):
                        dx, dy = self.goal_pose[0] - poses[0][0], self.goal_pose[1] - poses[0][1]
                        c, s = math.cos(poses[0][2]), math.sin(poses[0][2])
                        gain = min(.9, PROFILE['leader_max_linear'] / max(1e-6, math.hypot(dx, dy)))
                        attractive = (gain * (c * dx + s * dy), gain * (-s * dx + c * dy))
            else:
                leader_velocity = velocities[0]
                # A stationary leader plus a front-point tracker admits a
                # continuum of axle poses. Capture the actual slot/yaw during
                # initialization and again after arrival; track while travelling.
                if self.phase == 'moving' and self.target_ok:
                    self.final_pose_capture = True
                if self.phase == 'forming' or self.final_pose_capture:
                    x, y, yaw = poses[0]
                    target = (x - .6 * math.cos(yaw), y - .6 * math.sin(yaw), yaw)
                    v, w, self.follower_point_phase = self.controller.pose_velocity(poses[1], target,
                        max_linear=.15, max_angular=.6, position_tolerance=.02, yaw_tolerance=.05,
                        previous_phase=self.follower_point_phase)
                    if self.follower_point_phase in ('aligning', 'approaching'):
                        dx, dy = target[0] - poses[1][0], target[1] - poses[1][1]
                        c, s = math.cos(poses[1][2]), math.sin(poses[1][2])
                        gain = min(.9, .15 / max(1e-6, math.hypot(dx, dy)))
                        attractive = (gain * (c * dx + s * dy), gain * (-s * dx + c * dy))
                else:
                    v, w = self.controller.tracking_velocity(relative, leader_velocity, PROFILE['offset'], .1, .5, .5)
                self.command = (max(-.15, min(.15, v)), max(-.6, min(.6, w)))
            avoidance = self.avoidance.apply(self.command, observation['scan'],
                PROFILE['leader_max_linear'] if self.binding.index == 0 else PROFILE['max_linear'],
                attractive=attractive, forward_only=self.binding.index == 0)
            self.command, self.avoidance_active = avoidance.command, avoidance.active
            self.obstacle_distance = avoidance.min_distance
            self.avoidance_ticks += int(avoidance.active)
            self.min_obstacle_distance = min(self.min_obstacle_distance, avoidance.min_distance)
            if avoidance.emergency:
                self.request_stop('obstacle_too_close', now)
            if avoidance.active:
                pose = poses[self.binding.index]
                if self.blocked_anchor is None or math.hypot(pose[0] - self.blocked_anchor[0], pose[1] - self.blocked_anchor[1]) > .05:
                    self.blocked_anchor, self.blocked_since = pose, now
                elif now - self.blocked_since > APF['blocked_timeout']:
                    self.request_stop('obstacle_avoidance_blocked', now)
            else:
                self.blocked_anchor = self.blocked_since = None
            if self.phase == 'moving':
                self.done = self.formation_achieved and self.navigation_goal_reached
                if self.done and matches and peer.get('done'):
                    self.request_stop('goal_reached' if self.quality.passed
                                      else 'formation_process_out_of_tolerance', now)

        if self.phase == 'stopping':
            self.command = (0.0, 0.0)
            local = self.binding.index
            stationary = []
            for i in range(2):
                stationary.append(self.stop_windows[i].update(now,
                    observation.get('odom_stamps', [0, 0])[i],
                    observation.get('stop_velocities', velocities)[i] if velocities else None,
                    observation.get('odom_ok', [False, False])[i]))
            self.stopped = stationary[local]
            # No matching peer ever joined => this operation could not start it.
            shared_stop = not self.peer_seen or (matches and peer.get('stopped') and
                           peer.get('phase') in ('stopping', 'terminal') and
                           (peer.get('phase') == 'terminal' or all(stationary)))
            confirmed = self.stopped and shared_stop
            if confirmed or now - self.stop_started > PROFILE['stop_timeout']:
                if confirmed and self.reason == 'goal_reached':
                    if not self.geometry_ok:
                        self.reason = 'final_formation_out_of_tolerance'
                    elif not self.target_ok:
                        self.reason = 'goal_pose_out_of_tolerance_after_stop'
                status = ('succeeded' if self.reason == 'goal_reached' else
                          'cancelled' if self.reason == 'cancel_requested' else
                          'timed_out' if self.reason == 'task_deadline_exceeded' else 'failed')
                if not confirmed:
                    status = 'lost'
                self.terminal = dict(status=status, reason_code=self.reason,
                    runtime_stopped=bool(confirmed), resource_release_safe=bool(confirmed),
                    cancellation_acknowledged=bool(confirmed and status in ('cancelled', 'timed_out')),
                    local_stop_confirmed=self.stopped,
                    goal_distance_m=self.goal_distance, formation_error_m=self.front_error,
                    stop_sample_count=len(self.stop_windows[local].samples),
                    stop_observation_seconds=self.stop_windows[local].span,
                    avoidance_active_ticks=self.avoidance_ticks,
                    min_obstacle_distance_m=self.min_obstacle_distance if math.isfinite(self.min_obstacle_distance) else None,
                    **self.evaluation(stopped=bool(confirmed)))
                self.phase = 'terminal'
        return self.command

    def state(self):
        return dict(operation_id=self.arguments['operation_id'], goal_digest=self.goal_digest,
                    binding_digest=self.binding.common_digest, phase=self.phase,
                    reason_code=self.reason, ready=self.ready, formation_ready=self.formation_ready,
                    done=self.done, stopped=self.stopped)
