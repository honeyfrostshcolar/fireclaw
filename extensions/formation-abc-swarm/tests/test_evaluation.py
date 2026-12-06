import math

import pytest

from abc_formation_runtime.engine import Participant
from abc_formation_runtime.evaluation import POLICY, TrackingQuality, column_metrics
from abc_formation_runtime.protocol import Binding
from formation_fixture import binding, goal


def advance(actors, now, poses, velocities=None):
    peers = [dict(actor.state(), received_at=now, instance_id=str(i)) for i, actor in enumerate(actors)]
    observed = dict(poses=poses, velocities=velocities or [(0., 0.)]*2,
        odom_stamps=[now+1]*2, odom_ok=[True]*2, feedback_ok=True,
        scene_valid=True, navigation_busy=False, scan_ok=True, scan=dict(points=(), age=0.))
    for i, actor in enumerate(actors):
        actor.tick(now, observed, peers[1-i], True)


def actors_at_target():
    return [Participant(binding(identity), goal(x=0., y=0., yaw=0.), 0.) for identity in binding().robot_ids]


def test_rotating_column_is_formed_without_matching_follower_heading_or_zero_velocity():
    actors = [Participant(binding(identity), goal(x=1., y=0.), 0.) for identity in binding().robot_ids]
    for step in range(60):
        now, yaw = step*.05, step*.05*.13
        advance(actors, now, [(0., 0., yaw), (-.6*math.cos(yaw), -.6*math.sin(yaw), yaw-math.pi/2)],
                [(0., .13), (.078, .13)])
    assert all(actor.formation_achieved and actor.phase == 'moving' for actor in actors)
    assert all(not actor.navigation_goal_reached and not actor.done for actor in actors)


@pytest.mark.parametrize('follower', [(.6, 0., 0.), (0., .6, 0.), (-.48, 0., 0.)])
def test_distance_alone_or_wrong_side_cannot_finish_a_column(follower):
    actors = actors_at_target()
    for step in range(45):
        advance(actors, step*.05, [(0., 0., 0.), follower])
    assert all(not actor.formation_achieved and not actor.done and actor.terminal is None for actor in actors)


@pytest.mark.parametrize('still_rotating', [False, True])
def test_end_geometry_and_target_are_reported_independently_from_safe_stop(still_rotating):
    actors = actors_at_target()
    for step in range(160):
        now = step*.05
        advance(actors, now, [(0., 0., 0.), (-.64, .10, 1.7+(now*.1 if still_rotating else 0.))],
                [(0., 0.), (0., .1 if still_rotating else 0.)])
        if all(actor.terminal for actor in actors):
            break
    for actor in actors:
        value = actor.terminal
        assert value and value['formation_achieved'] and value['navigation_goal_reached']
        assert value['formation_process_passed']
        assert value['status'] == ('lost' if still_rotating else 'succeeded')
        assert value['runtime_stopped'] is (not still_rotating)
        assert value['resource_release_safe'] is (not still_rotating)
        assert value['evaluation_status'].endswith('stop_unconfirmed' if still_rotating else 'achieved_stopped')


def test_short_excursions_are_allowed_but_sustained_bad_tracking_is_not():
    brief, sustained = TrackingQuality(), TrackingQuality()
    for step in range(201):
        now = step*.05
        brief.observe(now, column_metrics((-.85 if step == 80 else -.62, 0., 2.),
                                          .85 if step == 80 else .62))
        sustained.observe(now, column_metrics((-.85, 0., 0.), .85))
    assert brief.passed and brief.result()['formation_in_tolerance_ratio'] > .95
    assert brief.result()['formation_max_excursion_seconds'] < .11
    assert not sustained.passed and sustained.result()['formation_max_excursion_seconds'] > 5.


def test_bad_travel_history_cannot_be_diluted_by_waiting_at_a_good_goal():
    actors = actors_at_target()
    for actor in actors:
        for step in range(121):
            actor.quality.observe(step*.05, column_metrics((-.85, 0., 0.), .85))
        actor.process_closed = True
    for step in range(150):
        advance(actors, step*.05, [(0., 0., 0.), (-.6, 0., 2.)])
        if all(actor.terminal for actor in actors):
            break
    for actor in actors:
        value = actor.terminal
        assert value['status'] == 'failed' and value['resource_release_safe']
        assert value['reason_code'] == 'formation_process_out_of_tolerance'
        assert value['formation_achieved'] and value['navigation_goal_reached']
        assert not value['formation_process_passed']
        assert value['formation_process_seconds'] == pytest.approx(6.)


def test_quality_integrals_are_independent_of_observation_frequency():
    values = []
    for period in (.05, .2):
        quality = TrackingQuality()
        for step in range(round(4./period)+1):
            quality.observe(step*period, column_metrics((-.64, .05, 2.), math.hypot(.64, .05)))
        values.append(quality.result())
    for name in ('formation_process_seconds', 'formation_distance_rmse_m',
                 'formation_lateral_rmse_m', 'formation_in_tolerance_ratio'):
        assert values[0][name] == pytest.approx(values[1][name])


def test_evaluation_policy_is_part_of_the_shared_runtime_binding(monkeypatch):
    first = binding()
    monkeypatch.setitem(POLICY, 'distance_tolerance_m', .11)
    changed = Binding(first.raw, first.local_id)
    assert changed.common_digest != first.common_digest
