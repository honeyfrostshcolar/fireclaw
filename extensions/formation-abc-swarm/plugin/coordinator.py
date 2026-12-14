"""Centralized Mission-Agent coordination for multi-robot leader handover.

This module keeps PyTorch, NumPy and leader_switch out of plugin import time
and off robot-side Robot Agents. All multi-robot aggregation, candidate route
planning, map-grid feature extraction, CPU PPO inference, and leader role
dispatch live behind Mission-Agent-only helpers.
"""
from __future__ import annotations

import importlib
import importlib.util
import math
import os
from pathlib import Path
import platform
import sys
import threading
import time
from typing import Any, Mapping

from abc_formation_runtime.engine import geometry, team_metrics
from abc_formation_runtime.protocol import PROFILE, handover_digest


def _read_mem_available_mb() -> float | None:
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                kb = int(line.split()[1])
                return round(kb / 1024.0, 1)
    except OSError:
        pass
    return None


def _plugin_path(raw: str) -> Path:
    return (Path(__file__).resolve().parents[1] / raw).resolve()


def inspect_deployment(binding: Any, *, coordinator_config: Mapping[str, Any] | None = None,
                       latest_advice: Mapping[str, Any] | None = None,
                       sync_metrics: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Probe host CPU/RAM/PyTorch availability for placement decisions without loading torch."""
    cfg = dict(binding.coordinator)
    if coordinator_config:
        for key, value in coordinator_config.items():
            if value is not None and value != '':
                cfg[key] = value
    machine = platform.machine() or 'unknown'
    lower_machine = machine.lower()
    is_arm = any(token in lower_machine for token in ('arm', 'aarch64'))
    ppo_source = str(cfg.get('ppo_source') or os.environ.get('FIRECLAW_PPO_SOURCE') or '').strip()
    source_ok = bool(ppo_source and (_plugin_path(ppo_source) / 'simulation/mission_policy_inputs.py').is_file())
    torch_spec = importlib.util.find_spec('torch')
    numpy_spec = importlib.util.find_spec('numpy')
    torch_loaded = 'torch' in sys.modules
    torch_version = getattr(sys.modules['torch'], '__version__', None) if torch_loaded else None
    checkpoint_path = str(cfg.get('checkpoint') or '')
    if not checkpoint_path and source_ok:
        default_ckpt = _plugin_path(ppo_source) / 'checkpoints/mission-ppo-final-v5/best.pt'
        if default_ckpt.is_file():
            checkpoint_path = str(default_ckpt)
    checkpoint_ok = bool(checkpoint_path and _plugin_path(checkpoint_path).is_file())
    advice = dict(latest_advice) if isinstance(latest_advice, Mapping) else {}
    return dict(
        status='ready',
        hardware=dict(
            machine=machine,
            is_arm=is_arm,
            cpu_count=os.cpu_count() or 1,
            mem_available_mb=_read_mem_available_mb(),
            python_version=platform.python_version(),
        ),
        dependencies=dict(
            numpy_available=numpy_spec is not None,
            torch_available=torch_spec is not None,
            torch_loaded=torch_loaded,
            torch_version=torch_version,
            leader_switch_available=source_ok,
            checkpoint_available=checkpoint_ok,
            robot_pytorch_required=False,
        ),
        coordinator=dict(
            placement=cfg.get('placement', 'mission_agent'),
            leader_switch_authority=cfg.get('leader_switch_authority', 'advisory_relay'),
            torch_threads=int(cfg.get('torch_threads', 1) or 1),
            map_topic=cfg.get('map_topic', '/map'),
            static_map=bool(cfg.get('static_map', False)),
            ppo_source_configured=bool(ppo_source),
        ),
        model=dict(
            parameter_count=advice.get('model_parameters'),
            trainable_parameters=advice.get('trainable_parameters'),
            torch_device='cpu',
        ),
        measured_timing=advice.get('timing'),
        sync_metrics=dict(sync_metrics) if isinstance(sync_metrics, Mapping) else None,
    )


def _snapshot_metrics(poses: list[tuple[float, float, float]], role_order: list[str],
                      robot_ids: list[str], goal_xy: tuple[float, float]) -> dict[str, Any]:
    indices = [robot_ids.index(r) for r in role_order]
    links = [geometry((poses[a], poses[b])) for a, b in zip(indices, indices[1:])]
    metrics = team_metrics(links) if links else {}
    leader_pose = poses[indices[0]]
    metrics['goal_distance_m'] = math.hypot(leader_pose[0] - goal_xy[0], leader_pose[1] - goal_xy[1])
    return {k: v for k, v in metrics.items() if k != 'process_ok'}


class FormationCoordinator:
    """Mission-Agent coordinator for state aggregation, planning, PPO inference, and role assignment."""

    def __init__(self, binding: Any, coordinator_config: Mapping[str, Any] | None = None):
        self.binding = binding
        self.config = dict(binding.coordinator)
        if coordinator_config:
            for key, value in coordinator_config.items():
                if value is not None and value != '':
                    self.config[key] = value
        self.lock = threading.RLock()
        self.policy = None
        self.policy_key: tuple[str, str, str] | None = None
        self.observers: dict[Any, Any] = {}
        self.latest_timing: dict[str, Any] | None = None
        self.latest_model_meta: dict[str, Any] = {}

    def _effective_ppo_source(self) -> Path | None:
        raw = str(self.config.get('ppo_source') or os.environ.get('FIRECLAW_PPO_SOURCE') or '').strip()
        if not raw:
            return None
        path = _plugin_path(raw)
        if not (path / 'simulation/mission_policy_inputs.py').is_file():
            return None
        return path

    def _load_ppo_modules(self):
        source = self._effective_ppo_source()
        if source is None:
            raise RuntimeError('ppo_source_unavailable')
        if importlib.util.find_spec('torch') is None or importlib.util.find_spec('numpy') is None:
            raise RuntimeError('coordinator_torch_unavailable')
        if str(source) not in sys.path:
            sys.path.insert(0, str(source))
        return importlib.import_module('abc_formation_runtime.ppo_inputs'), source

    def _get_policy(self):
        ppo_inputs, source = self._load_ppo_modules()
        import torch
        threads = int(self.config.get('torch_threads', 1) or 1)
        torch.set_num_threads(threads)
        checkpoint = str(self.config.get('checkpoint') or '').strip()
        sha = str(self.config.get('checkpoint_sha256') or '').strip()
        if checkpoint:
            if not sha:
                raise ValueError('checkpoint_sha256_required')
            ckpt_path = _plugin_path(checkpoint).resolve(strict=True)
        else:
            ckpt_path = (source / 'checkpoints/mission-ppo-final-v5/best.pt').resolve(strict=True)
            sha = ppo_inputs.V5_SHA256
        key = (str(source), str(ckpt_path), sha)
        with self.lock:
            if self.policy is None or self.policy_key != key:
                self.policy = ppo_inputs.Policy(ckpt_path, sha)
                self.policy_key = key
                self.latest_model_meta = dict(
                    parameter_count=self.policy.parameter_count,
                    trainable_parameters=self.policy.trainable_parameter_count,
                    checkpoint_sha256=self.policy.sha256,
                    torch_device='cpu',
                    torch_threads=threads,
                )
            return ppo_inputs, self.policy

    def _active_operation(self, backend: Any, operation_id: str | None = None) -> tuple[str | None, list[str], dict[str, Any]]:
        now_wall = time.monotonic()
        with backend.lock:
            fresh_states = {
                identity: (received, msg)
                for identity, (received, msg) in backend.states.items()
                if now_wall - received <= PROFILE['peer_timeout']
                and getattr(msg, 'binding_digest', self.binding.common_digest) == self.binding.common_digest
            }
            observations = dict(backend.observations)
        target_op = operation_id
        if not target_op:
            # Find the unique active operation on moving/forming participants.
            ops = {getattr(msg, 'operation_id', '') for _, msg in fresh_states.values()
                   if getattr(msg, 'operation_id', '') and getattr(msg, 'phase', 'idle') not in ('idle', 'terminal')}
            if len(ops) == 1:
                target_op = next(iter(ops))
            elif backend.active:
                target_op = backend.active
            elif len(observations) == 1:
                target_op = next(iter(observations))
        if not target_op:
            return None, [], fresh_states
        team_obs = observations.get(target_op)
        if team_obs is not None:
            robot_ids = list(getattr(team_obs[1], 'robot_ids', ()))
        else:
            robot_ids = [r for r in self.binding.robot_ids
                         if r in fresh_states and getattr(fresh_states[r][1], 'operation_id', '') == target_op]
        return target_op, robot_ids, fresh_states

    def _build_team_frame(self, backend: Any, operation_id: str | None = None, *, ppo_inputs: Any = None):
        if ppo_inputs is None:
            ppo_inputs, _ = self._load_ppo_modules()
        target_op, robot_ids, fresh_states = self._active_operation(backend, operation_id)
        if not target_op or len(robot_ids) != 3:
            raise ValueError('waiting_for_three_robot_operation')
        obs_entry = backend.get_observation(target_op)
        if obs_entry is None:
            raise ValueError('waiting_for_team_observation')
        received, msg, sender = obs_entry
        if time.monotonic() - received > PROFILE['feedback_timeout']:
            raise ValueError('observation_delivery_timeout')
        ros_now = backend.ros_time() if hasattr(backend, 'ros_time') else msg.header.stamp.to_sec()
        frame = ppo_inputs.read_frame(msg, self.binding, sender, ros_now)
        return frame, fresh_states, time.monotonic() - received

    def _get_grid_snapshot(self, backend: Any, ppo_inputs: Any):
        grid_entry = backend.get_grid_snapshot()
        if grid_entry is None:
            raise ValueError('waiting_for_occupancy_grid')
        msg, received, static = grid_entry
        if not static and time.monotonic() - received > ppo_inputs.MAP_TIMEOUT:
            raise ValueError('map_stale')
        if hasattr(msg, 'check') and hasattr(msg, 'grid'):
            snapshot = msg
        else:
            snapshot = ppo_inputs.read_grid(msg, self.binding, static=static)
        ros_now = backend.ros_time() if hasattr(backend, 'ros_time') else snapshot.stamp
        snapshot.check(ros_now, time.monotonic())
        return snapshot

    def summarize_team(self, backend: Any, operation_id: str | None = None) -> dict[str, Any]:
        backend._prepare()
        now_wall = time.monotonic()
        ros_now = backend.ros_time() if hasattr(backend, 'ros_time') else None
        target_op, robot_ids, fresh_states = self._active_operation(backend, operation_id)
        if not robot_ids:
            robot_ids = list(self.binding.robot_ids)
        members = []
        odom_stamps = []
        state_ages = []
        phases = set()
        handover_epochs = set()
        handover_states = set()
        leader_ids = set()
        role_orders = []
        poses_by_id = {}
        for identity in robot_ids:
            state_pair = fresh_states.get(identity)
            state_msg = state_pair[1] if state_pair else None
            state_age = (now_wall - state_pair[0]) if state_pair else None
            if state_age is not None:
                state_ages.append(state_age)
            with backend.lock:
                odom_pair = backend.odometry.get(identity)
                scan_pair = backend.scans.get(identity)
            odom_age = (now_wall - odom_pair[0]) if odom_pair else None
            scan_age = (now_wall - scan_pair[0]) if scan_pair else None
            odom_stamp = odom_pair[1].header.stamp.to_sec() if odom_pair else None
            if odom_stamp is not None and math.isfinite(odom_stamp):
                odom_stamps.append(odom_stamp)
            pose_dict = None
            vel_dict = None
            if odom_pair is not None:
                p = odom_pair[1].pose.pose.position
                q = odom_pair[1].pose.pose.orientation
                tw = odom_pair[1].twist.twist
                yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
                pose_dict = dict(x=p.x, y=p.y, yaw=yaw)
                poses_by_id[identity] = (p.x, p.y, yaw)
                vel_dict = dict(linear=tw.linear.x, angular=tw.angular.z)
            if state_msg is not None:
                phases.add(state_msg.phase)
                handover_epochs.add(getattr(state_msg, 'handover_epoch', 0))
                handover_states.add(getattr(state_msg, 'handover_state', 'none'))
                if getattr(state_msg, 'handover_leader_id', ''):
                    leader_ids.add(state_msg.handover_leader_id)
                if getattr(state_msg, 'handover_role_order', ()):
                    role_orders.append(tuple(state_msg.handover_role_order))
            members.append(dict(
                robot_id=identity,
                ready=bool(state_msg.ready) if state_msg else False,
                phase=state_msg.phase if state_msg else 'missing',
                reason_code=state_msg.reason_code if state_msg else 'heartbeat_missing',
                state_age_s=round(state_age, 4) if state_age is not None else None,
                odom_age_s=round(odom_age, 4) if odom_age is not None else None,
                scan_age_s=round(scan_age, 4) if scan_age is not None else None,
                handover_epoch=getattr(state_msg, 'handover_epoch', 0) if state_msg else None,
                handover_state=getattr(state_msg, 'handover_state', 'none') if state_msg else None,
                handover_ready=bool(getattr(state_msg, 'handover_ready', False)) if state_msg else False,
                pose=pose_dict,
                velocity=vel_dict,
            ))
        obs_entry = backend.get_observation(target_op) if target_op else None
        obs_age = (now_wall - obs_entry[0]) if obs_entry else None
        obs_skew = None
        goal_xy = None
        if obs_entry is not None:
            msg = obs_entry[1]
            stamps = list(getattr(msg, 'pose_stamps', ())) + list(getattr(msg, 'odom_stamps', ()))
            if stamps:
                obs_skew = float(max(stamps) - min(stamps))
            if hasattr(msg, 'reference_goal'):
                goal_xy = (msg.reference_goal.x, msg.reference_goal.y)
            if len(getattr(msg, 'poses', ())) == len(robot_ids):
                for r, pose2d in zip(robot_ids, msg.poses):
                    poses_by_id.setdefault(r, (pose2d.x, pose2d.y, pose2d.theta))
        odom_skew = float(max(odom_stamps) - min(odom_stamps)) if len(odom_stamps) >= 2 else None
        max_state_age = max(state_ages) if state_ages else None
        grid_entry = backend.get_grid_snapshot()
        map_status = 'missing'
        map_age = None
        if grid_entry is not None:
            map_msg, map_received, static = grid_entry
            map_age = now_wall - map_received
            map_status = 'static' if static else ('fresh' if map_age <= 5.0 else 'stale')
        leader = next(iter(leader_ids)) if len(leader_ids) == 1 else (robot_ids[0] if robot_ids else None)
        order_ok = (len(role_orders) == len(robot_ids) and len(set(role_orders)) == 1
                    and len(role_orders[0]) == len(robot_ids) and set(role_orders[0]) == set(robot_ids)
                    and role_orders[0][0] == leader)
        role_order = list(role_orders[0]) if order_ok else list(robot_ids)
        geometry_summary = None
        if goal_xy is not None and len(poses_by_id) == len(robot_ids) >= 2:
            ordered_poses = [poses_by_id[r] for r in robot_ids]
            geometry_summary = _snapshot_metrics(ordered_poses, role_order, robot_ids, goal_xy)
        sync_skew = obs_skew if obs_skew is not None else odom_skew
        # Bystanders are not members of this operation. A heartbeat from
        # another operation cannot substitute for a missing participant.
        members_ready = all(r in fresh_states and fresh_states[r][1].ready
                            and fresh_states[r][1].operation_id == target_op for r in robot_ids)
        sync_ok = (members_ready and obs_age is not None and 0 <= obs_age <= PROFILE['feedback_timeout']
                   and obs_skew is not None and obs_skew <= 0.15
                   and (max_state_age is None or max_state_age <= PROFILE['peer_timeout']))
        handover_locked = any(s != 'none' for s in handover_states)
        blockers = []
        if not self.binding.leader_handover:
            blockers.append('handover_disabled')
        if not target_op:
            blockers.append('no_active_operation')
        if not members_ready:
            blockers.append('missing_member_state')
        if len(robot_ids) != 3 or len(set(robot_ids)) != 3:
            blockers.append('expected_three_selected_robots')
        if map_status not in ('fresh', 'static'):
            blockers.append('map_unavailable')
        if obs_entry is not None:
            _, obs, sender = obs_entry
            if (not obs.valid or obs.phase != 'moving' or obs.handover_locked
                    or obs.leader_id != leader or sender != leader or obs.operation_id != target_op
                    or obs.binding_digest != self.binding.common_digest
                    or handover_epochs != {obs.handover_epoch} or tuple(obs.role_order) != tuple(role_order)
                    or leader not in robot_ids
                    or (members_ready and (fresh_states[leader][1].instance_id != obs.instance_id
                        or any(fresh_states[r][1].goal_digest != obs.goal_digest for r in robot_ids)))):
                blockers.append('observation_state_mismatch')
        if phases != {'moving'}:
            blockers.append('team_not_moving')
        if handover_locked:
            blockers.append('handover_locked')
        if len(handover_epochs) != 1 or len(leader_ids) != 1 or not order_ok:
            blockers.append('handover_state_inconsistent')
        if not sync_ok:
            blockers.append('sync_or_heartbeat_timeout')
        advice = backend._current_advice(target_op)
        return dict(
            status='synchronized' if sync_ok and target_op else 'idle' if not target_op else 'degraded',
            operation_id=target_op,
            robot_ids=robot_ids,
            leader_id=leader,
            role_order=role_order,
            handover_epoch=next(iter(handover_epochs)) if len(handover_epochs) == 1 else None,
            handover_state=next(iter(handover_states)) if len(handover_states) == 1 else 'mixed',
            handover_locked=handover_locked,
            phase=next(iter(phases)) if len(phases) == 1 else 'mixed',
            handover_dispatch_ready=not blockers,
            blockers=blockers,
            members=members,
            geometry=geometry_summary,
            sync_metrics=dict(
                ros_time=ros_now,
                odom_stamp_skew_s=round(odom_skew, 6) if odom_skew is not None else None,
                observation_sync_skew_s=round(obs_skew, 6) if obs_skew is not None else None,
                observation_delivery_age_s=round(obs_age, 6) if obs_age is not None else None,
                state_heartbeat_age_max_s=round(max_state_age, 6) if max_state_age is not None else None,
                sync_within_budget=sync_ok,
                map_status=map_status,
                map_age_s=round(map_age, 4) if map_age is not None else None,
            ),
            leader_advice=advice,
            coordinator={key: self.config[key] for key in ('placement', 'leader_switch_authority', 'torch_threads')},
        )

    def plan_routes(self, backend: Any, operation_id: str | None = None) -> dict[str, Any]:
        backend._prepare()
        try:
            ppo_inputs, _ = self._load_ppo_modules()
            frame, _, delivery_s = self._build_team_frame(backend, operation_id, ppo_inputs=ppo_inputs)
            t_grid = time.perf_counter()
            snapshot = self._get_grid_snapshot(backend, ppo_inputs)
            map_check_s = time.perf_counter() - t_grid
            options, timed_out, timing = ppo_inputs.plan_candidates(frame, snapshot.grid)
        except Exception as exc:
            return dict(status='unavailable', operation_id=operation_id,
                        reason_code=str(exc)[:160] or type(exc).__name__,
                        timing=None, candidates=[])
        candidates = []
        for i, identity in enumerate(frame.robot_ids):
            route = options.routes[i]
            role_order = ([frame.robot_ids[idx]
                           for idx in sorted(range(3), key=lambda idx: -options.slots[i][idx][0])]
                          if route else None)
            route_poses = [[p.position[0], p.position[1], p.yaw] for p in route.poses] if route else []
            candidates.append(dict(
                robot_id=identity,
                route_available=route is not None,
                planning_status='timeout' if i in timed_out else 'planned' if route else 'no_route',
                duration_s=sum(a.seconds for a in route.actions) if route else None,
                length_m=sum(abs(a.speed)*a.seconds for a in route.actions) if route else None,
                path_xy=list(route.points) if route else [],
                route_poses=route_poses,
                role_order=role_order,
                slots=dict(zip(frame.robot_ids, options.slots[i])) if route else None,
            ))
        full_timing = dict(
            timing,
            map_check_s=map_check_s,
            observation_delivery_s=delivery_s,
            sync_skew_s=frame.sync_skew_s,
            total_planning_s=map_check_s + timing['validation_s'] + timing['route_planning_s'],
            budget_s=ppo_inputs.COMPUTE_BUDGET,
        )
        return dict(
            status='planned',
            operation_id=frame.operation,
            goal_digest=frame.goal_digest,
            robot_ids=list(frame.robot_ids),
            leader_id=frame.leader,
            role_order=list(frame.role_order or frame.robot_ids),
            handover_epoch=frame.epoch,
            handover_locked=frame.handover_locked,
            map_revision=snapshot.revision,
            stamp=frame.stamp,
            timing=full_timing,
            candidates=candidates,
        )

    def infer_leader(self, backend: Any, operation_id: str | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
        backend._prepare()
        if not force_refresh:
            cached = backend.get_full_advice(operation_id)
            if cached is not None and backend._current_advice(operation_id) is not None:
                return dict(cached, source='leader_advice_cache')
        try:
            ppo_inputs, policy = self._get_policy()
            frame, _, delivery_s = self._build_team_frame(backend, operation_id, ppo_inputs=ppo_inputs)
            snapshot = self._get_grid_snapshot(backend, ppo_inputs)
            obs_key = (frame.sequence, frame.robot_ids)
            with self.lock:
                observer = self.observers.get(obs_key)
                if observer is None or observer.policy is not policy:
                    observer = ppo_inputs.Observer(policy)
                    self.observers[obs_key] = observer
                if observer.last is not None and observer.last.key == frame.key and frame.stamp <= observer.last.stamp:
                    existing = backend.get_full_advice(frame.operation)
                    if existing is not None:
                        return dict(existing, source='mission_agent_coordinator_cached')
                    return dict(status='unavailable', operation_id=frame.operation, reason_code='awaiting_newer_observation')
                result = observer.sample(frame, snapshot, ignore_cooldown=bool(force_refresh))
            if not result:
                return dict(status='unavailable', operation_id=frame.operation, reason_code='awaiting_sample_interval')
            result.update(
                binding_digest=self.binding.common_digest,
                instance_id=frame.instance,
                map_stamp=snapshot.stamp,
                frame_id=self.binding.raw['map_frame'],
                source='mission_agent_coordinator',
            )
            if isinstance(result.get('timing'), dict):
                result['timing']['observation_delivery_s'] = delivery_s
                self.latest_timing = dict(result['timing'])
            backend.record_coordinator_advice(result)
            return result
        except Exception as exc:
            return dict(status='unavailable', operation_id=operation_id,
                        reason_code=str(exc)[:160] or type(exc).__name__)

    def assign_leader(self, backend: Any, operation_id: str, leader_id: str, *,
                      proposal: Mapping[str, Any] | None = None,
                      role_order: list[str] | None = None,
                      route_poses: list[list[float]] | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        backend._prepare()
        if not self.binding.leader_handover:
            return dict(status='rejected', operation_id=operation_id, reason_code='handover_disabled')
        summary = self.summarize_team(backend, operation_id)
        if summary.get('operation_id') != operation_id:
            return dict(status='rejected', operation_id=operation_id, reason_code='operation_not_active')
        robot_ids = summary['robot_ids']
        if len(robot_ids) != 3 or leader_id not in robot_ids:
            return dict(status='rejected', operation_id=operation_id, reason_code='invalid_target_leader')
        if summary['blockers']:
            return dict(status='rejected', operation_id=operation_id, reason_code=summary['blockers'][0],
                        blockers=summary['blockers'])
        current_leader = summary['leader_id']
        current_epoch = summary['handover_epoch']
        if leader_id == current_leader and proposal is None:
            return dict(status='unchanged', operation_id=operation_id, leader_id=current_leader,
                        handover_epoch=current_epoch, role_order=summary['role_order'])

        obs_entry = backend.get_observation(operation_id)
        if obs_entry is None:
            return dict(status='rejected', operation_id=operation_id, reason_code='waiting_for_team_observation')
        obs_msg = obs_entry[1]
        goal_digest = obs_msg.goal_digest
        # Never accept a caller-authored path or stamp a cached route with
        # a new epoch. Replan on the trusted map and compare any supplied
        # proposal with the candidate computed for this operation.
        def reject(reason):
            return dict(status='rejected', operation_id=operation_id, reason_code=reason)

        if leader_id == current_leader:
            return reject('invalid_target_leader')
        planned = self.plan_routes(backend, operation_id)
        if planned.get('status') != 'planned':
            return reject(planned.get('reason_code', 'candidate_route_unavailable'))
        if (planned['goal_digest'] != goal_digest or planned['handover_epoch'] != current_epoch
                or planned['leader_id'] != current_leader or planned['handover_locked']
                or planned['robot_ids'] != robot_ids):
            return reject('handover_state_changed')
        candidate = next((c for c in planned['candidates'] if c['robot_id'] == leader_id), None)
        if not candidate or not candidate['route_available']:
            return reject('candidate_route_unavailable')
        poses, order = candidate['route_poses'], candidate['role_order']
        if (not 2 <= len(poses) <= 512 or len(order) != 3 or set(order) != set(robot_ids)
                or order[0] != leader_id or any(not self.binding.inside(p[:2]) for p in poses)):
            return reject('invalid_handover_proposal')
        normalized = dict(binding_digest=self.binding.common_digest, operation_id=operation_id,
            goal_digest=goal_digest, from_epoch=current_epoch, handover_epoch=current_epoch+1,
            from_leader_id=current_leader, to_leader_id=leader_id, role_order=order,
            route_poses=poses, map_revision=planned['map_revision'], advice_stamp=planned['stamp'])
        normalized['proposal_digest'] = handover_digest(normalized)
        if ((role_order is not None and role_order != order)
                or (route_poses is not None and route_poses != poses)
                or (proposal is not None and any(proposal.get(k) != v for k, v in normalized.items()
                                                if k != 'advice_stamp'))):
            return reject('handover_candidate_mismatch')
        try:
            ppo_inputs, _ = self._load_ppo_modules()
            snapshot = self._get_grid_snapshot(backend, ppo_inputs)
            frame, _, _ = self._build_team_frame(backend, operation_id, ppo_inputs=ppo_inputs)
        except (ValueError, RuntimeError) as exc:
            return reject(str(exc))
        latest = self.summarize_team(backend, operation_id)
        if (latest['blockers'] or snapshot.revision != planned['map_revision']
                or frame.goal_digest != goal_digest or frame.epoch != current_epoch
                or frame.leader != current_leader or frame.instance != obs_msg.instance_id
                or frame.handover_locked or not 0 <= frame.stamp-planned['stamp'] <= PROFILE['feedback_timeout']
                or time.perf_counter()-started > ppo_inputs.COMPUTE_BUDGET):
            return reject('handover_state_changed')
        backend.dispatch_handover(
            normalized,
            mission_elapsed_s=frame.observation.time_s,
            stage_elapsed_s=frame.stage_elapsed,
            coordinator_id='coordinator:' + str(self.config.get('placement', 'mission_agent')),
        )
        return dict(
            status='dispatched',
            operation_id=operation_id,
            from_epoch=int(current_epoch),
            handover_epoch=int(current_epoch) + 1,
            from_leader_id=current_leader,
            to_leader_id=leader_id,
            role_order=order,
            proposal_digest=normalized['proposal_digest'],
            route_poses=poses,
            dispatch_latency_s=time.perf_counter() - started,
        )
