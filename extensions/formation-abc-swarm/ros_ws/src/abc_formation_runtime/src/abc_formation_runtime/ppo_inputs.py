"""Read-only conversion of measured ROS data to leader_switch mission PPO v5.

Imported only by the optional Python 3.10 observer. The ROS motion participant
has no numpy, torch or leader_switch dependency through this module.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import io
import math
from pathlib import Path
import re
import time

import numpy as np
import torch

from leader_switching.mission_actor_critic import MISSION_ACTOR_CRITIC, MissionActorCritic
from leader_switching.motion_rollout_inputs import HISTORY
from simulation.computation_budget import ComputationBudgetExceeded, computation_deadline
from simulation.execution_trajectories import Observation
from simulation.kinematics import Pose
from simulation.local_execution import FormationSimulator, LocalExecutionConfig, assign_formation_slots, valid_formation
from simulation.mission_policy_inputs import MissionPlanCache, build_mission_policy_inputs
from simulation.pose_planning import PosePlanner
from simulation.world import MapGrid

from .controllers import DEFAULT_FACTORY
from .evaluation import POLICY
from .vehicle import Vehicle
from .protocol import Binding, PROFILE, PROFILE_ID, digest, handover_digest

V5_SHA256 = 'e8531f9112874dfa57bd02437ebbdcea8bc92ec47edf5873d677940d267b3d56'
MAP_TIMEOUT = 5.
MAX_SKEW = .15
SAMPLE_INTERVAL = 1.
EVALUATION_INTERVAL = 2.
COMPUTE_BUDGET = 1.25


def execution_config(vehicle: Vehicle) -> LocalExecutionConfig:
    return LocalExecutionConfig(
        slot_spacing_m=POLICY['distance_m'], speed_m_s=vehicle.leader.forward,
        reverse_speed_m_s=vehicle.leader.reverse, max_yaw_rate_rad_s=vehicle.leader.yaw_rate,
        body_length_m=vehicle.length_m, body_width_m=vehicle.width_m,
        waypoint_tolerance_m=vehicle.waypoint_tolerance_m,
        formation_tolerance_m=vehicle.formation_tolerance_m,
        formation_yaw_tolerance_rad=vehicle.formation_yaw_tolerance_rad)


@dataclass(frozen=True)
class GridSnapshot:
    grid: MapGrid
    revision: str
    stamp: float
    received: float
    static: bool

    def check(self, ros_now: float, wall_now: float):
        if (not all(math.isfinite(t) for t in (self.stamp, ros_now, self.received, wall_now))
                or self.stamp < 0 or self.stamp > ros_now + .1
                or (not self.static and (self.stamp == 0 or ros_now - self.stamp > MAP_TIMEOUT
                                        or wall_now - self.received > MAP_TIMEOUT))):
            raise ValueError('map_stale')


def read_grid(message, binding: Binding, *, static=False) -> GridSnapshot:
    info = message.info
    if message.header.frame_id != binding.raw['map_frame']:
        raise ValueError('map_frame_mismatch')
    if (not 0 < info.width * info.height <= 4_000_000 or min(info.width, info.height) < 1
            or len(message.data) != info.width * info.height
            or not math.isfinite(info.resolution) or info.resolution <= 0):
        raise ValueError('invalid_grid_geometry')
    q, origin = info.origin.orientation, info.origin.position
    if (not all(math.isfinite(v) for v in (origin.x, origin.y, origin.z, q.x, q.y, q.z, q.w))
            or max(abs(q.x), abs(q.y), abs(q.z), abs(abs(q.w) - 1.)) > 1e-6):
        raise ValueError('unsupported_map_origin')
    values = np.asarray(message.data)
    if values.dtype.kind not in 'iu' or values.ndim != 1 or values.min() < -1 or values.max() > 100:
        raise ValueError('invalid_grid_cells')
    # ROS and MapGrid both use [row=y, col=x], starting at the bottom left.
    # MapGrid uses binary occupancy. Only confirmed free cells may be planned.
    cells = (values.reshape(info.height, info.width) != 0)
    xmin, xmax, ymin, ymax = binding.raw['workspace_bounds']
    x = origin.x + np.arange(info.width)*info.resolution
    y = origin.y + np.arange(info.height)*info.resolution
    cells[:, (x < xmin-1e-6) | (x+info.resolution > xmax+1e-6)] = True
    cells[(y < ymin-1e-6) | (y+info.resolution > ymax+1e-6), :] = True
    grid = MapGrid(cells, info.resolution, (origin.x, origin.y))
    key = hashlib.sha256(repr((cells.shape, grid.origin, grid.cell_size)).encode())
    key.update(cells)
    return GridSnapshot(grid, key.hexdigest(), message.header.stamp.to_sec(), time.monotonic(), static)


@dataclass(frozen=True)
class TeamFrame:
    operation: str
    instance: str
    goal_digest: str
    robot_ids: tuple[str, ...]
    stamp: float
    observation: Observation
    yaw: float
    sequence: str
    stage: int
    count: int
    stage_elapsed: float
    budget: float
    dwell: float
    vehicle: Vehicle
    leader_relative_slots: bool
    epoch: int = 0
    handover_locked: bool = False
    role_order: tuple[str, ...] = ()
    binding_digest: str = ''
    sync_skew_s: float = 0.0

    @property
    def key(self):
        return self.operation, self.goal_digest, self.robot_ids

    @property
    def leader(self):
        return self.robot_ids[self.observation.leader]


def read_frame(msg, binding: Binding, sender: str, now: float) -> TeamFrame:
    if binding.algorithm['factory'] != DEFAULT_FACTORY:
        raise ValueError('unsupported_controller_profile')
    if not msg.valid or msg.phase != 'moving':
        raise ValueError('team_not_moving')
    if (msg.binding_digest != binding.common_digest or msg.header.frame_id != binding.raw['map_frame']
            or not msg.instance_id or msg.leader_id != sender):
        raise ValueError('observation_binding_mismatch')
    ids = tuple(binding.selection(list(msg.robot_ids)))
    if len(ids) != 3 or sender not in ids:
        raise ValueError('expected_three_selected_robots')
    goal = msg.reference_goal
    params = dict(operation_id=msg.operation_id, robot_ids=list(ids), profile_id=PROFILE_ID,
                  reference_goal=dict(frame_id=msg.header.frame_id, x=goal.x, y=goal.y, yaw=goal.theta))
    if msg.stage_count != 1:
        params['sequence'] = dict(id=msg.sequence_id, count=msg.stage_count, index=msg.stage_index)
    elif msg.sequence_id != msg.operation_id or msg.stage_index != 0:
        raise ValueError('invalid_stage')
    if digest(binding.goal(params)) != msg.goal_digest:
        raise ValueError('observation_goal_mismatch')
    if any(len(data) != 3 for data in (msg.poses, msg.pose_stamps, msg.odom_stamps,
                                       msg.linear_speeds, msg.yaw_rates)):
        raise ValueError('incomplete_team_observation')
    stamp = msg.header.stamp.to_sec()
    stamps = [stamp, *msg.pose_stamps, *msg.odom_stamps]
    if (not all(math.isfinite(t) and t > 0 and -.1 <= now-t <= PROFILE['feedback_timeout'] for t in stamps)
            or max(stamps) - min(stamps) > MAX_SKEW):
        raise ValueError('stale_or_unsynchronized_observation')
    if (not all(math.isfinite(t) for t in (msg.stage_elapsed_s, msg.mission_elapsed_s,
                                           msg.mission_budget_s, msg.dwell_remaining_s))
            or not 0 <= msg.stage_elapsed_s <= msg.mission_elapsed_s < msg.mission_budget_s
            or msg.stage_elapsed_s >= PROFILE['task_timeout'] or msg.dwell_remaining_s < 0):
        raise ValueError('invalid_mission_clock')
    poses = tuple(Pose((p.x, p.y), p.theta) for p in msg.poses)
    speeds = tuple(zip(msg.linear_speeds, msg.yaw_rates, strict=True))
    for pose, speed in zip(poses, speeds, strict=True):
        if (not binding.inside(pose.position)
                or not all(math.isfinite(v) for v in (*pose.position, pose.yaw, *speed))):
            raise ValueError('invalid_robot_state')
    epoch = getattr(msg, 'handover_epoch', 0)
    if type(epoch) is not int or epoch < 0:
        raise ValueError('invalid_handover_epoch')
    handover_locked = bool(getattr(msg, 'handover_locked', False))
    raw_role = list(getattr(msg, 'role_order', ()))
    if raw_role:
        if len(raw_role) != 3 or set(raw_role) != set(ids) or raw_role[0] != sender:
            raise ValueError('invalid_role_order')
        role_order = tuple(raw_role)
    else:
        role_order = tuple([sender, *(r for r in ids if r != sender)])
    # Battery is absent from v5's inputs. Do not synthesize telemetry.
    frame = Observation(msg.mission_elapsed_s, poses, speeds, (), ids.index(sender), (goal.x, goal.y))
    return TeamFrame(msg.operation_id, msg.instance_id, msg.goal_digest, ids, stamp, frame, goal.theta,
                     msg.sequence_id, msg.stage_index, msg.stage_count, msg.stage_elapsed_s,
                     msg.mission_budget_s, msg.dwell_remaining_s, binding.vehicle, msg.leader_relative_slots,
                     epoch=epoch, handover_locked=handover_locked, role_order=role_order,
                     binding_digest=binding.common_digest, sync_skew_s=float(max(stamps) - min(stamps)))


class MeasuredColumn(FormationSimulator):
    """Expose the ABC tracking targets to the original input builder, without stepping simulation."""
    leader_relative_slots = False

    def target_poses(self):
        if self.leader_relative_slots:
            return super().target_poses()
        targets = list(self.poses)
        order = self._robot_update_order()
        for front, rear in zip(order, order[1:]):
            pose = self.poses[front]
            targets[rear] = pose.move(-self.config.slot_spacing_m, 0., 1.)
        return targets


class TakeoverPlanner(PosePlanner):
    def __init__(self, grid, config, yaw):
        super().__init__(grid, config.footprint, config.motion_limits, max_expansions=config.planner_max_expansions)
        self.yaw = yaw
        self.timed_out = set()
        self.durations_s = []

    def plan_for_robot(self, poses, robot, goal, *, checkpoint=None):
        # FireClaw requires the final heading as well as the task position.
        # A difficult detour must not consume the other candidates' time.
        started = time.perf_counter()
        try:
            with computation_deadline(time.perf_counter_ns() + int((COMPUTE_BUDGET-.2)*1e9/len(poses))):
                return super().plan_for_robot(poses, robot, goal, goal_yaw=self.yaw,
                                              avoid_teammates=True, checkpoint=checkpoint)
        except ComputationBudgetExceeded:
            self.timed_out.add(robot)
            return None
        finally:
            self.durations_s.append(time.perf_counter() - started)


def _prepare_planning_state(frame: TeamFrame, grid: MapGrid):
    observation = frame.observation
    config = execution_config(frame.vehicle)
    if frame.role_order:
        indices = [frame.robot_ids.index(r) for r in frame.role_order]
    else:
        indices = [observation.leader] + [i for i in range(3) if i != observation.leader]
    slots = [(-indices.index(i)*config.slot_spacing_m, 0.) for i in range(3)]
    poses = observation.poses
    positions, headings = [p.position for p in poses], [p.yaw for p in poses]
    if not valid_formation(grid, positions, headings, config.footprint):
        raise ValueError('team_footprint_blocked')
    motion = MeasuredColumn(grid, positions, headings, observation.leader, config, slots)
    motion.leader_relative_slots = frame.leader_relative_slots
    # A valid path for the new leader alone does not establish room at the
    # destination for its two followers. Reject a blocked column endpoint.
    goal = Pose(observation.task_goal, frame.yaw)
    targets = [goal.move(-rank*config.slot_spacing_m, 0., 1.) for rank in range(3)]
    if not all(config.footprint.at(target).is_free(grid) for target in targets):
        raise ValueError('terminal_slots_blocked')
    return motion, config, TakeoverPlanner(grid, config, frame.yaw)


def _plan_routes(motion: MeasuredColumn, observation: Observation, planner: TakeoverPlanner, config: LocalExecutionConfig):
    from simulation.mission_policy_inputs import MissionHandoverOptions
    poses = observation.poses
    positions = tuple(p.position for p in poses)
    routes = tuple(
        planner.plan_for_robot(poses, candidate, observation.task_goal, checkpoint=motion.mission_checkpoint)
        for candidate in range(len(poses))
    )
    order = motion._robot_update_order()
    slots = [tuple(motion.slots)] * len(poses)
    for candidate, (pose, route) in enumerate(zip(poses, routes, strict=True)):
        if candidate == observation.leader or route is None:
            continue
        first_move = next((action.end.position for action in route.actions if action.speed), pose.position)
        dx, dy = first_move[0] - pose.position[0], first_move[1] - pose.position[1]
        heading = math.atan2(dy, dx) if dx or dy else pose.yaw
        slots[candidate] = tuple(assign_formation_slots(
            positions, heading, candidate, config.slot_spacing_m, tie_break_order=order,
        ))
    return MissionHandoverOptions(routes, tuple(slots))


def plan_candidates(frame: TeamFrame, grid: MapGrid):
    """Plan candidate routes and slots for a 3-robot team without running PPO inference."""
    t0 = time.perf_counter()
    motion, config, planner = _prepare_planning_state(frame, grid)
    t1 = time.perf_counter()
    options = _plan_routes(motion, frame.observation, planner, config)
    t2 = time.perf_counter()
    if not any(route is not None for route in options.routes):
        raise ValueError('no_route_within_budget' if planner.timed_out else 'no_candidate_route')
    timing = dict(
        validation_s=t1 - t0,
        route_planning_s=t2 - t1,
        per_candidate_planning_s=list(planner.durations_s),
    )
    return options, planner.timed_out, timing


def build_inputs(frame: TeamFrame, history, grid: MapGrid, task_event: bool, *, return_timing: bool = False):
    t0 = time.perf_counter()
    motion, config, planner = _prepare_planning_state(frame, grid)
    t1 = time.perf_counter()
    options = _plan_routes(motion, frame.observation, planner, config)
    t2 = time.perf_counter()
    if not any(route is not None for route in options.routes):
        raise ValueError('no_route_within_budget' if planner.timed_out else 'no_candidate_route')
    dwell = max(frame.dwell, 1.0) if frame.handover_locked else frame.dwell
    observation = frame.observation
    plan_cache = MissionPlanCache(
        signature=(grid, grid.grid.tobytes(), observation.poses, observation.leader,
                   tuple(observation.task_goal), motion.mission_checkpoint, tuple(motion.slots)),
        options=options,
    )
    packet, options = build_mission_policy_inputs(motion, history, stage=frame.stage,
        stage_started_s=observation.time_s-frame.stage_elapsed, stage_count=frame.count,
        deadline_s=frame.budget, dwell_remaining_s=dwell,
        task_event=False if frame.handover_locked else task_event,
        planner=planner, plan_cache=plan_cache)
    t3 = time.perf_counter()
    if not packet['route_available'].any():
        raise ValueError('no_route_within_budget' if planner.timed_out else 'no_candidate_route')
    if return_timing:
        timing = dict(
            validation_s=t1 - t0,
            route_planning_s=t2 - t1,
            grid_feature_s=t3 - t2,
            per_candidate_planning_s=list(planner.durations_s),
        )
        return packet, options, planner.timed_out, timing
    return packet, options, planner.timed_out


class Policy:
    """Load a pinned MissionActorCritic checkpoint.

    Defaults to frozen v5. A retrained checkpoint (e.g. for newly measured
    chassis kinematics) must be passed with its own SHA-256 pin; the digest is
    checked before ``torch.load``. The checkpoint should have been trained with
    the same limits as the binding ``vehicle_profile``.
    """
    def __init__(self, checkpoint: Path, sha256: str = V5_SHA256):
        if not isinstance(sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
            raise ValueError('invalid_checkpoint_sha256')
        data = checkpoint.read_bytes()
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError('unexpected_v5_checkpoint_digest' if sha256 == V5_SHA256
                             else 'unexpected_checkpoint_digest')
        weights = torch.load(io.BytesIO(data), map_location='cpu', weights_only=True)
        hidden = weights.get('hidden')
        if (weights.get('architecture') != MISSION_ACTOR_CRITIC or isinstance(hidden, bool)
                or not isinstance(hidden, int) or not 0 < hidden <= 4096):
            raise ValueError('unexpected_v5_architecture')
        self.sha256 = sha256
        self.model = MissionActorCritic(hidden=hidden, architecture=MISSION_ACTOR_CRITIC)
        self.model.load_state_dict(weights['model_state_dict'], strict=True)
        self.model.eval()
        self.parameter_count = sum(p.numel() for p in self.model.parameters())
        self.trainable_parameter_count = sum(p.numel() for p in self.model.parameters() if p.requires_grad)

    @torch.inference_mode()
    def score(self, packet):
        inputs = {name: torch.as_tensor(value).unsqueeze(0) for name, value in packet.items()}
        logits, _ = self.model(inputs)
        if not torch.isfinite(logits[inputs['action_mask']]).all():
            raise ValueError('invalid_policy_scores')
        current = int(packet['incumbent'])
        best = int(logits[0].argmax())
        if logits[0, current] == logits[0, best]:
            best = current
        if not packet['action_mask'][best]:
            raise ValueError('masked_policy_action')
        return best, logits[0].softmax(dim=0).tolist()


class Observer:
    """One team's one-second measured history, with stage-triggered and periodic scoring."""
    def __init__(self, policy: Policy):
        self.policy = policy
        self.history = deque(maxlen=HISTORY)
        self.last = None
        self.evaluated = None

    def sample(self, frame: TeamFrame, snapshot: GridSnapshot, *, ignore_cooldown: bool = False):
        previous = self.last
        new_goal = previous is None or previous.key != frame.key
        if not new_goal:
            if (frame.stamp <= previous.stamp
                    or frame.observation.time_s <= previous.observation.time_s):
                raise ValueError('out_of_order_frame')
            if frame.epoch < previous.epoch:
                raise ValueError('stale_handover_epoch')
            if frame.epoch == previous.epoch and (
                    frame.instance != previous.instance or frame.leader != previous.leader):
                raise ValueError('unexpected_leader_or_instance_change')
            if frame.epoch > previous.epoch:
                self.evaluated = None
        if new_goal or frame.stamp-previous.stamp > 1.5:
            # Retain cross-stage history only for a continuous authorized sequence.
            if (previous is None or previous.robot_ids != frame.robot_ids
                    or previous.sequence != frame.sequence or previous.stage+1 != frame.stage
                    or not 0 < frame.stamp-previous.stamp <= 1.5
                    or previous.observation.time_s >= frame.observation.time_s):
                self.history.clear()
            self.evaluated = None
        elif not ignore_cooldown and frame.stamp - previous.stamp < SAMPLE_INTERVAL - .05:
            return None
        self.last = frame
        self.history.append(frame.observation)
        if frame.handover_locked:
            return None
        if not ignore_cooldown and self.evaluated is not None and frame.stamp-self.evaluated < EVALUATION_INTERVAL - .1:
            return None
        self.evaluated = frame.stamp
        start = time.perf_counter_ns()
        with computation_deadline(start + int(COMPUTE_BUDGET*1e9)):
            packet, options, timed_out, build_timing = build_inputs(
                frame, tuple(self.history), snapshot.grid, new_goal, return_timing=True)
            t_infer = time.perf_counter()
            best, probabilities = self.policy.score(packet)
            inference_s = time.perf_counter() - t_infer
        elapsed = (time.perf_counter_ns()-start)/1e9
        timing = dict(build_timing, inference_s=inference_s, total_compute_s=elapsed,
                      sync_skew_s=frame.sync_skew_s)
        if elapsed > COMPUTE_BUDGET:
            raise TimeoutError('policy_over_budget')
        candidates = []
        # A stationary teammate at the goal can explain a missing route even
        # when the actual column can move away from the goal in concert.
        footprint = execution_config(frame.vehicle).footprint
        endpoint = footprint.at(Pose(frame.observation.task_goal, frame.yaw))
        occupants = [identity for identity, pose in zip(frame.robot_ids, frame.observation.poses, strict=True)
                     if endpoint.overlaps(footprint.at(pose))]
        for i, identity in enumerate(frame.robot_ids):
            route = options.routes[i]
            role_order = ([frame.robot_ids[idx]
                           for idx in sorted(range(3), key=lambda idx: -options.slots[i][idx][0])]
                          if route else None)
            route_poses = [[p.position[0], p.position[1], p.yaw] for p in route.poses] if route else []
            candidates.append(dict(robot_id=identity, probability=probabilities[i],
                allowed=bool(packet['action_mask'][i]), route_available=route is not None,
                planning_status='timeout' if i in timed_out else 'planned' if route else 'no_route',
                duration_s=float(packet['route_control'][i, 0]) if route else None,
                length_m=float(packet['route_control'][i, 1]) if route else None,
                path_xy=route.points if route else [],
                route_poses=route_poses,
                role_order=role_order,
                slots=dict(zip(frame.robot_ids, options.slots[i]))
                if route else None))
        handover_proposal = None
        if (frame.robot_ids[best] != frame.leader and candidates[best]['allowed']
                and candidates[best]['route_available']):
            proposal = dict(
                binding_digest=frame.binding_digest,
                operation_id=frame.operation,
                goal_digest=frame.goal_digest,
                from_epoch=frame.epoch,
                handover_epoch=frame.epoch + 1,
                from_leader_id=frame.leader,
                to_leader_id=frame.robot_ids[best],
                role_order=candidates[best]['role_order'],
                route_poses=candidates[best]['route_poses'],
                map_revision=snapshot.revision,
                advice_stamp=frame.stamp,
            )
            proposal['proposal_digest'] = handover_digest(proposal)
            handover_proposal = proposal
        return dict(status='advisory', operation_id=frame.operation, goal_digest=frame.goal_digest,
            robot_ids=frame.robot_ids, leader_id=frame.leader, suggested_leader_id=frame.robot_ids[best],
            handover_epoch=frame.epoch, handover_locked=frame.handover_locked,
            role_order=list(frame.role_order or frame.robot_ids),
            handover_proposal=handover_proposal,
            stage_index=frame.stage, stage_count=frame.count, sequence_id=frame.sequence, stamp=frame.stamp,
            stage_remaining_s=PROFILE['task_timeout']-frame.stage_elapsed,
            mission_remaining_s=frame.budget-frame.observation.time_s, dwell_remaining_s=frame.dwell,
            map_revision=snapshot.revision, policy=MISSION_ACTOR_CRITIC, checkpoint_sha256=getattr(self.policy, 'sha256', V5_SHA256),
            vehicle_profile=frame.vehicle.name, limits=packet['limits'].tolist(),
            leader_relative_slots=frame.leader_relative_slots, goal_occupied_by=occupants,
            history_frames=int(packet['history_mask'].sum()), computation_s=elapsed,
            timing=timing,
            model_parameters=getattr(self.policy, 'parameter_count', None),
            trainable_parameters=getattr(self.policy, 'trainable_parameter_count', None),
            torch_device='cpu', torch_threads=torch.get_num_threads(),
            input_shapes={k: list(v.shape) for k, v in packet.items()}, candidates=candidates)
