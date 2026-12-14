"""Centralized Mission-Agent coordinator & ARM resource-separation tests."""
from collections import deque
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from abc_formation_runtime.engine import Participant
from abc_formation_runtime.protocol import Binding, PROFILE_ID, digest
from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.plugin.sdk_adapter import normalize_registered_tool
import formation_test_plugin as PLUGIN
from formation_fixture import ROOT


def _fleet_raw(*, coordinator=None):
    raw = json.loads((ROOT / 'config/gazebo_fleet.json').read_text())
    raw['leader_handover'] = True
    if coordinator is not None:
        raw['coordinator'] = coordinator
    return raw


def _register_host(*, role='mission_agent', coordinator_config=None, binding_obj=None):
    host = FireClawPluginHost()
    cfg = dict(enabled=True, binding_file='config/gazebo_fleet.json',
               local_robot_id=(binding_obj.local_id if binding_obj else 'gazebo_turtlebot3'))
    if coordinator_config is not None:
        cfg['coordinator'] = coordinator_config
    def activate(api):
        PLUGIN.register(SimpleNamespace(
            mode='simulation', role=role, root_dir=ROOT,
            config=cfg, services={'adapter': 'ros1'},
            register_tool=api.register_tool,
            register_physical_tool=api.register_physical_tool,
            register_service=api.register_service,
        ))
    host.activate(PLUGIN.PLUGIN_ID, activate, trust_level='trusted')
    return host


def test_robot_and_plugin_imports_require_no_torch_numpy_or_leader_switch():
    code = """
import sys
import abc_formation_runtime.engine
import abc_formation_runtime.protocol
import abc_formation_runtime.vehicle
import abc_formation_runtime.evaluation
import abc_formation_runtime.obstacle_avoidance
import plugin.entrypoint
import plugin.adapter
import plugin.coordinator
import plugin.planning
bad = [m for m in ('torch', 'numpy', 'leader_switching', 'simulation') if m in sys.modules]
assert not bad, bad
"""
    env = dict(PYTHONPATH=f"{ROOT}:{ROOT / 'ros_ws/src/abc_formation_runtime/src'}:{ROOT.parents[1] / 'src'}")
    proc = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, check=True)
    assert proc.returncode == 0


def test_centralized_coordinator_tools_restricted_to_mission_agent(tmp_path):
    host = _register_host(role='mission_agent')
    mission_only = (
        'list_formation_candidates', 'propose_joint_formation', 'propose_formation_sequence',
        'inspect_formation_deployment', 'summarize_formation_team',
        'plan_formation_routes', 'infer_formation_leader', 'assign_formation_leader',
    )
    for name in mission_only:
        spec = normalize_registered_tool(host.get('tool', name).value)
        assert tuple(spec.roles) == ('mission_agent',), name

    robot_profile = deployment_profile_from_config(
        {'id': 'arm-car', 'mode': 'simulation'}, role='robot_agent',
        default_workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,))
    robot_tools = AgentToolRuntime(plugin_host=host, profile=robot_profile)
    for name in mission_only:
        res = robot_tools.execute(name, {'operation_id': 'op', 'leader_id': 'gazebo_turtlebot3'} if name == 'assign_formation_leader' else {})
        assert res.status == 'blocked' and res.decision.reason_code == 'agent_tool_role_mismatch'

    # Local robot safety tools remain unavailable to mission_agent.
    assert host.get('physical_capability', 'execute_formation') is None
    assert host.get('tool', 'cancel_formation') is None


def test_coordinator_config_enters_digest_only_when_configured_and_validates():
    base = Binding(_fleet_raw(), 'gazebo_turtlebot3')
    with_coord = Binding(_fleet_raw(coordinator={
        'placement': 'designated_node',
        'leader_switch_authority': 'coordinator_only',
        'torch_threads': 2,
    }), 'gazebo_turtlebot3')
    assert base.common_digest != with_coord.common_digest
    assert with_coord.coordinator['placement'] == 'designated_node'
    assert with_coord.coordinator['leader_switch_authority'] == 'coordinator_only'
    assert with_coord.coordinator['torch_threads'] == 2
    with pytest.raises(ValueError, match='placement'):
        Binding(_fleet_raw(coordinator={'placement': 'cloud'}), 'gazebo_turtlebot3')
    with pytest.raises(ValueError, match='torch_threads'):
        Binding(_fleet_raw(coordinator={'torch_threads': 0}), 'gazebo_turtlebot3')


def test_inspect_deployment_works_offline_and_detects_missing_dependencies():
    host = _register_host(role='mission_agent', coordinator_config={'ppo_source': '/nonexistent/ppo'})
    backend = host.get('service', PLUGIN.BACKEND_SERVICE).value
    report = backend.inspect_deployment()
    assert report['status'] == 'ready'
    assert report['hardware']['cpu_count'] >= 1
    assert report['dependencies']['robot_pytorch_required'] is False
    assert not report['dependencies']['leader_switch_available']
    assert report['coordinator']['placement'] == 'mission_agent'


