"""Distributed leader handover, two-phase commit and protective-stop tests."""
import json
import math
from pathlib import Path

import pytest

from abc_formation_runtime.engine import Participant
from abc_formation_runtime.protocol import Binding, PROFILE, handover_digest
from formation_fixture import ROOT, goal


def fleet_raw(*, handover=True):
    raw = json.loads((ROOT / 'config/gazebo_fleet.json').read_text())
    raw['leader_handover'] = handover
    return raw


def make_team(target=(-2.5, 0., math.pi), *, handover=True):
    raw = fleet_raw(handover=handover)
    ids = [m['robot_id'] for m in raw['members']]
    params = dict(goal(x=target[0], y=target[1], yaw=target[2]), robot_ids=ids)
    actors = {r: Participant(Binding(raw, r), params, 0.) for r in ids}
    return ids, actors


def make_proposal(actors, ids, to_leader, role_order, route_poses, *, epoch=1):
    sample = next(iter(actors.values()))
    proposal = dict(
        binding_digest=sample.binding.common_digest,
        operation_id=sample.arguments['operation_id'],
        goal_digest=sample.goal_digest,
        from_epoch=epoch - 1,
        handover_epoch=epoch,
        from_leader_id=sample.leader_id,
        to_leader_id=to_leader,
        role_order=list(role_order),
        route_poses=[list(p) for p in route_poses],
    )
    proposal['proposal_digest'] = handover_digest(proposal)
    return proposal


def teammate_scan(poses, index):
    x, y, yaw = poses[index]
    inc = math.pi / 180.
    points = []
    for k in range(360):
        ang = -math.pi + k * inc + yaw
        dx, dy = math.cos(ang), math.sin(ang)
        best = math.inf
        for j, (ox, oy, _) in enumerate(poses):
            if j == index:
                continue
            rx, ry = x - ox, y - oy
            b = rx * dx + ry * dy
            c = rx * rx + ry * ry - .15 * .15
            disc = b * b - c
            if disc >= 0:
                d = -b - math.sqrt(disc)
                if .12 <= d < best:
                    best = d
        if math.isfinite(best):
            points.append((best * math.cos(-math.pi + k * inc), best * math.sin(-math.pi + k * inc), inc))
    return dict(points=tuple(points), age=.02)


def step_world(actors, ids, poses, velocities, now, *, drop_peer=None, freeze=None, odom_ok=None, sense_teammates=False):
    peers = {r: dict(actor.state(), received_at=now, instance_id=r, robot_id=r)
             for r, actor in actors.items()}
    if drop_peer is not None:
        peers.pop(drop_peer, None)
    commands = []
    for i, r in enumerate(ids):
        observed = dict(
            poses=poses,
            velocities=velocities,
            feedback_ok=True,
            odom_stamps=[now + 1.] * len(ids),
            odom_ok=odom_ok or [True] * len(ids),
            scan_ok=True,
            scan=teammate_scan(poses, i) if sense_teammates else dict(points=(), age=0.),
            scene_valid=True,
            navigation_busy=False,
        )
        commands.append(actors[r].tick(now, observed, peers, True))
    # Invariant: never let two robots command non-zero motion while claiming leadership.
    active_leaders = [r for r, cmd in zip(ids, commands) if actors[r].is_leader and cmd != (0., 0.)]
    assert len(active_leaders) <= 1, (now, active_leaders, {r: actors[r].state() for r in ids})
    if all(actors[r].handover_joint_committed for r in ids):
        assert len({actors[r].leader_id for r in ids}) == 1
    next_poses = []
    for i, ((x, y, yaw), (v, w)) in enumerate(zip(poses, commands)):
        if freeze is not None and i in freeze:
            next_poses.append((x, y, yaw))
        else:
            next_poses.append((x + .05 * v * math.cos(yaw), y + .05 * v * math.sin(yaw),
                               math.atan2(math.sin(yaw + .05 * w), math.cos(yaw + .05 * w))))
    return commands, next_poses


