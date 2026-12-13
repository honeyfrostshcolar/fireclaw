import copy
import hashlib
import json
import math
from pathlib import Path

import pytest
from abc_formation_runtime.engine import Participant, StopWindow
from abc_formation_runtime.protocol import Binding, PROFILE_ID, validated_tf_time
from formation_fixture import ROOT, binding, goal


def observation(poses, velocities, t):
    return dict(poses=poses, velocities=velocities, odom_stamps=[t + 1, t + 1],
                odom_ok=[True, True], feedback_ok=True, scene_valid=True, navigation_busy=False,
                scan_ok=True, scan=dict(points=(), age=0.))


def simulate(*, mismatch=False, cancel=False, lose_lease=False, stale_stop=False, initial_poses=None, algorithm=None):
    bindings = [Binding(binding().raw, identity, algorithm) for identity in binding().robot_ids]
    actors = [Participant(b, goal(x=-.7 if mismatch and b.index == 1 else -.8), 0) for b in bindings]
    poses = initial_poses or [(-2., 0., 0.), (-2.85, .12, .18)]
    velocities = [(0., 0.), (0., 0.)]
    commands, moving = [], False
    triggered = None
    for step in range(4000):
        t = step * .05
        peers = [dict(actor.state(), received_at=t, instance_id=str(i)) for i, actor in enumerate(actors)]
        snapshot = observation(poses, velocities, t)
        if moving and triggered is None and (cancel or lose_lease or stale_stop):
            triggered = t
            if cancel or stale_stop:
                actors[0].request_stop('cancel_requested', t)
        if stale_stop and triggered is not None:
            snapshot['odom_ok'] = [False, False]
        command = [actor.tick(t, snapshot, peers[1 - i], not (lose_lease and triggered is not None and i == 0))
                   for i, actor in enumerate(actors)]
        commands.append(command)
        if all(actor.phase == 'moving' for actor in actors):
            moving = True
        poses = [(x + .05 * v * math.cos(yaw), y + .05 * v * math.sin(yaw), yaw + .05 * w)
                 for (x, y, yaw), (v, w) in zip(poses, command)]
        velocities = command
        if all(actor.terminal is not None for actor in actors):
            return actors, poses, commands
    raise AssertionError([actor.state() for actor in actors])


def test_two_independently_joined_controllers_reach_shared_goal_and_stop():
    actors, poses, _ = simulate()
    for actor in actors:
        assert actor.terminal['status'] == 'succeeded'
        assert actor.terminal['runtime_stopped']
        assert actor.terminal['resource_release_safe']
        assert actor.terminal['stop_sample_count'] >= 3
        assert actor.terminal['stop_observation_seconds'] >= .35
    assert math.hypot(poses[0][0] + .8, poses[0][1] - .3) < .04


def test_initial_front_point_match_does_not_mistake_a_reversed_follower_for_formed():
    actors = [Participant(binding(identity), goal(), 0) for identity in binding().robot_ids]
    poses = [(-2., 0., 0.), (-2.4, 0., math.pi)]
    for step in range(30):
        now = step * .05
        peers = [dict(actor.state(), received_at=now, instance_id=str(i)) for i, actor in enumerate(actors)]
        for i, actor in enumerate(actors):
            actor.tick(now, observation(poses, [(0., 0.)] * 2, now), peers[1-i], True)
            assert not actor.formation_ready and actor.phase != 'moving'


def test_initial_axle_and_heading_capture_can_recover_a_reversed_follower():
    actors, _, _ = simulate(initial_poses=[(-2., 0., 0.), (-2.4, 0., math.pi)])
    assert all(actor.terminal['status'] == 'succeeded' for actor in actors)


def test_forming_without_goal_error_progress_stops_both_before_the_task_deadline():
    actors = [Participant(binding(identity), goal(), 0) for identity in binding().robot_ids]
    poses = [(-2., 0., 0.), (-2.85, .12, .18)]
    for step in range(600):
        now = step * .05
        peers = [dict(actor.state(), received_at=now, instance_id=str(i)) for i, actor in enumerate(actors)]
        for i, actor in enumerate(actors):
            actor.tick(now, observation(poses, [(0., 0.)] * 2, now), peers[1-i], True)
        if all(actor.terminal for actor in actors):
            break
    assert now < 25.
    assert all(actor.terminal['status'] == 'failed' and actor.terminal['runtime_stopped']
               and actor.terminal['resource_release_safe']
               and actor.terminal['reason_code'] == 'formation_initialization_blocked' for actor in actors)


def test_unpaired_authorized_participant_never_commands_motion():
    actor = Participant(binding(), goal(), 0)
    for step in range(600):
        t = step * .05
        command = actor.tick(t, observation([(-2, 0, 0), (-2.6, 0, 0)], [(0, 0), (0, 0)], t), None, True)
        assert command == (0, 0)
    assert actor.terminal['status'] == 'failed'
    assert actor.terminal['reason_code'] == 'peer_join_timeout'