@dataclass
class _Quat:
    x: float = 0.
    y: float = 0.
    z: float = 0.
    w: float = 1.


@dataclass
class _Point:
    x: float = 0.
    y: float = 0.
    z: float = 0.


@dataclass
class _Pose2D:
    x: float = 0.
    y: float = 0.
    theta: float = 0.


class _StubRos:
    def __init__(self, now=12.0):
        self.now = now

    class Time:
        @staticmethod
        def now():
            return SimpleNamespace(to_sec=lambda: 12.0)

    def get_time(self):
        return self.now


class _StubPublisher:
    def __init__(self):
        self.published = []

    def publish(self, msg):
        self.published.append(msg)


def _setup_live_backend(coordinator_config=None):
    host = _register_host(role='mission_agent', coordinator_config=coordinator_config)
    backend = host.get('service', PLUGIN.BACKEND_SERVICE).value
    backend.ros = _StubRos(12.0)
    backend._pose2d_cls = _Pose2D
    backend.handover_pub = _StubPublisher()
    backend.messages = SimpleNamespace(LeaderHandover=lambda **kw: SimpleNamespace(header=SimpleNamespace(frame_id='', stamp=None), **kw))

    ids = list(backend.binding.robot_ids)
    goal_req = dict(operation_id='op-coord-1', robot_ids=ids, profile_id=PROFILE_ID,
                    reference_goal=dict(frame_id='map', x=-2.5, y=-0.5, yaw=math.pi))
    goal_d = digest(backend.binding.goal(goal_req))
    poses = [(-0.6, -0.5, 0.0), (-1.2, -0.5, 0.0), (-1.8, -0.5, 0.0)]
    import time
    now_w = time.monotonic()
    for i, r in enumerate(ids):
        backend.states[r] = (now_w, SimpleNamespace(
            robot_id=r, binding_digest=backend.binding.common_digest,
            operation_id='op-coord-1', goal_digest=goal_d,
            phase='moving', reason_code='', ready=True, formation_ready=True,
            handover_epoch=0, handover_state='none', handover_leader_id=ids[0],
            handover_role_order=ids, handover_ready=False, instance_id='inst-' + r,
        ))
        yaw = poses[i][2]
        backend.odometry[r] = (now_w, SimpleNamespace(
            header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 12.0)),
            pose=SimpleNamespace(pose=SimpleNamespace(position=_Point(poses[i][0], poses[i][1], 0.),
                                                     orientation=_Quat(z=math.sin(yaw / 2), w=math.cos(yaw / 2)))),
            twist=SimpleNamespace(twist=SimpleNamespace(linear=_Point(0.2, 0., 0.), angular=_Point(0., 0., 0.))),
        ))
        backend.scans[r] = (now_w, SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 12.0))))
    obs_msg = SimpleNamespace(
        header=SimpleNamespace(frame_id='map', stamp=SimpleNamespace(to_sec=lambda: 12.0)),
        binding_digest=backend.binding.common_digest,
        goal_digest=goal_d,
        operation_id='op-coord-1',
        instance_id='inst-' + ids[0],
        robot_ids=ids,
        leader_id=ids[0],
        phase='moving',
        sequence_id='op-coord-1',
        leader_relative_slots=True,
        handover_epoch=0,
        handover_locked=False,
        role_order=ids,
        stage_index=0,
        stage_count=1,
        stage_elapsed_s=2.0,
        mission_elapsed_s=2.0,
        mission_budget_s=180.0,
        dwell_remaining_s=0.0,
        reference_goal=_Pose2D(-2.5, -0.5, math.pi),
        poses=[_Pose2D(*p) for p in poses],
        pose_stamps=[12.0, 11.98, 11.97],
        odom_stamps=[12.0, 11.99, 11.98],
        linear_speeds=[0.2, 0.2, 0.2],
        yaw_rates=[0.0, 0.0, 0.0],
        valid=True,
    )
    backend.observations['op-coord-1'] = (now_w, obs_msg, ids[0])
    return backend, ids, goal_req