def test_turnaround_handover_commits_atomically_reforms_and_finishes():
    ids, actors = make_team((-2.5, 0., math.pi))
    a, b, c = ids
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    switched = unlocked = False
    for step in range(900):
        now = step * .05
        if not switched and all(actors[r].phase == 'moving' for r in ids):
            route = [(-1.2, 0., 0.), (-1.2, 0., math.pi), (-2.5, 0., math.pi)]
            proposal = make_proposal(actors, ids, c, [c, b, a], route, epoch=1)
            for r in ids:
                assert actors[r].receive_handover_proposal(proposal, poses, now)
            switched = True
        if switched and not unlocked:
            if all(actors[r].handover_state == 'none' for r in ids):
                unlocked = True
            else:
                assert all(actors[r].handover_locked for r in ids)
        velocities, poses = step_world(actors, ids, poses, velocities, now)
        if switched and all(actors[r].handover_state == 'confirming' for r in ids):
            assert velocities == [(0., 0.)] * 3
        if all(actors[r].terminal for r in ids):
            break
    assert switched and unlocked
    for r in ids:
        actor = actors[r]
        assert actor.robot_ids == tuple(ids)
        assert actor.handover_epoch == 1
        assert actor.leader_id == c
        assert actor.role_robot_ids == (c, b, a)
        assert actor.terminal and actor.terminal['status'] == 'succeeded'
        assert actor.terminal['runtime_stopped']
        assert actor.terminal['formation_achieved']
        assert actor.terminal['navigation_goal_reached']
        assert actor.terminal['formation_process_passed']


def test_new_leader_waits_for_peer_release_before_accepting_another_proposal():
    ids, actors = make_team()
    a, b, c = ids
    poses = [(0., 0., math.pi), (-.6, 0., math.pi), (-1.2, 0., math.pi)]
    route = [poses[2], (-2.5, 0., math.pi)]
    first = make_proposal(actors, ids, c, [c, b, a], route)
    for actor in actors.values():
        actor.phase = 'moving'
        actor.ready = True
        actor.propose_handover(first, poses, .1)
        actor._commit_handover(poses, .2)
    # C and A have locally completed. B's latest heartbeat still says reforming.
    leader = actors[c]
    leader._complete_handover(poses, .5)
    actors[a]._complete_handover(poses, .5)
    second = make_proposal(actors, ids, b, [b, c, a], [poses[1], route[-1]], epoch=2)
    step_world(actors, ids, poses, [(0., 0.)] * 3, .55)
    assert leader.handover_locked
    with pytest.raises(ValueError, match='handover_locked'):
        leader.propose_handover(second, poses, .56)
    actors[b]._complete_handover(poses, .6)
    step_world(actors, ids, poses, [(0., 0.)] * 3, .65)
    assert not leader.handover_locked
    leader.propose_handover(second, poses, .66)
    assert leader.handover_state == 'confirming'


def test_second_handover_is_locked_during_reforming_and_allowed_after_unlock():
    ids, actors = make_team((2.4, 0., 0.))
    a, b, c = ids
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    epoch1 = epoch2 = False
    for step in range(1200):
        now = step * .05
        if not epoch1 and all(actors[r].phase == 'moving' for r in ids):
            route1 = [(-.6, 0., 0.), (-.6, 0., .35), (2.4, 0., 0.)]
            prop1 = make_proposal(actors, ids, b, [b, c, a], route1, epoch=1)
            for r in ids:
                assert actors[r].receive_handover_proposal(prop1, poses, now)
            epoch1 = True
        elif epoch1 and not epoch2 and any(actors[r].handover_state == 'reforming' for r in ids):
            # Any new handover attempt while locked must fail validation.
            with pytest.raises(ValueError, match='handover_locked'):
                actors[b].validate_handover_proposal(
                    make_proposal(actors, ids, a, [a, b, c], [(0., 0., 0.), (2.4, 0., 0.)], epoch=2), poses)
        elif (epoch1 and not epoch2 and all(actors[r].handover_state == 'none' and actors[r].handover_epoch == 1 for r in ids)
              and poses[1][0] > .2):
            pos_c = poses[2]
            route2 = [(pos_c[0], pos_c[1], pos_c[2]), (pos_c[0], pos_c[1], -.45), (2.4, 0., 0.)]
            prop2 = make_proposal(actors, ids, c, [c, b, a], route2, epoch=2)
            for r in ids:
                assert actors[r].receive_handover_proposal(prop2, poses, now)
            epoch2 = True
        velocities, poses = step_world(actors, ids, poses, velocities, now, sense_teammates=True)
        if all(actors[r].terminal for r in ids):
            break
    assert epoch1 and epoch2
    assert all(actors[r].handover_epoch == 2 and actors[r].leader_id == c for r in ids)
    assert all(actors[r].terminal and actors[r].terminal['status'] == 'succeeded' for r in ids)


