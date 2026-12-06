import math

import pytest
from abc_formation_runtime.engine import Participant
from abc_formation_runtime.protocol import Binding
from abc_formation_runtime.controllers import SLOT_PURSUIT_FACTORY
from abc_formation_runtime.obstacle_avoidance import (
    APF, LaserFeedback, PotentialField, scan_points, trajectory_clear,
)
from formation_fixture import binding, goal


def laser(ranges=None, **kwargs):
    values = dict(ranges=[math.inf] * 360, angle_min=0., angle_increment=2 * math.pi / 359,
                  range_min=.12, range_max=3.5)
    values.update(kwargs)
    if ranges is not None:
        values['ranges'] = ranges
    return scan_points(**values)


def scan(points=(), age=0.):
    return dict(points=points, age=age, ok=True)


def raycast(pose, circles):
    """Independent ideal full-circle range sensor for closed-loop tests."""
    points = []
    for i in range(360):
        bearing = i * 2 * math.pi / 360
        ux, uy = math.cos(bearing), math.sin(bearing)
        distance = math.inf
        for x, y, radius in circles:
            dx, dy = x - pose[0], y - pose[1]
            c, s = math.cos(pose[2]), math.sin(pose[2])
            bx, by = c * dx + s * dy, -s * dx + c * dy
            projection = ux * bx + uy * by
            discriminant = radius**2 - (bx**2 + by**2 - projection**2)
            if projection > 0 and discriminant >= 0:
                distance = min(distance, projection - math.sqrt(discriminant))
        if distance < 3.5:
            points.append((distance * ux, distance * uy, 2 * math.pi / 360))
    return tuple(points)


def test_no_returns_are_free_but_nan_and_blind_scans_are_not():
    assert laser() == ()
    for invalid in (math.nan, -math.inf, 0., .05, 4.):
        values = [math.inf] * 360
        values[0] = invalid
        with pytest.raises(ValueError):
            laser(values)
    with pytest.raises(ValueError):
        laser(angle_increment=math.pi / 359)
    with pytest.raises(ValueError):
        laser(range_max=.6)


def test_scan_extrinsics_and_ego_motion_are_applied_in_the_correct_direction():
    values = [math.inf] * 360
    values[0] = 1.
    points = laser(values, transform=(2., 3., math.pi / 2))
    history = LaserFeedback()
    history.accept(10., 20., points)
    result = history.observe(20.1, 10.1, (2., 3.5, math.pi / 2))
    assert result['ok']
    assert result['points'][0][:2] == pytest.approx((.5, 0.))


def test_replayed_frozen_future_and_unknown_scans_do_not_renew_freshness():
    history = LaserFeedback()
    history.accept(10., 20., ())
    history.accept(10., 20.5, ())
    assert not history.observe(20.51, 10., (0., 0., 0.))['ok']
    assert not history.observe(20.1, 9.8, (0., 0., 0.))['ok']
    history.accept(10.1, 20.1, (), 'laser_scan_invalid')
    assert history.observe(20.2, 10.2, (0., 0., 0.))['fault'] == 'laser_scan_invalid'


def test_clear_scene_preserves_the_original_controller_exactly():
    for command in ((.08, .12), (-.15, -.6), (0., .12), (0., 0.)):
        result = PotentialField().apply(command, scan(), .15)
        assert result.command == command and not result.active


@pytest.mark.parametrize('side', [-1, 1])
def test_obstacle_to_one_side_steers_away_and_obeys_velocity_and_sweep_bounds(side):
    points = raycast((0., 0., 0.), [(0.40, side * .10, .10)])
    result = PotentialField().apply((.08, 0.), scan(points), .08)
    assert result.active and not result.emergency
    assert result.command[1] * side < 0
    assert 0 <= result.command[0] <= .08
    assert abs(result.command[1]) <= APF['max_angular']
    assert trajectory_clear(result.command, points, 0.)


def test_reverse_motion_and_too_close_obstacles_are_guarded():
    points = raycast((0., 0., 0.), [(-.4, 0., .10)])
    result = PotentialField().apply((-.10, 0.), scan(points), .15)
    assert result.active and result.command[0] <= 0
    assert trajectory_clear(result.command, points, 0.)
    result = PotentialField().apply((.15, .6), scan(((.19, 0., .02),)), .15)
    assert result.emergency and result.command == (0., 0.)


def test_rotation_and_hold_do_not_create_unrequested_translation():
    points = raycast((0., 0., 0.), [(.4, 0., .1)])
    for command in ((0., .12), (0., 0.)):
        assert PotentialField().apply(command, scan(points), .08).command == command


def paired_observation(poses, velocities, t, points):
    return dict(poses=poses, velocities=velocities, odom_stamps=[t+1, t+1], odom_ok=[True, True],
                feedback_ok=True, scene_valid=True, navigation_busy=False,
                scan_ok=True, scan=scan(points))


