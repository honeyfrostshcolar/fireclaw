"""Agent choices, subset isolation and multi-participant motion barriers."""
from copy import deepcopy
import json
import math
from types import SimpleNamespace

import pytest

from abc_formation_runtime.engine import Participant
from abc_formation_runtime.protocol import Binding, input_schema
from formation_fixture import ROOT, goal
from formation_test_plugin.adapter import Ros1FormationBackend
from formation_test_plugin.planning import prepare, prepare_sequence, validate_plan


def pool():
    raw = json.loads((ROOT / 'config/gazebo_fleet.json').read_text())
    extra = deepcopy(raw['members'][-1])
    raw['members'].append({key: value.replace('robot3/', 'robot4/').replace('_3', '_4')
                           for key, value in extra.items()})
    return raw


def deployment():
    raw = pool()
    return Binding(raw, raw['members'][0]['robot_id'])


def request(ids, **kwargs):
    return {**goal(**kwargs), 'robot_ids': list(ids)}


def test_candidate_pool_is_not_a_required_team():
    binding = deployment()
    a, b, c, d = binding.robot_ids
    schema = input_schema(binding)['properties']['robot_ids']
    assert 'enum' not in schema and schema['minItems'] == 2 and schema['maxItems'] == 4
    assert schema['uniqueItems'] and schema['items']['enum'] == [a, b, c, d]
    selected = request([d, b, c])
    plan = prepare(selected, binding)
    assert [n['robot_id'] for n in plan['nodes']] == [d, b, c]
    assert b in plan['nodes'][2]['command']
    assert all(n['target']['parameters'] == selected for n in plan['nodes'])
    assert not validate_plan({'subtasks': plan['nodes']}, binding)
    for ids in ([], [a], [b, b], [a, 'unknown'], [a, c, d, c]):
        with pytest.raises(ValueError, match='robot_ids'):
            prepare(request(ids), binding)
    # The mission host can plan without being a participant. Its own
    # physical tool and the ROS-independent participant must both reject it.
    backend = Ros1FormationBackend(binding)
    with pytest.raises(ValueError, match='selected participant'):
        backend.execute(selected)
    with pytest.raises(ValueError, match='selected participant'):
        Participant(binding, selected, 0)
    assert backend.ros is None and backend.process is None


def test_tail_and_every_candidate_binding_are_checked():
    binding = deployment()
    team = binding.robot_ids
    binding.goal(request(team[:2], x=-2.4, y=0., yaw=0.))
    with pytest.raises(ValueError, match='Follower target'):
        binding.goal(request(team[:3], x=-2.4, y=0., yaw=0.))
    raw = pool()
    raw['members'][-1]['cmd_topic'] = raw['members'][1]['cmd_topic']
    with pytest.raises(ValueError, match='distinct cmd_topic'):
        Binding(raw, team[0])


def test_task_validation_uses_exact_selected_set_and_disjoint_teams():
    binding = deployment()
    a, b, c, d = binding.robot_ids
    def tasks(ids, op):
        return [dict(node, execution_group=0) for node in prepare(request(ids, operation=op), binding)['nodes']]
    team = tasks([b, d], 'one')
    for invalid in (team[:1], team + [team[0]], team + [dict(team[0], robot_id=a)],
                    [team[0], dict(team[1], execution_group=1)], team + tasks([a, b], 'two')):
        assert validate_plan({'subtasks': invalid}, binding)
    assert not validate_plan({'subtasks': team + tasks([c, a], 'two')}, binding)
    stages = [request([b, d, c], operation=op) for op in ('first', 'next')]
    nodes = prepare_sequence({'operations': stages}, binding)['nodes']
    assert len(nodes) == 6
    assert all(n['depends_on'] == [p['node_id'] for p in nodes[:3]] for n in nodes[3:])
    stages[1]['robot_ids'].pop()
    with pytest.raises(ValueError, match='same ordered'):
        prepare_sequence({'operations': stages}, binding)