def test_missed_proposal_on_one_robot_triggers_confirm_timeout_and_safe_stop():
    ids, actors = make_team((-2.5, 0., math.pi))
    a, b, c = ids
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    sent = False
    for step in range(600):
        now = step * .05
        if not sent and all(actors[r].phase == 'moving' for r in ids):
            prop = make_proposal(actors, ids, c, [c, b, a], [(-1.2, 0., 0.), (-2.5, 0., math.pi)], epoch=1)
            # Only A and B receive the proposal; C never receives it.
            assert actors[a].receive_handover_proposal(prop, poses, now)
            assert actors[b].receive_handover_proposal(prop, poses, now)
            sent = True
        velocities, poses = step_world(actors, ids, poses, velocities, now)
        if all(actors[r].terminal for r in ids):
            break
    assert all(actors[r].terminal['status'] == 'failed' for r in ids)
    assert all(actors[r].terminal['runtime_stopped'] and actors[r].terminal['resource_release_safe'] for r in ids)
    assert actors[a].terminal['reason_code'] == 'handover_confirm_timeout'
    assert actors[b].terminal['reason_code'] == 'handover_confirm_timeout'
    assert all(actors[r].handover_epoch == 0 for r in ids)


def test_conflicting_proposal_digest_and_invalid_route_stop_whole_team():
    ids, actors = make_team((-2.5, 0., math.pi))
    a, b, c = ids
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    sent = False
    for step in range(400):
        now = step * .05
        if not sent and all(actors[r].phase == 'moving' for r in ids):
            prop_a = make_proposal(actors, ids, c, [c, b, a], [(-1.2, 0., 0.), (-2.5, 0., math.pi)], epoch=1)
            prop_c = make_proposal(actors, ids, b, [b, c, a], [(-.6, 0., 0.), (-2.5, 0., math.pi)], epoch=1)
            assert actors[a].receive_handover_proposal(prop_a, poses, now)
            assert actors[b].receive_handover_proposal(prop_a, poses, now)
            assert actors[c].receive_handover_proposal(prop_c, poses, now)
            sent = True
        velocities, poses = step_world(actors, ids, poses, velocities, now)
        if all(actors[r].terminal for r in ids):
            break
    assert all(actors[r].terminal['status'] == 'failed' and actors[r].terminal['runtime_stopped'] for r in ids)
    assert any(actors[r].terminal['reason_code'] == 'handover_proposal_conflict' for r in ids)

    # Invalid route outside workspace also triggers protective stop on all participants.
    ids, actors = make_team((-2.5, 0., math.pi))
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    sent = False
    for step in range(400):
        now = step * .05
        if not sent and all(actors[r].phase == 'moving' for r in ids):
            bad = make_proposal(actors, ids, c, [c, b, a], [(-1.2, 0., 0.), (-4.0, 0., math.pi)], epoch=1)
            assert not actors[c].receive_handover_proposal(bad, poses, now)
            sent = True
        velocities, poses = step_world(actors, ids, poses, velocities, now)
        if all(actors[r].terminal for r in ids):
            break
    assert all(actors[r].terminal['status'] == 'failed' and actors[r].terminal['runtime_stopped'] for r in ids)
    assert actors[c].terminal['reason_code'] == 'handover_route_invalid'


