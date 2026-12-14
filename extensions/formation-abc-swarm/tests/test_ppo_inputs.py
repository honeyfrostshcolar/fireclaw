"""Optional integration tests against a trusted local leader_switch checkout."""
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

from abc_formation_runtime.protocol import Binding, digest
from formation_fixture import ROOT, goal

SOURCE = Path(os.environ.get('FIRECLAW_LEADER_SWITCH', ROOT.parents[2] / 'leader_switch'))
if not (SOURCE / 'simulation/mission_policy_inputs.py').is_file():
    pytest.skip('Optional leader_switch checkout is absent', allow_module_level=True)
torch = pytest.importorskip('torch')
np = pytest.importorskip('numpy')
sys.path.insert(0, str(SOURCE))
try:
    from abc_formation_runtime import ppo_inputs as ppo
finally:
    sys.path.pop(0)


@pytest.fixture(scope='module')
def policy():
    checkpoint = SOURCE / 'checkpoints/mission-ppo-final-v5/best.pt'
    if not checkpoint.is_file():
        pytest.skip('Optional mission-ppo-final-v5 checkpoint is absent')
    threads = torch.get_num_threads()
    torch.set_num_threads(1)
    try:
        yield ppo.Policy(checkpoint)
    finally:
        torch.set_num_threads(threads)


@pytest.fixture
def fleet():
    raw = json.loads((ROOT / 'config/gazebo_fleet.json').read_text())
    return Binding(raw, raw['members'][0]['robot_id'])


def header(t):
    return NS(stamp=NS(to_sec=lambda: t), frame_id='map')


def map_message():
    origin = NS(position=NS(x=-3.6, y=-3.6, z=0.), orientation=NS(x=0., y=0., z=0., w=1.))
    return NS(header=header(11.), data=[0]*36**2,
              info=NS(origin=origin, resolution=.2, width=36, height=36))


def team_message(fleet, *, clock=12., seq=None, operation='leg', xs=(-1.2, -1.8, -2.4),
                 y=-.5, target=(.2, -.5, 0.), leader_index=0, epoch=0, locked=False,
                 role_order=None, instance_id='node'):
    ids = list(fleet.robot_ids)
    xg, yg, yaw = target
    args = dict(goal(operation, xg, yg, yaw), robot_ids=ids)
    if seq is not None:
        args['sequence'] = seq
    else:
        seq = dict(id=operation, index=0, count=1)
    leader_id = ids[leader_index]
    order = list(role_order) if role_order is not None else [leader_id] + [r for r in ids if r != leader_id]
    return NS(header=header(clock), binding_digest=fleet.common_digest, instance_id=instance_id,
        operation_id=operation, goal_digest=digest(fleet.goal(args)), valid=True, phase='moving',
        sequence_id=seq['id'], stage_count=seq['count'], stage_index=seq['index'],
        mission_elapsed_s=clock-2., stage_elapsed_s=clock-2., mission_budget_s=seq['count']*180.,
        dwell_remaining_s=0., leader_id=leader_id, leader_relative_slots=False,
        handover_epoch=epoch, handover_locked=locked, role_order=order,
        robot_ids=ids, reference_goal=NS(x=xg, y=yg, theta=yaw),
        poses=[NS(x=x, y=y, theta=0.) for x in xs], linear_speeds=[.05, .04, .03],
        yaw_rates=[.01, .02, -.01], pose_stamps=[clock-.04]*3, odom_stamps=[clock-.02]*3)


def frame(fleet, **kwargs):
    msg = team_message(fleet, **kwargs)
    return ppo.read_frame(msg, fleet, msg.leader_id, msg.header.stamp.to_sec())