def test_unavailable_bystanders_never_block_selected_assessment(monkeypatch):
    binding = deployment()
    a, b, c, d = binding.robot_ids
    backend = Ros1FormationBackend(binding)
    backend.uncertain = True  # A stop lock on the local, unselected robot.
    backend.binding_conflicts.add(d)
    monkeypatch.setattr(backend, '_prepare', lambda: SimpleNamespace(
        get_param=lambda key, default: True if key == '/use_sim_time' else binding.raw['scene_id']))
    monkeypatch.setattr(backend, '_member_evidence',
        lambda ids: [dict(robot_id=r, fresh=True) for r in ids])
    report = backend.candidates()
    assert report['eligible_ids'] == [b, c]
    assert not backend.assess(request([a, b]))['eligible']
    selection = backend.assess(request([c, b]))
    assert selection['eligible'] and selection['robot_ids'] == [c, b]
    assert [m['robot_id'] for m in selection['members']] == [c, b]
    assert backend.process is None


def simulate(indices, fault=None):
    binding = deployment()
    team = [binding.robot_ids[i] for i in indices]
    order = tuple(team)
    actors = {r: Participant(Binding(binding.raw, r), request(team, x=.55, y=0., yaw=0.), 0) for r in order}
    poses = [(-i*.6, 0., 0.) for i in range(len(team))]
    velocities = [(0., 0.)] * len(team)
    triggered = False
    for step in range(625):
        now = step*.05
        peers = {r: dict(actor.state(), received_at=now, instance_id=r, robot_id=r)
                 for r, actor in actors.items()}
        # An unrelated vehicle can run a separate operation in the same pool.
        for outsider in set(binding.robot_ids) - set(team):
            peers[outsider] = dict(phase='moving', operation_id='other', received_at=now)
        observed = dict(poses=poses, velocities=velocities, feedback_ok=True,
            odom_stamps=[now+1]*len(team), odom_ok=[True]*len(team),
            scan_ok=True, scan=dict(points=(), age=0.), scene_valid=True)
        if fault == 'partial' or (fault == 'warmup' and now < 1.0):
            peers.pop(team[-1])
            if fault == 'warmup':
                observed.update(poses=poses[:-1]+[None], feedback_ok=False)
        if fault == 'mismatch':
            peers[team[-1]]['goal_digest'] = 'other'
        if fault == 'proximity':
            observed['poses'] = poses[:-1]+[(-.2, 0., 0.)]
        if fault == 'tail_offset':
            observed['poses'] = poses[:-1]+[(-1.45, .3, 0.)]
        if now >= 3 and not triggered:
            triggered = True
            if fault in ('cancel', 'unproven_stop'):
                actors[team[-1]].request_stop('cancel_requested', now)
        if triggered:
            if fault == 'lost':
                peers.pop(team[-1])
            if fault == 'restart':
                peers[team[-1]]['instance_id'] = 'new'
            if fault == 'unproven_stop':
                observed['odom_ok'][-1] = False
        velocities = [actor.tick(now, observed, peers, True) for actor in actors.values()]
        if fault in ('partial', 'mismatch', 'proximity') or (fault == 'warmup' and now < 1):
            assert not any(actor.motion_output_owned for actor in actors.values())
            assert velocities == [(0., 0.)]*len(team)
        if fault == 'tail_offset':
            assert not actors[team[0]].geometry_ok and velocities[0] == (0., 0.)
            return actors
        poses = [(x+.05*v*math.cos(yaw), y+.05*v*math.sin(yaw), yaw+.05*w)
                 for (x, y, yaw), (v, w) in zip(poses, velocities)]
        if all(actor.terminal for actor in actors.values()):
            assert velocities == [(0., 0.)]*len(team)
            return actors
    raise AssertionError([actor.state() for actor in actors.values()])


