"""Deterministic participant protocol around a plugin-selected controller.

Time arguments are monotonic wall time. ROS and FireClaw are deliberately absent.
All selected participants must join the same goal before commanding motion.
Terminal success/cancellation require a shared stop barrier.
"""
from collections import deque
from itertools import combinations
import math

from .protocol import PROFILE, digest, handover_digest
from .vehicle import approach_velocity, prefers_reverse, reverse_slot_velocity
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


def team_metrics(links):
    """Report the largest errors, requiring every adjacent link to pass."""
    values = [column_metrics(relative, distance) for relative, _, _, distance in links]
    worst = max(values, key=lambda item: item['formation_distance_error_m'])
    return dict(formation_distance_m=worst['formation_distance_m'],
                formation_distance_error_m=worst['formation_distance_error_m'],
                formation_lateral_error_m=max(item['formation_lateral_error_m'] for item in values),
                follower_behind=all(item['follower_behind'] for item in values),
                formation_geometry_ok=all(item['formation_geometry_ok'] for item in values),
                process_ok=all(item['process_ok'] for item in values))


def _blocking_teammate(start, end, poses, own_index, clearance):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-6:
        return None
    best = None
    best_along = math.inf
    for index, pose in enumerate(poses):
        if index == own_index or pose is None:
            continue
        t = ((pose[0] - start[0]) * dx + (pose[1] - start[1]) * dy) / length_sq
        if not 0.0 < t < 1.0:
            continue
        cx, cy = start[0] + t * dx, start[1] + t * dy
        if math.hypot(pose[0] - cx, pose[1] - cy) < clearance:
            along = t * math.sqrt(length_sq)
            if along < best_along:
                best_along = along
                best = pose[:2]
    return best


def _bypass_waypoint(pose, target, blocker, poses, own_index, binding, side_d):
    dx, dy = target[0] - pose[0], target[1] - pose[1]
    dist = math.hypot(dx, dy)
    if dist <= 1e-6:
        return None
    ux, uy = dx / dist, dy / dist
    candidates = []
    for sign in (1., -1.):
        wx, wy = blocker[0] - sign * side_d * uy, blocker[1] + sign * side_d * ux
        if not binding.inside((wx, wy), margin=.20):
            continue
        clearance = min(math.hypot(wx - p[0], wy - p[1])
                        for k, p in enumerate(poses) if k != own_index and p is not None)
        candidates.append((round(clearance, 2), -math.hypot(wx - pose[0], wy - pose[1]), (wx, wy)))
    if not candidates:
        return None
    return max(candidates)[2]


def _teammate_blocks_segment(start, end, poses, own_index, clearance):
    return _blocking_teammate(start, end, poses, own_index, clearance) is not None