def test_occupancy_geometry_freshness_and_unknown_cells(fleet):
    raw = map_message()
    raw.data[7*36+15] = -1
    raw.data[8*36+15] = 100
    grid = ppo.read_grid(raw, fleet)
    assert grid.grid.grid[7, 15] == grid.grid.grid[8, 15] == 1
    assert grid.grid.grid[15, 7] == 0
    assert grid.grid.grid[0, :].all() and grid.grid.grid[:, -1].all()
    assert grid.revision != ppo.read_grid(map_message(), fleet).revision
    grid.check(12., grid.received)
    for ros_now, wall in [(17., grid.received), (11., grid.received+6), (10., grid.received)]:
        with pytest.raises(ValueError, match='map_stale'):
            grid.check(ros_now, wall)
    ppo.read_grid(raw, fleet, static=True).check(100., grid.received+90)
    raw.data[42] = 110
    with pytest.raises(ValueError, match='invalid_grid_cells'):
        ppo.read_grid(raw, fleet)
    raw.data.pop()
    with pytest.raises(ValueError, match='invalid_grid_geometry'):
        ppo.read_grid(raw, fleet)
    raw = map_message()
    raw.info.origin.orientation.z = .3
    with pytest.raises(ValueError, match='unsupported_map_origin'):
        ppo.read_grid(raw, fleet)
    raw.header.frame_id = 'odom'
    with pytest.raises(ValueError, match='map_frame_mismatch'):
        ppo.read_grid(raw, fleet)


@pytest.mark.parametrize('change,reason', [
    ({'valid': False}, 'team_not_moving'), ({'phase': 'stopping'}, 'team_not_moving'),
    ({'binding_digest': 'other'}, 'binding_mismatch'), ({'instance_id': ''}, 'binding_mismatch'),
    ({'goal_digest': 'other'}, 'goal_mismatch'), ({'stage_index': 1}, 'invalid_stage'),
    ({'odom_stamps': [11.7, 12., 12.]}, 'unsynchronized'),
    ({'pose_stamps': [11., 11., 11.]}, 'stale'), ({'linear_speeds': [.1]}, 'incomplete'),
    ({'yaw_rates': [0., math.nan, 0.]}, 'invalid_robot_state'),
    ({'mission_elapsed_s': 180.}, 'invalid_mission_clock')])
def test_reject_mixed_or_invalid_measurements(fleet, change, reason):
    msg = team_message(fleet)
    vars(msg).update(change)
    with pytest.raises(ValueError, match=reason):
        ppo.read_frame(msg, fleet, fleet.local_id, 12.)


def test_sender_roster_and_actual_incumbent(fleet):
    msg = team_message(fleet)
    a, b, c = fleet.robot_ids
    with pytest.raises(ValueError, match='binding_mismatch'):
        ppo.read_frame(msg, fleet, c, 12.)
    msg.leader_id = b
    msg.role_order = [b, a, c]
    row = ppo.read_frame(msg, fleet, b, 12.)
    assert row.observation.leader == 1 and row.leader == b
    msg.robot_ids = [b, a, c]
    with pytest.raises(ValueError, match='goal_mismatch'):
        ppo.read_frame(msg, fleet, b, 12.)
    msg.robot_ids = [a, b]
    with pytest.raises(ValueError, match='expected_three'):
        ppo.read_frame(msg, fleet, b, 12.)