def test_summarize_team_and_ppo_planning_inference_assignment_with_real_source(monkeypatch):
    ppo_source = Path(os.environ.get('FIRECLAW_LEADER_SWITCH', ROOT.parents[2] / 'leader_switch'))
    if not (ppo_source / 'checkpoints/mission-ppo-final-v5/best.pt').is_file():
        pytest.skip('leader_switch v5 checkpoint not present')
    monkeypatch.syspath_prepend(str(ppo_source))
    pytest.importorskip('torch')
    np = pytest.importorskip('numpy')
    from abc_formation_runtime.ppo_inputs import GridSnapshot
    from simulation.world import MapGrid

    backend, ids, goal_req = _setup_live_backend({'ppo_source': str(ppo_source), 'torch_threads': 1})
    cells = np.zeros((100, 100), dtype=bool)
    grid = MapGrid(cells, 0.1, (-5.0, -5.0))
    import time
    backend.grid_snapshot = (GridSnapshot(grid, 'rev-1', 12.0, time.monotonic(), True), time.monotonic(), True)

    summary = backend.summarize_team('op-coord-1')
    assert summary['status'] == 'synchronized'
    assert summary['handover_dispatch_ready'] is True
    assert summary['sync_metrics']['observation_sync_skew_s'] == pytest.approx(0.03)
    assert summary['sync_metrics']['sync_within_budget'] is True

    # 1. Candidate route planning without invoking PyTorch inference.
    planned = backend.plan_routes('op-coord-1')
    assert planned['status'] == 'planned'
    assert len(planned['candidates']) == 3
    assert all(c['route_available'] and c['planning_status'] == 'planned' for c in planned['candidates'])
    assert len(planned['timing']['per_candidate_planning_s']) == 3
    assert planned['timing']['route_planning_s'] > 0
    assert all(c['duration_s'] > 0 and c['length_m'] > 0 for c in planned['candidates'])
    assert backend._coordinator.policy is None

    # 2. CPU PPO inference + decomposed grid/planning/inference timings.
    # Load/cache the pinned CPU model on the coordinator first (in real ROS,
    # background callbacks continuously refresh observations during cold load).
    backend._coordinator._get_policy()
    fresh_w = time.monotonic()
    for r in ids:
        backend.states[r] = (fresh_w, backend.states[r][1])
    backend.observations['op-coord-1'] = (fresh_w, backend.observations['op-coord-1'][1], ids[0])
    inferred = backend.infer_leader('op-coord-1', force_refresh=True)
    assert inferred['status'] == 'advisory', inferred
    assert 50_000 <= inferred['model_parameters'] <= 80_000
    assert inferred['torch_device'] == 'cpu' and inferred['torch_threads'] == 1
    assert inferred['timing']['grid_feature_s'] > 0
    assert inferred['timing']['inference_s'] > 0
    assert inferred['timing']['route_planning_s'] > 0
    assert inferred['suggested_leader_id'] in ids

    # 3. Centralized role assignment from Mission Agent -> publishes LeaderHandover onto /handover.
    target = ids[2]
    rejected = backend.assign_leader('op-coord-1', target, role_order=ids[::-1],
        route_poses=[[-1.8, -.5, 0.], [1., 2., 0.], [-2.5, -.5, math.pi]])
    assert rejected['reason_code'] == 'handover_candidate_mismatch'
    assert not backend.handover_pub.published
    dispatched = backend.assign_leader('op-coord-1', target)
    assert dispatched['status'] == 'dispatched'
    assert dispatched['to_leader_id'] == target and dispatched['role_order'][0] == target
    assert len(backend.handover_pub.published) == 1
    msg = backend.handover_pub.published[0]
    assert msg.to_leader_id == target and msg.handover_epoch == 1
    assert msg.binding_digest == backend.binding.common_digest

    # Deploy readiness check now includes live parameter count & timings.
    deploy = backend.inspect_deployment('op-coord-1')
    assert deploy['model']['parameter_count'] == inferred['model_parameters']
    assert deploy['measured_timing']['inference_s'] == inferred['timing']['inference_s']


def test_local_coordinator_authority_matches_the_shared_binding():
    cfg = {'leader_switch_authority': 'coordinator_only', 'placement': 'designated_node'}
    host = _register_host(role='robot_agent', coordinator_config=cfg)
    binding = host.get('service', PLUGIN.BACKEND_SERVICE).value.binding
    assert binding.coordinator['leader_switch_authority'] == 'coordinator_only'
    local = dict(cfg, ppo_source='../../../leader_switch', torch_threads=2)
    assert binding.common_digest == Binding(_fleet_raw(coordinator=local), binding.local_id).common_digest
    assert binding.common_digest != Binding(_fleet_raw(), binding.local_id).common_digest


def test_summary_rejects_other_operations_stale_frames_and_mixed_roles():
    backend, ids, _ = _setup_live_backend()
    op = 'op-coord-1'
    received, msg, sender = backend.observations[op]
    backend.states['bystander'] = backend.states[ids[1]]
    assert backend.summarize_team(op)['status'] == 'synchronized'
    backend.observations[op] = received-1, msg, sender
    assert 'sync_or_heartbeat_timeout' in backend.summarize_team(op)['blockers']
    backend.observations[op] = received, msg, sender
    backend.states[ids[2]][1].operation_id = 'other'
    assert 'missing_member_state' in backend.summarize_team(op)['blockers']
    backend.states[ids[2]][1].operation_id = op
    backend.states[ids[2]][1].handover_role_order = ids[::-1]
    assert 'handover_state_inconsistent' in backend.summarize_team(op)['blockers']