@pytest.mark.parametrize('indices', [(3, 1), (1, 3, 2), (3, 2, 1, 0)])
def test_runtime_order_comes_from_agent_selection(indices):
    for rank, actor in enumerate(simulate(indices).values()):
        assert actor.index == rank and actor.terminal['status'] == 'succeeded'
        assert actor.terminal['runtime_stopped'] and actor.terminal['formation_process_passed']


@pytest.mark.parametrize('fault', ['partial', 'warmup', 'cancel', 'mismatch', 'lost',
                                    'restart', 'proximity', 'tail_offset', 'unproven_stop'])
def test_selected_team_failure_boundaries(fault):
    actors = list(simulate((1, 3, 2), fault).values())
    if fault == 'tail_offset':
        assert all(not actor.formation_ready for actor in actors)
    elif fault in ('lost', 'restart', 'unproven_stop'):
        assert all(actor.terminal['status'] == 'lost' and not actor.terminal['resource_release_safe']
                   for actor in actors[:2])
    elif fault in ('partial', 'mismatch'):
        assert all(actor.terminal['status'] != 'succeeded' for actor in actors)
    else:
        expected = {'warmup': 'succeeded', 'cancel': 'cancelled', 'proximity': 'failed'}[fault]
        assert all(actor.terminal['status'] == expected for actor in actors)
        assert all(actor.terminal['runtime_stopped'] for actor in actors)


def test_sequence_is_bound_to_ordered_robot_goals():
    binding = deployment()
    team = binding.robot_ids[1:]
    stages = [request(team, operation=op) for op in ('first', 'next')]
    tasks = prepare_sequence({'operations': stages}, binding)['nodes']
    for i, task in enumerate(tasks):
        task['execution_group'] = i // 3
    assert not validate_plan({'subtasks': tasks}, binding)
    assert validate_plan({'subtasks': tasks[3:]}, binding)
    tasks[0]['target']['parameters']['sequence']['count'] = 3
    assert validate_plan({'subtasks': tasks}, binding)
    for invalid in (dict(index=1, count=2, id='first'), dict(index=False, count=2, id='first'),
                    dict(index=0, count=1, id='first'), dict(index=0, count=9, id='first')):
        with pytest.raises(ValueError, match='sequence'):
            binding.goal(dict(stages[0], sequence=invalid))


def test_status_only_exposes_fresh_read_only_advice_for_the_active_team():
    binding = deployment()
    backend = Ros1FormationBackend(binding)
    backend.ros = SimpleNamespace(get_time=lambda: 12.)
    backend.active = 'formation-1'
    backend.active_team = binding.robot_ids[:3]
    a, b, c = backend.active_team
    for robot_id in backend.active_team:
        backend._state_cb(SimpleNamespace(robot_id=robot_id, ready=True, operation_id=backend.active,
            binding_digest=binding.common_digest, instance_id='process', phase='moving', goal_digest='g'), robot_id)
    data = dict(status='advisory', operation_id=backend.active, instance_id='process', goal_digest='g',
        binding_digest=binding.common_digest, robot_ids=list(backend.active_team), leader_id=a,
        suggested_leader_id=c, stamp=11., history_frames=3, candidates=[{'path_xy': [[0., 1.]]}])
    def receive(**changes):
        backend._advice_cb(SimpleNamespace(data=json.dumps(dict(data, **changes))))
        return backend.status()['leader_advice']
    assert receive(suggested_leader_id=binding.robot_ids[-1]) is None
    assert receive(robot_ids=[a, c, b]) is None
    assert receive(instance_id='previous') is None
    assert receive(goal_digest='old') is None
    assert receive(stamp=9.) is None
    advice = receive()
    assert advice['leader_id'] == a and advice['suggested_leader_id'] == c
    assert 'candidates' not in advice and backend.active_team == (a, b, c)
    assert receive(status='unavailable') is None
    backend.states[b][1].phase = 'stopping'
    assert receive() is None