def test_packet_matches_training_builder_with_abc_goal_yaw(fleet):
    from functools import partial
    row = frame(fleet, operation='second', seq=dict(id='leg', index=1, count=3))
    row = replace(row, stage_elapsed=2., dwell=3.)
    grid = ppo.read_grid(map_message(), fleet).grid
    obs = row.observation
    packet, options, timed_out = ppo.build_inputs(row, (obs,), grid, False)
    cfg = ppo.execution_config(row.vehicle)
    np.testing.assert_allclose(packet['limits'][:8], [.4, .2, 1., .3, .2, .08, .18, math.pi/12])
    simulator = ppo.FormationSimulator(grid, [p.position for p in obs.poses], [0.]*3, 0, cfg)
    planner = ppo.PosePlanner(grid, cfg.footprint, cfg.motion_limits, max_expansions=cfg.planner_max_expansions)
    planner.plan_for_robot = partial(planner.plan_for_robot, goal_yaw=0.)
    original, _ = ppo.build_mission_policy_inputs(simulator, [obs], stage=1, stage_started_s=8.,
        stage_count=3, deadline_s=540., dwell_remaining_s=3., task_event=False, planner=planner)
    assert packet.keys() == original.keys()
    for k in packet:
        np.testing.assert_allclose(packet[k], original[k], atol=1e-6, err_msg=k)
    assert not timed_out and packet['route_available'].all()
    assert packet['history'].shape == (5, 3, 8)
    assert packet['history_mask'].tolist() == [False]*4+[True]
    np.testing.assert_allclose(packet['history'][-1, :, 3:5], obs.commands)
    np.testing.assert_allclose(packet['mission_features'], [1/8, 1/8, 2/60, 530/540, .5, 0.])
    assert packet['action_mask'].tolist() == [True, False, False]
    assert packet['robot_local_occupancy'].shape == (3, 2, 17, 17)
    assert packet['robot_path_occupancy'].shape == (3, 2, 64, 17)
    for i, route in enumerate(options.routes):
        assert route.points[-1] == pytest.approx(obs.task_goal)
        assert route.poses[-1].yaw == pytest.approx(0.)
        assert options.slots[i][i] == (0., 0.)
        assert sorted(options.slots[i]) == [(-1.2, 0.), (-.6, 0.), (0., 0.)]
        assert packet['route_control'][i, 0] > 0.
    assert ppo.build_inputs(row, (obs,), grid, True)[0]['action_mask'].all()


def test_grid_changes_the_path_band_and_rejects_blocked_slots(fleet):
    row = frame(fleet)
    def build(raw):
        return ppo.build_inputs(row, (row.observation,), ppo.read_grid(raw, fleet).grid, True)[0]
    raw = map_message()
    free = build(raw)
    # The training band is 0.8 m wide. Intersect its left edge at y=-0.1.
    raw.data[17*36+13:17*36+16] = [-1]*3
    obstacle = build(raw)
    for name in ('robot_local_occupancy', 'robot_path_occupancy'):
        assert not np.array_equal(free[name][0, 0], obstacle[name][0, 0]), name
    raw = map_message()
    raw.data[15*36+16] = 100  # Second car's terminal slot.
    with pytest.raises(ValueError, match='terminal_slots_blocked'):
        build(raw)
    raw.data[15*36+12] = -1
    with pytest.raises(ValueError, match='team_footprint_blocked'):
        build(raw)


def test_each_planning_timeout_only_masks_its_candidate(fleet, monkeypatch):
    row = frame(fleet)
    grid = ppo.read_grid(map_message(), fleet).grid
    plan = ppo.PosePlanner.plan_for_robot
    blocked = {1}
    def delay(self, poses, robot, *args, **kwargs):
        if robot in blocked:
            raise ppo.ComputationBudgetExceeded()
        return plan(self, poses, robot, *args, **kwargs)
    monkeypatch.setattr(ppo.PosePlanner, 'plan_for_robot', delay)
    packet, options, timeout = ppo.build_inputs(row, (row.observation,), grid, True)
    assert timeout == {1} and options.routes[1] is None
    assert packet['action_mask'].tolist() == [True, False, True]
    blocked.update((0, 2))
    with pytest.raises(ValueError, match='no_route_within_budget'):
        ppo.build_inputs(row, (row.observation,), grid, True)