def test_peer_loss_or_reform_timeout_during_handover_enters_protective_stop():
    # Case 1: peer heartbeat drops during reforming.
    ids, actors = make_team((-2.5, 0., math.pi))
    a, b, c = ids
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    switched = dropped = False
    for step in range(600):
        now = step * .05
        if not switched and all(actors[r].phase == 'moving' for r in ids):
            prop = make_proposal(actors, ids, c, [c, b, a], [(-1.2, 0., 0.), (-1.2, 0., math.pi), (-2.5, 0., math.pi)])
            for r in ids:
                assert actors[r].receive_handover_proposal(prop, poses, now)
            switched = True
        if switched and actors[a].handover_state == 'reforming' and actors[a].handover_joint_committed:
            dropped = True
        velocities, poses = step_world(actors, ids, poses, velocities, now, drop_peer=c if dropped else None)
        if all(actors[r].terminal for r in ids):
            break
    assert dropped
    assert actors[a].terminal['status'] == 'lost' and actors[a].terminal['reason_code'] == 'peer_heartbeat_expired'
    assert actors[a].terminal['local_stop_confirmed'] and velocities[0] == (0., 0.)

    # Case 2: one robot frozen during reforming -> handover_timeout with full stop confirmation.
    ids, actors = make_team((-2.5, 0., math.pi))
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    switched = False
    for step in range(1000):
        now = step * .05
        if not switched and all(actors[r].phase == 'moving' for r in ids):
            prop = make_proposal(actors, ids, c, [c, b, a], [(-1.2, 0., 0.), (-1.2, 0., math.pi), (-2.5, 0., math.pi)])
            for r in ids:
                assert actors[r].receive_handover_proposal(prop, poses, now)
            switched = True
        velocities, poses = step_world(actors, ids, poses, velocities, now, freeze={0, 1, 2} if switched else None)
        if all(actors[r].terminal for r in ids):
            break
    assert all(actors[r].terminal['status'] == 'failed' and actors[r].terminal['runtime_stopped'] for r in ids)
    assert all(actors[r].terminal['reason_code'] == 'handover_timeout' for r in ids)


def test_stale_epoch_ignored_and_disabled_handover_rejected():
    ids, actors = make_team((-2.5, 0., math.pi), handover=False)
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    for step in range(40):
        velocities, poses = step_world(actors, ids, poses, velocities, step * .05)
    assert all(actors[r].phase == 'moving' for r in ids)
    with pytest.raises(ValueError, match='handover_not_allowed'):
        actors[ids[0]].validate_handover_proposal(
            make_proposal(actors, ids, ids[2], list(reversed(ids)), [(-1.2, 0., 0.), (-2.5, 0., math.pi)]), poses)

    # Stale epoch on enabled team is ignored without stopping.
    ids, actors = make_team((-2.5, 0., math.pi), handover=True)
    poses = [(0., 0., 0.), (-.6, 0., 0.), (-1.2, 0., 0.)]
    velocities = [(0., 0.)] * 3
    for step in range(40):
        velocities, poses = step_world(actors, ids, poses, velocities, step * .05)
    stale = make_proposal(actors, ids, ids[2], list(reversed(ids)), [(-1.2, 0., 0.), (-2.5, 0., math.pi)], epoch=0)
    assert not actors[ids[0]].receive_handover_proposal(stale, poses, 2.0)
    assert actors[ids[0]].phase == 'moving' and actors[ids[0]].handover_state == 'none'


def test_followers_capture_slot_during_formation_hold_when_skewed():
    ids, actors = make_team((2., 0., 0.), handover=True)
    poses = [(-1.0, 0.0, 0.0), (-1.60, 0.0, 0.0), (-2.20, 0.0, 0.0)]
    velocities = [(0.0, 0.0)] * 3
    for step in range(40):
        velocities, poses = step_world(actors, ids, poses, velocities, step * .05)
    assert all(actors[r].phase == 'moving' for r in ids)

    # Skew follower 2 while follower 3 lags out of process tolerance during moving.
    # All participants enter formation_hold together and capture exact slot + yaw.
    poses = [(-1.0, 0.0, 0.0), (-1.60, 0.0, -0.55), (-2.38, -0.25, 0.0)]
    velocities = [(0.0, 0.0)] * 3
    held_once = False
    for step in range(40, 260):
        now = step * .05
        velocities, poses = step_world(actors, ids, poses, velocities, now)
        if all(actors[r].formation_hold for r in ids):
            held_once = True
            assert velocities[0] == (0.0, 0.0)
        if held_once and all(not actors[r].formation_hold for r in ids):
            break
    assert held_once
    assert all(actors[r].phase == 'moving' and not actors[r].formation_hold for r in ids)
    assert all(actors[r].geometry_ok for r in ids)