def test_goal_disagreement_never_starts_either_robot():
    actors, _, commands = simulate(mismatch=True)
    assert all(command == [(0., 0.), (0., 0.)] for command in commands)
    assert all(actor.terminal['status'] == 'failed' for actor in actors)


@pytest.mark.parametrize('case', ['cancel', 'lose_lease'])
def test_one_participant_cancellation_or_lease_loss_stops_both(case):
    actors, _, _ = simulate(**{case: True})
    for actor in actors:
        assert actor.terminal['runtime_stopped']
        assert actor.terminal['resource_release_safe']
        assert actor.command == (0, 0)
        assert actor.terminal['status'] == ('cancelled' if case == 'cancel' else 'failed')


def test_zero_output_without_fresh_stop_feedback_is_lost():
    actors, _, _ = simulate(stale_stop=True)
    assert all(actor.command == (0, 0) for actor in actors)
    assert all(actor.terminal['status'] == 'lost' for actor in actors)
    assert all(not actor.terminal['resource_release_safe'] for actor in actors)


@pytest.mark.parametrize('case', ['success', 'cancel', 'lose_lease', 'stale_stop'])
def test_independent_slot_pursuit_backend_uses_identical_participant_and_stop_protocol(case):
    from abc_formation_runtime.controllers import SLOT_PURSUIT_FACTORY
    actors, _, _ = simulate(algorithm={'factory': SLOT_PURSUIT_FACTORY, 'config': {}},
                            **({case: True} if case != 'success' else {}))
    expected = {'success': 'succeeded', 'cancel': 'cancelled', 'lose_lease': 'failed', 'stale_stop': 'lost'}[case]
    assert all(actor.terminal['status'] == expected for actor in actors)
    assert all(actor.terminal['resource_release_safe'] == (case != 'stale_stop') for actor in actors)


def test_different_controller_configuration_is_part_of_the_join_contract():
    from abc_formation_runtime.controllers import SLOT_PURSUIT_FACTORY
    leader = binding()
    follower = Binding(leader.raw, leader.robot_ids[1], {'factory': SLOT_PURSUIT_FACTORY, 'config': {}})
    assert follower.common_digest != leader.common_digest
    assert Binding(follower.raw, follower.local_id).common_digest == follower.common_digest
    actors = [Participant(b, goal(), 0) for b in (leader, follower)]
    for step in range(120):
        now = step * .05
        peers = [dict(actor.state(), received_at=now) for actor in actors]
        for index, actor in enumerate(actors):
            assert actor.tick(now, observation([(-2., 0., 0.), (-2.6, 0., 0.)], [(0., 0.)] * 2, now),
                              peers[1-index], True) == (0., 0.)
    assert all(actor.terminal['status'] == 'failed' for actor in actors)
    assert all(actor.terminal['reason_code'] == 'peer_goal_mismatch' for actor in actors)


def test_replayed_stationary_packet_is_not_a_stop_witness():
    window = StopWindow()
    for step in range(100):
        assert not window.update(step * .05, 10., (0, 0), True)


@pytest.mark.parametrize('stamp', [99.6, 100., 100.001, 100.09])
def test_tf_clock_skew_uses_current_time_without_future_extrapolation(stamp):
    assert validated_tf_time(stamp, 100.) == min(stamp, 100.)


@pytest.mark.parametrize('stamp', [0., 99.49, 100.11, float('nan')])
def test_stale_invalid_and_substantially_future_tf_remain_rejected(stamp):
    with pytest.raises(ValueError):
        validated_tf_time(stamp, 100.)


@pytest.mark.parametrize('mutation', [
    lambda g: g.update(robot_ids=list(reversed(g['robot_ids']))),
    lambda g: g.update(robot_ids=[g['robot_ids'][0]] * 2),
    lambda g: g['reference_goal'].update(x=float('nan')),
    lambda g: g['reference_goal'].update(frame_id='other'),
    lambda g: g['reference_goal'].update(x=-3.3, yaw=0),
    lambda g: g.update(profile_id='untrusted'),
    lambda g: g.update(cmd_topic='/other/cmd_vel'),
])
def test_invalid_goal_or_binding_substitution_is_rejected(mutation):
    value = goal()
    mutation(value)
    with pytest.raises(ValueError):
        binding().goal(value)


def test_vendored_modules_match_pinned_source_hashes():
    vendor = ROOT / 'ros_ws/src/abc_formation_runtime/src/abc_formation_runtime/vendor'
    manifest = json.loads((vendor / 'UPSTREAM.json').read_text())
    assert manifest['commit'] == 'e0ec81ed65e03ac9bb285488124a7948cf46a330'
    for name, record in manifest['files'].items():
        assert hashlib.sha256((vendor / name).read_bytes()).hexdigest() == record['sha256']
    assert 'Redistribution and use' in (vendor / 'LICENSE').read_text()