def test_real_v5_history_reset_and_reversal(fleet, policy):
    state = ppo.Observer(policy)
    snapshot = ppo.read_grid(map_message(), fleet, static=True)
    decisions = [state.sample(frame(fleet, clock=12.+i), snapshot) for i in range(5)]
    assert [x and x['history_frames'] for x in decisions] == [1, None, 3, None, 5]
    assert decisions[0]['suggested_leader_id'] == fleet.robot_ids[0]
    with pytest.raises(ValueError, match='out_of_order_frame'):
        state.sample(frame(fleet, clock=16.), snapshot)
    row = frame(fleet, operation='another', clock=17., xs=(.6, 0., -.6),
                y=0., target=(-2.3, 0., math.pi))
    advice = state.sample(row, snapshot)
    assert advice['history_frames'] == 1
    assert advice['suggested_leader_id'] == fleet.robot_ids[2]
    assert advice['leader_id'] == fleet.robot_ids[0] and advice['status'] == 'advisory'
    assert sum(c['probability'] for c in advice['candidates']) == pytest.approx(1.)
    json.dumps(advice, allow_nan=False)


def test_checkpoint_digest_checked_before_loading(tmp_path):
    path = tmp_path / 'best.pt'
    path.write_bytes(b'not a v5 checkpoint')
    with pytest.raises(ValueError, match='unexpected_v5_checkpoint_digest'):
        ppo.Policy(path)