def _route_departure_yaw(route_poses, fallback):
    if not route_poses:
        return fallback
    if len(route_poses) >= 2:
        return route_poses[1][2]
    return route_poses[0][2]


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
        self.arguments = binding.local_goal(arguments)
        self.robot_ids = tuple(self.arguments['robot_ids'])
        self.index = self.robot_ids.index(binding.local_id)
        self.peer_ids = tuple(r for r in self.robot_ids if r != binding.local_id)
        self.role_order = tuple(range(len(self.robot_ids)))
        self.leader_index = self.role_order[0]
        self.goal_digest = digest(self.arguments)
        goal = self.arguments['reference_goal']
        self.goal_pose = (goal['x'], goal['y'], goal['yaw'])
        self.started = self.stage_started = now
        self.phase, self.reason = 'joining', ''
        self.ready = self.formation_ready = self.done = self.stopped = False
        self.joint_started = self.motion_output_owned = self.peers_ready = False
        self.peer_instances = {}
        self.formed_since = self.arrived_since = self.stop_started = None
        self.point_phase = None
        self.follower_point_phase = None
        self.final_pose_capture = False
        self.backing = False
        self.filtered_turn = 0.
        self.last_tracking_time = None
        self.leader_ramp_time = None
        self.stop_windows = [StopWindow() for _ in self.robot_ids]
        self.command = (0.0, 0.0)
        self.front_error = self.axle_error = self.goal_distance = None
        self.terminal = None
        self.vehicle = binding.vehicle
        self.avoidance = PotentialField(self.vehicle.radius_m)
        self.avoidance_active = self.formation_hold = False
        self.leader_ramp_time = None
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
        self.handover_epoch = 0
        self.handover_state = 'none'
        self.awaiting_peer_release = False
        self.handover_target_epoch = 0
        self.handover_proposal = None
        self.handover_proposal_digest = ''
        self.handover_started = None
        self.handover_joint_committed = False
        self.handover_ready = False
        self.handover_formed_since = None
        self.handover_reform_best_error = self.handover_reform_progress_at = None
        self.reforming_yaw = self.goal_pose[2]
        self.installed_route = ()
        self.route_index = 0
        self.leader_history = []

    @property
    def is_leader(self):
        return self.index == self.leader_index

    @property
    def rank(self):
        return self.role_order.index(self.index)

    @property
    def predecessor_index(self):
        return self.role_order[self.rank - 1]

    @property
    def leader_id(self):
        return self.robot_ids[self.leader_index]

    @property
    def role_robot_ids(self):
        return tuple(self.robot_ids[i] for i in self.role_order)

    @property
    def handover_locked(self):
        return self.handover_state != 'none' or self.awaiting_peer_release

    @property
    def limits(self):
        return self.vehicle.leader if self.is_leader else self.vehicle.follower

    def update_evaluation(self, now, poses, links, odom_ok):
        fresh = bool(links and len(odom_ok) == len(self.robot_ids) and all(odom_ok))
        self.metrics = team_metrics(links) if fresh else None
        if fresh and not self.vehicle.legacy_abc:
            # The training task requires each axle and heading to settle in
            # its own slot. Retain the existing adjacent-link criteria too.
            x, y, yaw = poses[self.leader_index]
            spacing = POLICY['distance_m']
            settled = all(
                math.hypot(px-x+rank*spacing*math.cos(yaw), py-y+rank*spacing*math.sin(yaw))
                <= self.vehicle.formation_tolerance_m
                and abs(angle(theta-yaw)) <= self.vehicle.formation_yaw_tolerance_rad
                for rank, idx in enumerate(self.role_order[1:], 1)
                for px, py, theta in (poses[idx],))
            self.metrics['formation_geometry_ok'] &= settled
        self.geometry_ok = bool(self.metrics and self.metrics['formation_geometry_ok'])
        self.target_ok = bool(fresh and self.goal_distance <= POLICY['goal_position_tolerance_m']
            and abs(angle(poses[self.leader_index][2] - self.goal_pose[2])) <= POLICY['goal_yaw_tolerance_rad'])
        if self.phase != 'stopping' and self.handover_state == 'none':
            self.formed_since = (now if self.formed_since is None else self.formed_since) if self.geometry_ok else None
            self.goal_since = (now if self.goal_since is None else self.goal_since) if self.target_ok else None
            self.formation_achieved = (self.formed_since is not None
                and now - self.formed_since >= POLICY['hold_seconds'])
            self.navigation_goal_reached = (self.goal_since is not None
                and now - self.goal_since >= POLICY['hold_seconds'])
        elif self.handover_state != 'none':
            self.formed_since = self.goal_since = None
            self.formation_achieved = self.navigation_goal_reached = False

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
            self.stop_windows = [StopWindow() for _ in self.robot_ids]
        self.command = (0.0, 0.0)

    def validate_handover_proposal(self, proposal, poses):
        if (not self.binding.leader_handover or len(self.robot_ids) != 3
                or self.phase != 'moving' or self.terminal is not None):
            raise ValueError('handover_not_allowed')
        if self.target_ok or self.done or self.handover_locked:
            raise ValueError('handover_locked_or_at_goal')
        if not isinstance(proposal, dict):
            raise ValueError('invalid_handover_proposal')
        if (proposal.get('binding_digest') != self.binding.common_digest
                or proposal.get('operation_id') != self.arguments['operation_id']
                or proposal.get('goal_digest') != self.goal_digest):
            raise ValueError('handover_binding_mismatch')
        from_epoch = proposal.get('from_epoch')
        to_epoch = proposal.get('handover_epoch')
        if (type(from_epoch) is not int or type(to_epoch) is not int
                or from_epoch != self.handover_epoch or to_epoch != self.handover_epoch + 1):
            raise ValueError('handover_epoch_mismatch')
        from_leader = proposal.get('from_leader_id')
        to_leader = proposal.get('to_leader_id')
        if (from_leader != self.leader_id or to_leader not in self.robot_ids
                or to_leader == self.leader_id):
            raise ValueError('handover_leader_invalid')
        role_order = proposal.get('role_order')
        if (not isinstance(role_order, (list, tuple)) or len(role_order) != len(self.robot_ids)
                or set(role_order) != set(self.robot_ids) or role_order[0] != to_leader):
            raise ValueError('handover_role_order_invalid')
        raw_route = proposal.get('route_poses')
        if not isinstance(raw_route, (list, tuple)) or not 1 <= len(raw_route) <= 512:
            raise ValueError('handover_route_empty')
        route_poses = []
        for item in raw_route:
            if not isinstance(item, (list, tuple)) or len(item) != 3 or not all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in item):
                raise ValueError('handover_route_invalid_pose')
            pose = (float(item[0]), float(item[1]), float(item[2]))
            if not self.binding.inside(pose[:2]):
                raise ValueError('handover_route_outside_workspace')
            route_poses.append(pose)
        if not poses or len(poses) != len(self.robot_ids) or any(p is None for p in poses):
            raise ValueError('handover_poses_unavailable')
        to_index = self.robot_ids.index(to_leader)
        start_tolerance = max(.45, self.vehicle.formation_tolerance_m + .25)
        if math.hypot(route_poses[0][0] - poses[to_index][0], route_poses[0][1] - poses[to_index][1]) > start_tolerance:
            raise ValueError('handover_route_start_mismatch')
        end_pose = route_poses[-1]
        if (math.hypot(end_pose[0] - self.goal_pose[0], end_pose[1] - self.goal_pose[1])
                > max(self.vehicle.waypoint_tolerance_m, .10)
                or abs(angle(end_pose[2] - self.goal_pose[2])) > max(PROFILE['yaw_tolerance'], .15)):
            raise ValueError('handover_route_goal_mismatch')
        if any(math.hypot(b[0] - a[0], b[1] - a[1]) > 10.0 for a, b in zip(route_poses, route_poses[1:])):
            raise ValueError('handover_route_discontinuous')
        for rank in range(1, len(self.robot_ids)):
            slot = (end_pose[0] - rank * POLICY['distance_m'] * math.cos(end_pose[2]),
                    end_pose[1] - rank * POLICY['distance_m'] * math.sin(end_pose[2]))
            if not self.binding.inside(slot, margin=.15):
                raise ValueError('handover_terminal_slots_outside_workspace')
        normalized = dict(
            binding_digest=self.binding.common_digest,
            operation_id=self.arguments['operation_id'],
            goal_digest=self.goal_digest,
            from_epoch=from_epoch,
            handover_epoch=to_epoch,
            from_leader_id=from_leader,
            to_leader_id=to_leader,
            role_order=tuple(str(r) for r in role_order),
            route_poses=tuple(route_poses),
        )
        expected_digest = handover_digest(normalized)
        if proposal.get('proposal_digest') and proposal['proposal_digest'] != expected_digest:
            raise ValueError('handover_digest_mismatch')
        normalized['proposal_digest'] = expected_digest
        for key in ('map_revision', 'advice_stamp', 'mission_elapsed_s', 'stage_elapsed_s'):
            if key in proposal:
                normalized[key] = proposal[key]
        return normalized

    def propose_handover(self, proposal, poses, now):
        normalized = self.validate_handover_proposal(proposal, poses)
        self.handover_state = 'confirming'
        self.handover_target_epoch = normalized['handover_epoch']
        self.handover_proposal = normalized
        self.handover_proposal_digest = normalized['proposal_digest']
        self.handover_started = now
        self.handover_ready = False
        self.handover_joint_committed = False
        return normalized

    def receive_handover_proposal(self, proposal, poses, now):
        if self.terminal is not None or self.phase == 'stopping':
            return False
        epoch = proposal.get('handover_epoch') if isinstance(proposal, dict) else None
        if isinstance(epoch, int) and not isinstance(epoch, bool) and epoch <= self.handover_epoch:
            return False
        if self.handover_state == 'confirming':
            if (isinstance(proposal, dict) and epoch == self.handover_target_epoch
                    and proposal.get('proposal_digest') == self.handover_proposal_digest):
                return True
            self.request_stop('handover_proposal_conflict', now)
            return False
        if self.handover_state == 'reforming':
            self.request_stop('handover_proposal_conflict', now)
            return False
        try:
            self.propose_handover(proposal, poses, now)
            return True
        except ValueError:
            self.request_stop('handover_route_invalid', now)
            return False

    def _commit_handover(self, poses, now):
        proposal = self.handover_proposal
        self.handover_epoch = proposal['handover_epoch']
        self.handover_target_epoch = 0
        self.role_order = tuple(self.robot_ids.index(r) for r in proposal['role_order'])
        self.leader_index = self.role_order[0]
        self.installed_route = proposal['route_poses']
        self.route_index = 0
        self.reforming_yaw = _route_departure_yaw(self.installed_route, poses[self.leader_index][2])
        self.leader_history = [poses[self.leader_index]]
        self.point_phase = None
        self.follower_point_phase = None
        self.filtered_turn = 0.
        self.last_tracking_time = None
        self.leader_ramp_time = None
        self.final_pose_capture = False
        self.formation_hold = False
        self.backing = False
        self.formed_since = self.goal_since = None
        self.formation_achieved = self.navigation_goal_reached = False
        self.blocked_anchor = self.blocked_since = None
        self.handover_state = 'reforming'
        self.handover_started = now
        self.handover_joint_committed = False
        self.handover_ready = False
        self.handover_formed_since = None
        self.handover_reform_best_error = None
        self.handover_reform_progress_at = now

    def _complete_handover(self, poses, now):
        self.handover_state = 'none'
        # Announce our release first. Ready peers can still be reforming until
        # their next tick, so the new leader must not open another epoch yet.
        self.awaiting_peer_release = self.is_leader
        self.handover_proposal = None
        self.handover_proposal_digest = ''
        self.handover_started = None
        self.handover_joint_committed = False
        self.handover_ready = False
        self.handover_formed_since = None
        self.handover_reform_best_error = self.handover_reform_progress_at = None
        self.point_phase = None
        self.follower_point_phase = None
        self.filtered_turn = 0.
        self.last_tracking_time = None
        self.leader_ramp_time = None
        self.final_pose_capture = False
        self.formation_hold = False
        self.leader_history = [poses[self.leader_index]]
        leader_pose = poses[self.leader_index]
        while self.route_index < len(self.installed_route) - 1:
            wp = self.installed_route[self.route_index]
            nxt = self.installed_route[self.route_index + 1]
            in_place = math.hypot(nxt[0] - wp[0], nxt[1] - wp[1]) < 1e-4
            if (math.hypot(leader_pose[0] - wp[0], leader_pose[1] - wp[1]) <= self.vehicle.waypoint_tolerance_m
                    and (not in_place or abs(angle(wp[2] - leader_pose[2])) <= PROFILE['yaw_tolerance'])):
                self.route_index += 1
            else:
                break
        target_wp = self.installed_route[self.route_index] if self.installed_route else self.goal_pose
        self.backing = prefers_reverse(leader_pose, target_wp, self.vehicle.leader)

    def matches(self, peer):
        return (peer is not None and peer.get('operation_id') == self.arguments['operation_id']
                and peer.get('goal_digest') == self.goal_digest
                and peer.get('binding_digest') == self.binding.common_digest)

    def _check_peers(self, now, peers):
        """Only a fresh, identity-bound state from this exact operation counts."""
        matched = {}
        for identity in self.peer_ids:
            peer = peers.get(identity)
            fresh = (peer is not None and peer.get('robot_id', identity) == identity
                     and 0 <= now - peer.get('received_at', -1e6) <= PROFILE['peer_timeout'])
            if not fresh:
                if self.phase in ('forming', 'moving'):
                    self.request_stop('peer_heartbeat_expired', now)
                continue
            if not self.matches(peer):
                if self.phase in ('forming', 'moving'):
                    self.request_stop('peer_operation_changed', now)
                elif self.phase == 'joining' and peer.get('operation_id') and peer.get('phase') not in ('idle', 'terminal'):
                    self.request_stop('peer_busy_with_other_operation' if
                        peer['operation_id'] != self.arguments['operation_id'] else 'peer_goal_mismatch', now)
                continue
            instance = peer.get('instance_id')
            if not instance or self.peer_instances.setdefault(identity, instance) != instance:
                self.request_stop('peer_runtime_restarted', now)
                continue
            if (self.phase in ('forming', 'moving') and not peer.get('ready')
                    and peer.get('phase') not in ('stopping', 'terminal')):
                self.request_stop('peer_not_ready', now)
            matched[identity] = peer
        self.peers_ready = (len(matched) == len(self.peer_ids)
                            and all(p.get('ready') and p.get('phase') in ('joining', 'forming', 'moving')
                                    for p in matched.values()))
        return matched

    def tick(self, now, observation, peer=None, lease_fresh=False):
        if self.terminal is not None:
            return self.command
        # Legacy two-robot callers pass the single peer state directly.
        peers = peer or {}
        if len(self.peer_ids) == 1 and 'goal_digest' in peers and 'phase' in peers:
            peers = {self.peer_ids[0]: peers}
        matched = self._check_peers(now, peers)
        poses, velocities = observation.get('poses'), observation.get('velocities')
        odom_ok = observation.get('odom_ok', ())
        links = []
        if poses and len(poses) == len(self.robot_ids) and all(pose is not None for pose in poses):
            links = [geometry((poses[a], poses[b])) for a, b in zip(self.role_order, self.role_order[1:])]
            self.front_error = max(link[1] for link in links)
            self.axle_error = max(link[2] for link in links)
            self.goal_distance = math.hypot(poses[self.leader_index][0] - self.goal_pose[0],
                                            poses[self.leader_index][1] - self.goal_pose[1])
            if any(math.hypot(a[0]-b[0], a[1]-b[1]) < max(.35, 2*self.vehicle.radius_m)
                   for a, b in combinations(poses, 2)):
                self.request_stop('minimum_separation', now)
            if any(not self.binding.inside(pose) for pose in poses):
                self.request_stop('workspace_boundary', now)
        self.update_evaluation(now, poses, links, odom_ok)
        good = (observation.get('feedback_ok', False) and observation.get('scan_ok', False)
                and self.metrics is not None and velocities and len(velocities) == len(self.robot_ids)
                and all(v is not None for v in velocities))
        self.ready = bool(good and lease_fresh)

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
        for other in matched.values():
            if other.get('phase') not in ('stopping', 'terminal'):
                continue
            reason = other.get('reason_code') or 'peer_stopped'
            if reason == 'goal_reached':
                arrived = self.joint_started and good and self.target_ok and self.geometry_ok and self.quality.passed
                self.request_stop('goal_reached' if arrived else 'peer_finished_before_arrival', now)
            else:
                self.request_stop(reason, now)

        if self.phase == 'joining':
            if now - self.started > PROFILE['join_timeout']:
                self.request_stop('peer_join_timeout' if good else
                                  observation.get('fault') or 'feedback_unavailable', now)
            if self.phase == 'joining' and self.ready and self.peers_ready:
                self.phase = 'forming'

        # Observing every lease locally does not imply bidirectional visibility.
        # Wait for peers to acknowledge the same complete roster before taking
        # even the zero-velocity publisher. A one-way link cannot pass this gate.
        if self.phase in ('forming', 'moving'):
            if not self.peers_ready or any(p.get('phase') == 'joining' for p in matched.values()):
                if self.joint_started:
                    self.request_stop('peer_not_ready', now)
                elif now - self.started > PROFILE['join_timeout']:
                    self.request_stop('peer_join_timeout', now)
                else:
                    self.command = (0., 0.)
                    return self.command
            else:
                self.joint_started = self.motion_output_owned = True

        if self.phase == 'forming':
            error = (self.metrics['formation_distance_error_m'] + self.metrics['formation_lateral_error_m']
                     + (0. if self.metrics['follower_behind'] else POLICY['distance_m']))
            if self.forming_best_error is None or error < self.forming_best_error - .02:
                self.forming_best_error, self.forming_progress_at = error, now
            elif now - self.forming_progress_at > PROFILE['formation_progress_timeout']:
                self.request_stop('formation_initialization_blocked', now)
            self.formation_ready = self.formation_achieved
            if self.phase == 'forming' and self.peers_ready and (
                    (self.formation_ready and all(p.get('formation_ready') for p in matched.values()))
                    or all(p.get('phase') == 'moving' for p in matched.values())):
                self.phase = 'moving'
                self.backing = prefers_reverse(poses[self.leader_index], self.goal_pose, self.vehicle.leader)
                self.follower_point_phase = None
                self.leader_history = [poses[self.leader_index]]

        if self.phase == 'moving':
            if self.handover_state == 'none':
                if any(p.get('handover_epoch', 0) > self.handover_epoch for p in matched.values()):
                    self.request_stop('handover_state_inconsistent', now)
                elif self.awaiting_peer_release and self.peers_ready:
                    self.awaiting_peer_release = not all(
                        p.get('phase') == 'moving' and p.get('handover_state') == 'none'
                        and p.get('handover_epoch') == self.handover_epoch
                        and p.get('handover_leader_id') == self.leader_id
                        and tuple(p.get('handover_role_order', ())) == self.role_robot_ids
                        for p in matched.values())
            elif self.handover_state == 'confirming':
                if now - self.handover_started > PROFILE['handover_confirm_timeout']:
                    self.request_stop('handover_confirm_timeout', now)
                else:
                    target_epoch = self.handover_target_epoch
                    digest_id = self.handover_proposal_digest
                    for peer_state in matched.values():
                        p_state = peer_state.get('handover_state', 'none')
                        if p_state == 'confirming' and (
                                peer_state.get('handover_target_epoch') != target_epoch
                                or peer_state.get('handover_proposal_digest') != digest_id):
                            self.request_stop('handover_proposal_conflict', now)
                            break
                        if p_state == 'reforming' and (
                                peer_state.get('handover_epoch') != target_epoch
                                or peer_state.get('handover_proposal_digest') != digest_id):
                            self.request_stop('handover_state_inconsistent', now)
                            break
                    if (self.phase == 'moving' and len(matched) == len(self.peer_ids)
                            and all((p.get('handover_state') == 'confirming'
                                     and p.get('handover_target_epoch') == target_epoch
                                     and p.get('handover_proposal_digest') == digest_id)
                                    or (p.get('handover_state') == 'reforming'
                                        and p.get('handover_epoch') == target_epoch
                                        and p.get('handover_proposal_digest') == digest_id)
                                    for p in matched.values())):
                        self._commit_handover(poses, now)
                        if len(self.installed_route) >= 2:
                            self.route_index = 1
                        links = [geometry((poses[a], poses[b])) for a, b in zip(self.role_order, self.role_order[1:])]
                        self.front_error = max(link[1] for link in links)
                        self.axle_error = max(link[2] for link in links)
                        self.goal_distance = math.hypot(poses[self.leader_index][0] - self.goal_pose[0],
                                                        poses[self.leader_index][1] - self.goal_pose[1])
                        self.update_evaluation(now, poses, links, odom_ok)
            elif self.handover_state == 'reforming':
                for peer_state in matched.values():
                    p_epoch = peer_state.get('handover_epoch', 0)
                    p_state = peer_state.get('handover_state', 'none')
                    if p_epoch > self.handover_epoch:
                        self.request_stop('handover_state_inconsistent', now)
                        break
                    if p_epoch == self.handover_epoch:
                        if p_state == 'confirming' or (
                                p_state == 'reforming'
                                and peer_state.get('handover_proposal_digest') != self.handover_proposal_digest):
                            self.request_stop('handover_proposal_conflict', now)
                            break
                    elif (p_state != 'confirming'
                          or peer_state.get('handover_target_epoch') != self.handover_epoch
                          or peer_state.get('handover_proposal_digest') != self.handover_proposal_digest):
                        self.request_stop('handover_state_inconsistent', now)
                        break
                if self.phase == 'moving' and not self.handover_joint_committed:
                    if (len(matched) == len(self.peer_ids)
                            and all(p.get('handover_epoch') == self.handover_epoch
                                    and p.get('handover_state') in ('reforming', 'none')
                                    for p in matched.values())):
                        self.handover_joint_committed = True
                    elif now - self.handover_started > PROFILE['handover_confirm_timeout']:
                        self.request_stop('handover_confirm_timeout', now)
                if self.phase == 'moving' and self.handover_joint_committed:
                    if now - self.handover_started > PROFILE['handover_timeout']:
                        self.request_stop('handover_timeout', now)
                    else:
                        leader_yaw_err = abs(angle(self.reforming_yaw - poses[self.leader_index][2]))
                        error = (self.metrics['formation_distance_error_m']
                                 + self.metrics['formation_lateral_error_m']
                                 + (0. if self.metrics['follower_behind'] else POLICY['distance_m'])
                                 + leader_yaw_err)
                        if (self.handover_reform_best_error is None
                                or error < self.handover_reform_best_error - .02):
                            self.handover_reform_best_error = error
                            self.handover_reform_progress_at = now
                        elif now - self.handover_reform_progress_at > PROFILE['formation_progress_timeout']:
                            self.request_stop('handover_timeout', now)
                        yaw_tol = .04
                        locally_reformed = self.geometry_ok and leader_yaw_err <= yaw_tol
                        self.handover_formed_since = (
                            (now if self.handover_formed_since is None else self.handover_formed_since)
                            if locally_reformed else None)
                        self.handover_ready = bool(
                            self.handover_formed_since is not None and now - self.handover_formed_since >= .2)
                        if (self.phase == 'moving' and self.handover_ready
                                and len(matched) == len(self.peer_ids)
                                and all(p.get('handover_epoch') == self.handover_epoch
                                        and (p.get('handover_ready') or p.get('handover_state') == 'none')
                                        for p in matched.values())):
                            self._complete_handover(poses, now)

        if self.phase == 'moving' and self.handover_state == 'none' and not self.process_closed:
            # Initial forming and the final dwell are not travel quality data.
            # Waiting at the goal cannot wash out an earlier bad trajectory.
            self.process_closed = self.target_ok
            if not self.process_closed:
                self.quality.observe(now, self.metrics)

        if self.phase in ('forming', 'moving'):
            if self.phase == 'moving' and (
                    self.handover_state == 'confirming'
                    or (self.handover_state == 'reforming' and not self.handover_joint_committed)):
                self.command = (0.0, 0.0)
                return self.command
            attractive = None
            limits = self.limits
            forward_limit = limits.forward
            leader_pose = poses[self.leader_index]
            if self.phase == 'moving' and self.handover_state == 'none':
                if not self.leader_history or math.hypot(
                        leader_pose[0] - self.leader_history[-1][0],
                        leader_pose[1] - self.leader_history[-1][1]) >= .10:
                    self.leader_history.append(leader_pose)
                    if len(self.leader_history) > 64:
                        del self.leader_history[0]
            previous_hold = self.formation_hold
            if self.phase == 'moving' and self.handover_state == 'none':
                if not self.metrics['process_ok']:
                    self.formation_hold = True
                elif self.geometry_ok:
                    self.formation_hold = False
            else:
                self.formation_hold = False
            if previous_hold != self.formation_hold:
                self.follower_point_phase = None
                self.filtered_turn = 0.
                self.last_tracking_time = None
                self.leader_ramp_time = None
            if self.is_leader:
                if self.phase == 'moving' and self.handover_state == 'reforming':
                    self.leader_ramp_time = None
                    yaw_err = angle(self.reforming_yaw - leader_pose[2])
                    if abs(yaw_err) <= .03:
                        self.command = (0.0, 0.0)
                    else:
                        _, w, self.point_phase = approach_velocity(
                            self.controller, leader_pose, (leader_pose[0], leader_pose[1], self.reforming_yaw),
                            limits, self.vehicle.waypoint_tolerance_m, .03, 'orienting',
                            backwards=False)
                        self.command = (0.0, w)
                else:
                    if self.phase == 'forming' or self.formation_hold:
                        self.leader_ramp_time = None
                        self.command = (0.0, 0.0)
                    else:
                        active_target = self.goal_pose
                        yaw_tol = PROFILE['yaw_tolerance']
                        if self.installed_route:
                            while self.route_index < len(self.installed_route) - 1:
                                wp = self.installed_route[self.route_index]
                                nxt = self.installed_route[self.route_index + 1]
                                in_place = math.hypot(nxt[0] - wp[0], nxt[1] - wp[1]) < 1e-4
                                if (math.hypot(leader_pose[0] - wp[0], leader_pose[1] - wp[1])
                                        <= self.vehicle.waypoint_tolerance_m
                                        and (not in_place or abs(angle(wp[2] - leader_pose[2])) <= PROFILE['yaw_tolerance'])):
                                    self.route_index += 1
                                    self.point_phase = None
                                    self.backing = prefers_reverse(leader_pose, self.installed_route[self.route_index], limits)
                                else:
                                    break
                            active_target = self.installed_route[self.route_index]
                            if self.route_index < len(self.installed_route) - 1:
                                nxt = self.installed_route[self.route_index + 1]
                                if math.hypot(nxt[0] - active_target[0], nxt[1] - active_target[1]) >= 1e-4:
                                    yaw_tol = math.pi
                        v, w, self.point_phase = approach_velocity(self.controller, leader_pose, active_target,
                            limits, self.vehicle.waypoint_tolerance_m, yaw_tol, self.point_phase,
                            backwards=self.backing)
                        if not self.vehicle.legacy_abc and v > 0:
                            # A following chassis cannot catch up at equal maximum
                            # speed. Reserve speed as a link stretches, before the
                            # independent hard formation-hold gate is reached.
                            lag = max(link[3] for link in links) - POLICY['distance_m']
                            # Ignore normal spacing noise inside half the final
                            # tolerance. Reduce smoothly to zero at the hold gate.
                            slack = POLICY['distance_tolerance_m'] / 2
                            room = max(0., 1. - max(0., lag-slack)/(POLICY['process_distance_tolerance_m']-slack))
                            forward_limit = room*limits.forward
                            turn_factor = max(.35, 1. - max(0., abs(w) - .25) / max(1e-6, limits.yaw_rate))
                            ramp_dt = .05 if self.leader_ramp_time is None else max(.01, min(.2, now - self.leader_ramp_time))
                            self.leader_ramp_time = now
                            ramp_limit = max(.12, max(0., self.command[0])) + .60 * ramp_dt
                            v = min(v, forward_limit, limits.forward * turn_factor, ramp_limit)
                        else:
                            self.leader_ramp_time = None
                        self.command = (v, w)
                        if self.point_phase in ('aligning', 'approaching'):
                            dx, dy = active_target[0] - leader_pose[0], active_target[1] - leader_pose[1]
                            c, s = math.cos(leader_pose[2]), math.sin(leader_pose[2])
                            gain = min(.9, (limits.reverse if v < 0 else limits.forward) / max(1e-6, math.hypot(dx, dy)))
                            attractive = (gain * (c * dx + s * dy), gain * (-s * dx + c * dy))
            else:
                # Each follower tracks its immediate predecessor along the column.
                previous = self.predecessor_index
                relative = links[self.rank - 1][0]
                leader_velocity = velocities[previous]
                pose = poses[self.index]
                reforming = (self.phase == 'moving' and self.handover_state == 'reforming')
                # A stationary leader plus a front-point tracker admits a
                # continuum of axle poses. Capture the actual slot/yaw during
                # initialization, handover reforming and again after arrival; track while travelling.
                if self.phase == 'moving' and not reforming and self.target_ok:
                    self.final_pose_capture = True
                if (self.phase == 'forming' or reforming or self.final_pose_capture
                        or (not self.vehicle.legacy_abc and self.formation_hold and not self.backing)):
                    if self.vehicle.legacy_abc:
                        x, y, yaw = poses[previous]
                        target = (x-POLICY['distance_m']*math.cos(yaw), y-POLICY['distance_m']*math.sin(yaw), yaw)
                        drive_target = target
                        v, w, self.follower_point_phase = self.controller.pose_velocity(pose, target,
                            max_linear=limits.forward, max_angular=limits.yaw_rate, position_tolerance=.02,
                            yaw_tolerance=.05, previous_phase=self.follower_point_phase)
                    else:
                        # Capture the common terminal column, without chasing a
                        # predecessor's own small heading corrections.
                        x, y, yaw = leader_pose
                        if reforming:
                            yaw = self.reforming_yaw
                        offset = self.rank * POLICY['distance_m']
                        target = (x-offset*math.cos(yaw), y-offset*math.sin(yaw), yaw)
                        tolerance = (.05 if reforming else
                                     .02 if self.phase == 'forming' else self.vehicle.waypoint_tolerance_m)
                        drive_target, drive_tol, drive_yaw_tol, backwards = target, tolerance, .05, None
                        if reforming:
                            blocker = _blocking_teammate(pose[:2], target[:2], poses, self.index,
                                                         2 * self.vehicle.radius_m + .16)
                            if blocker is not None:
                                bypass = _bypass_waypoint(pose, target, blocker, poses, self.index,
                                                          self.binding, max(.64, 2 * self.vehicle.radius_m + .28))
                                if bypass is not None:
                                    drive_target = (bypass[0], bypass[1],
                                                    math.atan2(target[1] - pose[1], target[0] - pose[0]))
                                    drive_tol, drive_yaw_tol = .10, .35
                                backwards = False
                        v, w, self.follower_point_phase = approach_velocity(self.controller, pose, drive_target,
                            limits, drive_tol, drive_yaw_tol, self.follower_point_phase, backwards=backwards)
                    if self.follower_point_phase in ('aligning', 'approaching'):
                        dx, dy = drive_target[0] - pose[0], drive_target[1] - pose[1]
                        c, s = math.cos(pose[2]), math.sin(pose[2])
                        gain = min(.9, (limits.reverse if v < 0 else limits.forward) / max(1e-6, math.hypot(dx, dy)))
                        attractive = (gain * (c * dx + s * dy), gain * (-s * dx + c * dy))
                elif self.backing:
                    v, w = reverse_slot_velocity(pose, leader_pose, velocities[self.leader_index],
                                                 self.rank * POLICY['distance_m'])
                else:
                    if not self.vehicle.legacy_abc:
                        # Suppress high-frequency wheel yaw noise before the
                        # ABC front-point term amplifies it along the column.
                        dt = .05 if self.last_tracking_time is None else now-self.last_tracking_time
                        self.last_tracking_time = now
                        self.filtered_turn += (1.-math.exp(-dt/.2))*(leader_velocity[1]-self.filtered_turn)
                        leader_velocity = (leader_velocity[0], self.filtered_turn)
                    # A 0.1m lookahead amplifies predecessor yaw at (-0.6+d)/d = -5x along
                    # equal-limit columns; d >= 0.35m keeps inter-robot yaw gain < 1.
                    front_distance = PROFILE['front_distance'] if self.vehicle.legacy_abc else .35
                    v, w = self.controller.tracking_velocity(relative, leader_velocity, PROFILE['offset'],
                        front_distance, PROFILE['k_x'], PROFILE['k_y'])
                self.command = (v, w)
            avoidance = self.avoidance.apply(limits.clamp(self.command), observation['scan'], forward_limit,
                attractive=attractive, forward_only=not limits.reverse, max_reverse=limits.reverse,
                max_angular=APF['max_angular'] if self.vehicle.legacy_abc else limits.yaw_rate)
            self.command, self.avoidance_active = avoidance.command, avoidance.active
            self.obstacle_distance = avoidance.min_distance
            self.avoidance_ticks += int(avoidance.active)
            self.min_obstacle_distance = min(self.min_obstacle_distance, avoidance.min_distance)
            if avoidance.emergency:
                self.request_stop('obstacle_too_close', now)
            if avoidance.active:
                pose = poses[self.index]
                if self.blocked_anchor is None or math.hypot(pose[0] - self.blocked_anchor[0], pose[1] - self.blocked_anchor[1]) > .05:
                    self.blocked_anchor, self.blocked_since = pose, now
                elif now - self.blocked_since > APF['blocked_timeout']:
                    self.request_stop('obstacle_avoidance_blocked', now)
            else:
                self.blocked_anchor = self.blocked_since = None
            if self.phase == 'moving' and self.handover_state == 'none':
                self.done = self.formation_achieved and self.navigation_goal_reached
                if self.done and self.peers_ready and all(p.get('done') for p in matched.values()):
                    self.request_stop('goal_reached' if self.quality.passed
                                      else 'formation_process_out_of_tolerance', now)

        if self.phase == 'stopping':
            self.command = (0.0, 0.0)
            local = self.index
            stationary = []
            stamps = observation.get('odom_stamps', ())
            speeds = observation.get('stop_velocities', velocities) or ()
            for i, window in enumerate(self.stop_windows):
                available = i < min(len(stamps), len(speeds), len(odom_ok))
                stationary.append(window.update(now, stamps[i] if available else 0,
                    speeds[i] if available else None, available and odom_ok[i]))
            self.stopped = stationary[local]
            # A partial join cannot start motion. Once joined, every selected
            # peer must provide both its own stop state and measured odometry.
            shared_stop = all(identity in matched and matched[identity].get('stopped')
                              and matched[identity].get('phase') in ('stopping', 'terminal')
                              for identity in self.peer_instances)
            if self.joint_started:
                shared_stop = shared_stop and all(stationary) and len(matched) == len(self.peer_ids)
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
                    done=self.done, stopped=self.stopped,
                    handover_epoch=self.handover_epoch, handover_state=self.handover_state,
                    handover_target_epoch=self.handover_target_epoch,
                    handover_proposal_digest=self.handover_proposal_digest,
                    handover_leader_id=self.leader_id,
                    handover_role_order=list(self.role_robot_ids),
                    handover_ready=self.handover_ready)