@pytest.mark.parametrize('algorithm', [None, {'factory': SLOT_PURSUIT_FACTORY, 'config': {}}])
def test_two_robots_bypass_a_head_on_obstacle_and_recover_formation(algorithm):
    actors = [Participant(Binding(binding().raw, identity, algorithm), goal(x=.2, y=0., yaw=0.), 0.)
              for identity in binding().robot_ids]
    poses, velocities = [(-2., 0., 0.), (-2.85, .12, .18)], [(0., 0.), (0., 0.)]
    obstacle = (-1.2, 0., .15)
    minimum = math.inf
    deviations = [0., 0.]
    for step in range(3600):
        t = step * .05
        peers = [dict(actor.state(), received_at=t, instance_id=str(i)) for i, actor in enumerate(actors)]
        commands = []
        for i, actor in enumerate(actors):
            other = poses[1-i]
            points = raycast(poses[i], [obstacle, (other[0], other[1], .11)])
            commands.append(actor.tick(t, paired_observation(poses, velocities, t, points), peers[1-i], True))
        poses = [(x+.05*v*math.cos(yaw), y+.05*v*math.sin(yaw), yaw+.05*w)
                 for (x, y, yaw), (v, w) in zip(poses, commands)]
        velocities = commands
        for i, (x, y, _) in enumerate(poses):
            minimum = min(minimum, math.hypot(x-obstacle[0], y-obstacle[1])-obstacle[2]-.16)
            deviations[i] = max(deviations[i], abs(y))
        if all(actor.terminal for actor in actors):
            break
    assert all(actor.terminal and actor.terminal['status'] == 'succeeded' for actor in actors), [(a.state(), a.terminal, poses) for a in actors]
    assert minimum > .035
    assert all(value > .25 for value in deviations)
    assert all(actor.avoidance_ticks > 0 for actor in actors)
    dx, dy = poses[1][0]-poses[0][0], poses[1][1]-poses[0][1]
    x = math.cos(poses[0][2])*dx + math.sin(poses[0][2])*dy
    y = -math.sin(poses[0][2])*dx + math.cos(poses[0][2])*dy
    assert .5 <= math.hypot(dx, dy) <= .7 and x < 0 and abs(y) <= .15
    assert all(actor.terminal['formation_process_passed'] for actor in actors)
    assert actors[0].terminal['formation_achieved']


@pytest.mark.parametrize('fault', ['laser_scan_stale', 'laser_scan_invalid'])
def test_local_laser_fault_propagates_stop_to_both_participants(fault):
    actors = [Participant(binding(identity), goal(), 0.) for identity in binding().robot_ids]
    poses, velocities = [(-2., 0., 0.), (-2.6, 0., 0.)], [(0., 0.), (0., 0.)]
    for step in range(200):
        t = step * .05
        peers = [dict(actor.state(), received_at=t, instance_id=str(i)) for i, actor in enumerate(actors)]
        for i, actor in enumerate(actors):
            obs = paired_observation(poses, velocities, t, ())
            if step > 30 and i == 1:
                obs.update(scan_ok=False, fault=fault)
            actor.tick(t, obs, peers[1-i], True)
        if all(actor.terminal for actor in actors):
            break
    assert all(actor.terminal['status'] == 'failed' and actor.terminal['runtime_stopped'] for actor in actors)
    assert all(actor.terminal['reason_code'] == fault for actor in actors)


def test_leader_waits_for_a_detouring_follower_and_resumes_after_recovery():
    actor = Participant(binding(), goal(), 0.)
    peer = dict(actor.state(), phase='moving', ready=True, formation_ready=True,
                instance_id='other', received_at=0.)
    command = actor.tick(0., paired_observation([(-2., 0., 0.), (-2.95, 0., 0.)],
                                               [(0., 0.), (0., 0.)], 0., ()), peer, True)
    assert actor.formation_hold and command == (0., 0.)
    peer['received_at'] = .1
    command = actor.tick(.1, paired_observation([(-2., 0., 0.), (-2.65, 0., 0.)],
                                               [(0., 0.), (0., 0.)], .1, ()), peer, True)
    assert not actor.formation_hold and command[0] > 0


def test_no_progress_near_an_obstacle_times_out_and_stops_both():
    actors = [Participant(binding(identity), goal(), 0.) for identity in binding().robot_ids]
    poses, velocities = [(-2., 0., 0.), (-2.6, 0., 0.)], [(0., 0.), (0., 0.)]
    for step in range(600):
        t = step * .05
        peers = [dict(actor.state(), received_at=t, instance_id=str(i)) for i, actor in enumerate(actors)]
        for i, actor in enumerate(actors):
            # The robot is physically jammed: actual odometry stays at zero
            # despite nominal/avoidance commands, rather than faking progress.
            obs = paired_observation(poses, velocities, t, ((.30, 0., .1),))
            actor.tick(t, obs, peers[1-i], True)
        if all(actor.terminal for actor in actors):
            break
    assert all(actor.terminal['status'] == 'failed' for actor in actors)
    assert all(actor.terminal['reason_code'] == 'obstacle_avoidance_blocked' for actor in actors)
    assert all(actor.terminal['runtime_stopped'] and actor.command == (0., 0.) for actor in actors)