def test_ros_stage_serialization_and_inflight_changes(fleet, policy, monkeypatch):
    """Exercise the generated wire type and observer, without opening any sockets."""
    import importlib.util
    from io import BytesIO
    rospy = pytest.importorskip('rospy')
    messages = pytest.importorskip('abc_formation_runtime.msg')
    from abc_formation_runtime.node import Runtime
    path = ROOT / 'ros_ws/src/abc_formation_runtime/nodes/ppo_observer.py'
    spec = importlib.util.spec_from_file_location('test_ppo_observer', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = []
    monkeypatch.setattr(rospy.Time, 'now', lambda: rospy.Time(12))
    monkeypatch.setattr(rospy, 'get_time', lambda: 12.)
    monkeypatch.setattr(rospy, 'Publisher', lambda *a, **kw: NS(publish=output.append))
    monkeypatch.setattr(rospy, 'Subscriber', lambda *a, **kw: None)
    expected = team_message(fleet, operation='second', seq=dict(id='leg', index=1, count=3))
    args = fleet.goal(dict(goal('second', .2, -.5, 0.), robot_ids=expected.robot_ids,
                           sequence=dict(id='leg', index=1, count=3)))
    publisher = Runtime.__new__(Runtime)
    publisher.binding, publisher.instance = fleet, expected.instance_id
    publisher.sequence_start = ('leg', 2.)
    publisher.observation_pub = NS(get_num_connections=lambda: 1, publish=output.append)
    publisher.session = NS(arguments=args, index=0, robot_ids=fleet.robot_ids, phase='moving',
                           goal_digest=digest(args), started=10., ready=True, peers_ready=True,
                           backing=False, target_ok=False)
    publisher.publish_observation(dict(feedback_ok=True, poses=[(p.x, p.y, p.theta) for p in expected.poses],
        pose_stamps=expected.pose_stamps, odom_stamps=expected.odom_stamps,
        velocities=list(zip(expected.linear_speeds, expected.yaw_rates))), 12.)
    buf = BytesIO()
    output.pop().serialize(buf)
    msg = messages.FormationObservation().deserialize(buf.getvalue())
    row = ppo.read_frame(msg, fleet, fleet.local_id, 12.)
    assert row.stage == 1 and row.count == 3 and row.stage_elapsed == 2.
    assert row.observation.time_s == 10. and row.budget == 540.
    assert row.observation.commands == tuple(zip(expected.linear_speeds, expected.yaw_rates))

    def evaluate(scorer, *, grid=True):
        node = module.ObserverNode(fleet, scorer, '/map', False)
        if grid:
            node.on_map(map_message())
        node.on_frame(msg, fleet.local_id)
        if scorer is not policy:
            scorer.node = node
        node.observe(fleet.local_id, node.pending[fleet.local_id])
    with pytest.raises(ValueError, match='waiting_for_occupancy_grid'):
        evaluate(policy, grid=False)

    class ChangeDuringInference:
        def __init__(self, change):
            self.change = change
        def score(self, packet):
            self.change(self.node)
            return policy.score(packet)

    def replace_map(node):
        grid = map_message()
        grid.data[36*5+5] = -1
        node.on_map(grid)
    def stop(node):
        node.on_frame(NS(valid=False, phase='stopping'), fleet.local_id)
    with pytest.raises(ValueError, match='map_changed_during_planning'):
        evaluate(ChangeDuringInference(replace_map))
    with pytest.raises(ValueError, match='team_not_moving'):
        evaluate(ChangeDuringInference(stop))
    assert not output
    evaluate(policy)
    data = json.loads(output.pop().data)
    assert data['status'] == 'advisory' and data['stage_index'] == 1 and data['stage_count'] == 3
    assert data['sequence_id'] == 'leg' and data['stage_remaining_s'] == 178.
    assert data['mission_remaining_s'] == 530.
    assert data['robot_ids'] == expected.robot_ids and data['goal_digest'] == expected.goal_digest


def test_reject_an_unvalidated_motion_profile(fleet):
    from abc_formation_runtime.controllers import SLOT_PURSUIT_FACTORY
    binding = Binding(fleet.raw, fleet.local_id, dict(factory=SLOT_PURSUIT_FACTORY, config={}))
    with pytest.raises(ValueError, match='unsupported_controller_profile'):
        frame(binding)


def test_handover_observer_preserves_history_locks_and_builds_proposal(fleet, policy, monkeypatch):
    import importlib.util
    from abc_formation_runtime.protocol import handover_digest
    rospy = pytest.importorskip('rospy')
    path = ROOT / 'ros_ws/src/abc_formation_runtime/nodes/ppo_observer.py'
    spec = importlib.util.spec_from_file_location('test_ppo_observer_handover', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = []
    clock = [12.]
    monkeypatch.setattr(rospy, 'get_time', lambda: clock[0])
    monkeypatch.setattr(rospy, 'Publisher', lambda *a, **kw: NS(publish=output.append))
    monkeypatch.setattr(rospy, 'Subscriber', lambda *a, **kw: None)
    node = module.ObserverNode(fleet, policy, '/map', True)
    node.on_map(map_message())
    a, b, c = fleet.robot_ids

    # 1. Leader A at epoch=0 triggers turnaround proposal to C.
    msg0 = team_message(fleet, clock=12., xs=(.6, 0., -.6), y=0., target=(-2.3, 0., math.pi))
    node.on_frame(msg0, a)
    node.observe(a, node.pending[a])
    advice = json.loads(output.pop().data)
    prop = advice['handover_proposal']
    assert advice['suggested_leader_id'] == c and prop is not None
    assert prop['from_epoch'] == 0 and prop['handover_epoch'] == 1
    assert prop['from_leader_id'] == a and prop['to_leader_id'] == c
    assert prop['role_order'] == [c, b, a]
    assert prop['proposal_digest'] == handover_digest(prop)
    assert math.dist(prop['route_poses'][-1][:2], (-2.3, 0.)) < .05

    # 2. While locked during handover, observer keeps history (2 -> 3 frames) without proposing.
    for t, lid, inst, ep in ((13., a, 'node', 0), (14., c, 'node-c', 1)):
        clock[0] = t
        m = team_message(fleet, clock=t, xs=(.6, 0., -.6), y=0., target=(-2.3, 0., math.pi),
                         leader_index=fleet.robot_ids.index(lid), instance_id=inst,
                         epoch=ep, locked=True, role_order=[c, b, a] if ep else [a, b, c])
        node.on_frame(m, lid)
        node.observe(lid, node.pending[lid])
        assert not output

    # 3. Once unlocked at epoch=1, C resumes evaluation with preserved 4-frame history!
    clock[0] = 15.
    m3 = team_message(fleet, clock=15., xs=(.6, 0., -.6), y=0., target=(-2.3, 0., math.pi),
                      leader_index=2, instance_id='node-c', epoch=1, locked=False, role_order=[c, b, a])
    node.on_frame(m3, c)
    node.observe(c, node.pending[c])
    resumed = json.loads(output.pop().data)
    assert resumed['leader_id'] == c and resumed['handover_epoch'] == 1
    assert resumed['history_frames'] == 4
    assert resumed['role_order'] == [c, b, a]


def test_ros_handover_message_roundtrip_and_runtime_inputs(fleet, monkeypatch):
    from collections import deque
    from io import BytesIO
    rospy = pytest.importorskip('rospy')
    messages = pytest.importorskip('abc_formation_runtime.msg')
    from abc_formation_runtime.engine import Participant
    from abc_formation_runtime.node import Runtime
    from abc_formation_runtime.protocol import handover_digest
    a, b, c = fleet.robot_ids
    args = fleet.goal(dict(goal('handover-rt', -2.3, 0., math.pi), robot_ids=list(fleet.robot_ids)))
    actor = Participant(fleet, args, 10.)
    actor.phase = 'moving'
    actor.peers_ready = actor.ready = actor.joint_started = True
    actor.leader_history = [(-.6, 0., 0.)]

    published = []
    monkeypatch.setattr(rospy.Time, 'now', lambda: rospy.Time(12))
    monkeypatch.setattr(rospy, 'get_time', lambda: 12.)
    rt = Runtime.__new__(Runtime)
    rt.binding, rt.instance = fleet, 'inst-a'
    rt.session = actor
    rt.sequence_start = ('handover-rt', 10.)
    rt.pending_handovers = deque(maxlen=8)
    rt.handover_pub = NS(publish=published.append)
    rt.pending_advice = None

    poses = [(.6, 0., 0.), (0., 0., 0.), (-.6, 0., 0.)]
    prop = dict(from_epoch=0, handover_epoch=1, from_leader_id=a, to_leader_id=c,
                role_order=[c, b, a], route_poses=[[-.6, 0., 0.], [-.6, 0., math.pi], [-2.3, 0., math.pi]])
    rt.pending_advice = (12., dict(status='advisory', operation_id=args['operation_id'],
        goal_digest=actor.goal_digest, leader_id=a, suggested_leader_id=c, stamp=11.9,
        handover_proposal=dict(prop, binding_digest=fleet.common_digest, operation_id=args['operation_id'],
                               goal_digest=actor.goal_digest, proposal_digest=handover_digest(dict(
                                   prop, binding_digest=fleet.common_digest, operation_id=args['operation_id'],
                                   goal_digest=actor.goal_digest)))))
    obs = dict(poses=poses, feedback_ok=True)
    rt._process_handover_inputs(obs, 12.)
    assert actor.handover_state == 'confirming'
    rt.publish_handover()
    buf = BytesIO()
    published.pop().serialize(buf)
    wire = messages.LeaderHandover().deserialize(buf.getvalue())
    assert wire.to_leader_id == c and list(wire.role_order) == [c, b, a]
    # Follower B parses the wire LeaderHandover cleanly into confirming.
    fb = Binding(fleet.raw, b)
    follower = Participant(fb, args, 10.)
    follower.phase = 'moving'
    rt_b = Runtime.__new__(Runtime)
    rt_b.binding, rt_b.instance = fb, 'inst-b'
    rt_b.session = follower
    rt_b.pending_handovers = deque([(12., wire)], maxlen=8)
    rt_b.pending_advice = None
    rt_b._process_handover_inputs(obs, 12.)
    assert follower.handover_state == 'confirming'
    assert follower.handover_proposal_digest == actor.handover_proposal_digest