def test_coordinator_only_authority_ignores_raw_advice_and_accepts_dispatched_handover(monkeypatch):
    pytest.importorskip('rospy')
    pytest.importorskip('abc_formation_runtime.msg')
    from abc_formation_runtime.node import Runtime

    raw = _fleet_raw(coordinator={'placement': 'mission_agent', 'leader_switch_authority': 'coordinator_only'})
    ids = [m['robot_id'] for m in raw['members']]
    goal_req = dict(operation_id='op-auth', robot_ids=ids, profile_id=PROFILE_ID,
                    reference_goal=dict(frame_id='map', x=-2.5, y=-0.5, yaw=math.pi))
    actor = Participant(Binding(raw, ids[0]), goal_req, 0.)
    poses = [(-0.6, -0.5, 0.0), (-1.2, -0.5, 0.0), (-1.8, -0.5, 0.0)]
    vels = [(0.0, 0.0)] * 3
    for step in range(30):
        t = step * 0.05
        peers = {r: dict(actor.state(), robot_id=r, ready=True, phase='moving',
                         formation_ready=True, received_at=t, instance_id=r) for r in ids[1:]}
        actor.tick(t, dict(poses=poses, velocities=vels, odom_ok=[True]*3, odom_stamps=[t]*3,
                           feedback_ok=True, scan=dict(points=(), age=0.), scan_ok=True,
                           scene_valid=True, navigation_busy=False), peers, True)
    assert actor.phase == 'moving' and actor.handover_state == 'none'

    # Simulate node._process_handover_inputs receiving passive /leader_advice under coordinator_only.
    stub_node = SimpleNamespace(
        binding=actor.binding,
        session=actor,
        pending_handovers=deque(),
        pending_advice=(2.0, dict(
            status='advisory', operation_id='op-auth', goal_digest=actor.goal_digest,
            leader_id=ids[0], stamp=2.0,
            handover_proposal=dict(from_epoch=0, handover_epoch=1, from_leader_id=ids[0],
                                   to_leader_id=ids[2], role_order=[ids[2], ids[1], ids[0]],
                                   route_poses=[[-1.8, -0.5, 0.], [-2.5, -0.5, math.pi]],
                                   proposal_digest='deadbeef'),
        )),
        sequence_start=None,
    )
    Runtime._process_handover_inputs(stub_node, dict(poses=poses, feedback_ok=True), 2.0)
    assert actor.handover_state == 'none'

    # Now deliver the centralized coordinator's /handover message -> accepted into confirming!
    from abc_formation_runtime.protocol import handover_digest
    prop = dict(binding_digest=actor.binding.common_digest, operation_id='op-auth',
                goal_digest=actor.goal_digest, from_epoch=0, handover_epoch=1,
                from_leader_id=ids[0], to_leader_id=ids[2],
                role_order=[ids[2], ids[1], ids[0]],
                route_poses=[[-1.8, -0.5, 0.0], [-1.8, -0.5, math.pi], [-2.5, -0.5, math.pi]])
    prop['proposal_digest'] = handover_digest(prop)
    handover_msg = SimpleNamespace(
        header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 2.0)),
        binding_digest=prop['binding_digest'], operation_id=prop['operation_id'],
        goal_digest=prop['goal_digest'], from_epoch=0, handover_epoch=1,
        from_leader_id=ids[0], to_leader_id=ids[2], role_order=prop['role_order'],
        route_poses=[_Pose2D(*p) for p in prop['route_poses']],
        proposal_digest=prop['proposal_digest'], map_revision='', advice_stamp=2.0,
        mission_elapsed_s=2.0, stage_elapsed_s=2.0,
    )
    import threading
    import rospy
    monkeypatch.setattr(rospy, 'get_time', lambda: 2.)
    stub_node.lock = threading.Lock()
    handover_msg.header.frame_id = 'map'
    handover_msg.instance_id = 'participant-instance'
    Runtime.handover_cb(stub_node, handover_msg)
    assert not stub_node.pending_handovers
    handover_msg.instance_id = 'coordinator:mission_agent'
    Runtime.handover_cb(stub_node, handover_msg)
    assert len(stub_node.pending_handovers) == 1
    stub_node.pending_handovers[0] = (2.0, stub_node.pending_handovers[0][1])
    Runtime._process_handover_inputs(stub_node, dict(poses=poses, feedback_ok=True), 2.0)
    assert actor.handover_state == 'confirming' and actor.handover_target_epoch == 1
