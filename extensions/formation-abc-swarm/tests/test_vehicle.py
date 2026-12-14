"""Vehicle profile, asymmetric commands and feedback checks, no ROS or torch."""
import json
import math

import pytest

from abc_formation_runtime.controllers import create_controller, normalize_algorithm
from abc_formation_runtime.engine import Participant, geometry
from abc_formation_runtime.obstacle_avoidance import PotentialField, trajectory_clear
from abc_formation_runtime.protocol import Binding
from abc_formation_runtime.vehicle import ABC, PPO_V5, approach_velocity
from formation_fixture import ROOT, binding, goal


def fleet():
    raw = json.loads((ROOT / 'config/gazebo_fleet.json').read_text())
    return Binding(raw, raw['members'][0]['robot_id'])


def test_profile_comes_from_trusted_binding_for_any_selected_size():
    pool = fleet()
    assert pool.vehicle == PPO_V5
    assert binding().vehicle == ABC
    assert Binding(dict(pool.raw, vehicle_profile='abc_swarm'), pool.local_id).common_digest != pool.common_digest
    for count in (2, 3):
        params = dict(goal(), robot_ids=list(pool.robot_ids[:count]))
        for identity in params['robot_ids']:
            actor = Participant(Binding(pool.raw, identity), params, 0.)
            assert actor.limits.clamp((1., 2.)) == (.4, 1.)
            assert actor.limits.clamp((-1., -2.)) == (-.2, -1.)
        with pytest.raises(ValueError, match='Expected exactly'):
            pool.goal(dict(params, vehicle_profile='abc_swarm'))
    with pytest.raises(ValueError, match='vehicle_profile'):
        Binding(dict(pool.raw, vehicle_profile='unknown'), pool.local_id)


@pytest.mark.parametrize('target,expected', [
    ((2., 0., 0.), (.4, 0.)), ((-.9, 0., 0.), (-.2, 0.)),
    ((0., 0., 1.8), (0., 1.)), ((0., 0., -1.8), (0., -1.))])
def test_body_twist_sign_and_limits(target, expected):
    controller = create_controller(normalize_algorithm())
    cmd = approach_velocity(controller, (0., 0., 0.), target, PPO_V5.leader, .08, .08, None)
    assert cmd[:2] == pytest.approx(expected)


def test_brakes_before_the_local_repulsion_zone_and_checks_reverse():
    vehicle = PPO_V5
    field = PotentialField(vehicle.radius_m)
    for v, hit in ((.4, .70), (-.2, -.42)):
        scan = dict(age=.24, points=((hit, 0., .02),))
        assert not trajectory_clear((v, 0.), scan['points'], scan['age'], vehicle.radius_m)
        result = field.apply((v, 0.), scan, .4, max_reverse=.2, max_angular=1.)
        assert result.active and abs(result.command[0]) < abs(v)
        assert trajectory_clear(result.command, scan['points'], scan['age'], vehicle.radius_m)
    assert field.apply((.4, 0.), dict(age=0., points=((.21, 0., .02),)), .4).emergency


def test_v5_final_slot_requires_heading_and_accumulated_position():
    pool = fleet()
    actor = Participant(pool, dict(goal(), robot_ids=list(pool.robot_ids)), 0.)
    for yaw, distance, expected in ((.24, .60, True), (.27, .60, False), (0., .695, False)):
        poses = [(0., 0., 0.), (-distance, 0., 0.), (-2*distance, 0., yaw)]
        links = [geometry(pair) for pair in zip(poses, poses[1:])]
        actor.goal_distance = 0.
        actor.update_evaluation(1., poses, links, [True]*3)
        assert actor.geometry_ok is expected


@pytest.mark.parametrize('target', [1.2, -.87])
def test_three_chassis_can_travel_and_stop_in_both_directions(target):
    pool = fleet()
    params = dict(goal(x=target, y=0., yaw=0.), robot_ids=list(pool.robot_ids))
    actors = {r: Participant(Binding(pool.raw, r), params, 0.) for r in pool.robot_ids}
    poses = [(0., 0., 0.), (-.6, -.003, .06), (-1.2, .004, -.05)]
    twists = [(0., 0.)]*3
    commands = []
    for step in range(600):
        now = step*.05
        peers = {r: dict(a.state(), robot_id=r, instance_id=r, received_at=now) for r, a in actors.items()}
        observed = dict(poses=poses, velocities=twists, feedback_ok=True, scan_ok=True,
            scene_valid=True, odom_stamps=[1+now]*3, odom_ok=[True]*3, scan=dict(points=(), age=0.))
        twists = [actor.tick(now, observed, peers, True) for actor in actors.values()]
        commands.append(twists)
        assert all(-.2 <= v <= .4 and abs(w) <= 1. for v, w in twists)
        poses = [(x+.05*v*math.cos(yaw), y+.05*v*math.sin(yaw), yaw+.05*w)
                 for (x, y, yaw), (v, w) in zip(poses, twists)]
        if all(actor.terminal for actor in actors.values()):
            break
    assert all(actor.terminal and actor.terminal['status'] == 'succeeded'
               and actor.terminal['runtime_stopped'] for actor in actors.values())
    for i in range(3):
        speeds = [cmd[i][0] for cmd in commands]
        if target < 0:
            assert min(speeds) == pytest.approx(-.2)
        else:
            assert max(speeds) == pytest.approx(.4)
        assert abs(poses[i][2]) < math.radians(15.)
    assert twists == [(0., 0.)]*3


def test_reverse_stays_in_reverse_in_the_waypoint_hysteresis_band():
    controller = create_controller(normalize_algorithm())
    v, w, phase = approach_velocity(controller, (0., 0., 0.), (-.075, 0., 0.), PPO_V5.leader,
                                    .08, .08, 'approaching')
    assert -.2 <= v < 0. and abs(w) < 1e-6 and phase == 'approaching'
