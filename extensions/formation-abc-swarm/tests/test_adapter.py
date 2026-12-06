from types import SimpleNamespace
from dataclasses import dataclass
import math
import time
import pytest
from formation_fixture import binding, goal
from formation_test_plugin.adapter import Ros1FormationBackend


@pytest.mark.parametrize('phase', ['idle', 'terminal'])
def test_healthy_existing_runtime_is_reused_without_spawning(monkeypatch, phase):
    backend = Ros1FormationBackend(binding())
    monkeypatch.setattr(backend, '_prepare', lambda: SimpleNamespace(Duration=lambda value: value))
    monkeypatch.setattr(backend, '_fresh_state', lambda: SimpleNamespace(ready=True, phase=phase))
    backend.client = SimpleNamespace(wait_for_server=lambda timeout: True)
    monkeypatch.setattr('subprocess.Popen', lambda *a, **kw: pytest.fail('Existing runtime was replaced'))
    backend._ensure_ready(lambda: False)
    assert backend.process is None


def test_wrong_binding_is_rejected_without_replacing_runtime(monkeypatch):
    backend = Ros1FormationBackend(binding())
    backend._state_cb(SimpleNamespace(robot_id=binding().local_id, binding_digest='wrong'), binding().local_id)
    monkeypatch.setattr(backend, '_prepare', lambda: SimpleNamespace())
    monkeypatch.setattr('subprocess.Popen', lambda *a, **kw: pytest.fail('Mismatched runtime was replaced'))
    with pytest.raises(RuntimeError, match='binding_mismatch'):
        backend._ensure_ready(lambda: False)


def test_startup_failure_remains_queryable_by_operation(monkeypatch):
    backend = Ros1FormationBackend(binding())
    def unavailable(_cancelled):
        raise RuntimeError('runtime_not_built')
    monkeypatch.setattr(backend, '_ensure_ready', unavailable)
    outcome = backend.execute(goal())
    assert outcome['status'] == 'failed' and outcome['resource_release_safe']
    status = backend.status(goal()['operation_id'])
    assert status['last_result']['reason_code'] == 'formation_backend_error'
    assert status['last_result']['operation_id'] == goal()['operation_id']


def test_old_scene_cannot_be_admitted_by_fresh_feedback_after_contact_upgrade(monkeypatch):
    backend = Ros1FormationBackend(binding())
    ros = SimpleNamespace(get_param=lambda key, default=None:
        True if key == '/use_sim_time' else 'formation_apf_arena_v2')
    monkeypatch.setattr(backend, '_prepare', lambda: ros)
    monkeypatch.setattr(backend, '_member_evidence', lambda:
        [dict(robot_id=identity, fresh=True) for identity in backend.binding.robot_ids])
    output = backend.assess(goal())
    assert all(member['fresh'] for member in output['members'])
    assert not output['eligible'] and output['reason_code'] == 'scene_not_validated'
    assert backend.process is None


def test_unknown_stop_stays_queryable_and_blocks_new_execution(monkeypatch):
    backend = Ros1FormationBackend(binding())
    backend.uncertain = True
    outcome = backend.execute(goal())
    assert outcome['status'] == 'lost' and not outcome['resource_release_safe']
    assert backend.status(goal()['operation_id'])['requires_stop_recovery']


@pytest.mark.parametrize('deliver_result', [True, False])
def test_terminal_status_before_action_result_waits_for_receipt_and_missing_result_fails_closed(monkeypatch, deliver_result):
    backend = Ros1FormationBackend(binding())
    monkeypatch.setattr(backend, '_ensure_ready', lambda _: None)
    monkeypatch.setattr(backend, '_fresh_state', lambda: object())
    stops, cancellations, calls = [], [], []
    monkeypatch.setattr(backend, '_emergency_stop', lambda: stops.append(True) or True)
    goal_message = lambda: SimpleNamespace(reference_goal=SimpleNamespace(header=SimpleNamespace(),
        pose=SimpleNamespace(position=SimpleNamespace(), orientation=SimpleNamespace())))
    backend.messages = SimpleNamespace(FormationGoal=goal_message, ParticipantLease=lambda **kwargs: kwargs)
    backend.ros = SimpleNamespace(Time=SimpleNamespace(now=lambda: 1.))
    backend.lease_pub = SimpleNamespace(publish=lambda _: None)
    message = SimpleNamespace(status='succeeded', reason_code='goal_reached', runtime_stopped=True,
        resource_release_safe=True, cancellation_acknowledged=False, local_stop_confirmed=True,
        stop_sample_count=8, stop_observation_seconds=.4, avoidance_active_ticks=0,
        min_obstacle_distance_m=1., goal_distance_m=.01, formation_error_m=.01,
        formation_achieved=True, navigation_goal_reached=True, formation_geometry_ok=True,
        follower_behind=True, evaluation_status='formation_and_goal_achieved_stopped',
        formation_distance_m=.6, formation_distance_error_m=0., formation_lateral_error_m=0.,
        formation_process_passed=True, formation_process_samples=8, formation_process_seconds=.4,
        formation_distance_rmse_m=.01, formation_lateral_rmse_m=.01,
        formation_in_tolerance_ratio=1., formation_max_excursion_seconds=0.,
        final_pose=SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 0.))))
    callbacks = {}
    def send_goal(_goal, **kwargs):
        callbacks.update(kwargs)
    def status():
        calls.append(True)
        if deliver_result and len(calls) == 3:
            callbacks['done_cb'](3, message)
        return 3  # Terminal status is observed BEFORE the result arrives.
    backend.client = SimpleNamespace(send_goal=send_goal, get_state=status,
        cancel_goal=lambda: cancellations.append(True), get_result=lambda: None)
    clock = iter(index * .1 for index in range(100))
    monkeypatch.setattr(time, 'monotonic', lambda: next(clock))
    monkeypatch.setattr(time, 'sleep', lambda _: None)
    outcome = backend.execute(goal())
    if deliver_result:
        assert outcome['status'] == 'succeeded' and outcome['resource_release_safe']
        assert outcome['formation_achieved'] and outcome['navigation_goal_reached']
        assert '停车已确认' in outcome['message']
        assert len(calls) >= 3 and not stops and not cancellations
    else:
        assert outcome['status'] == 'lost' and not outcome['resource_release_safe']
        assert outcome['reason_code'] == 'action_result_missing' and backend.uncertain
        assert stops and cancellations


@dataclass(frozen=True, order=True)
class RosStamp:
    secs: int
    nsecs: int

    def to_sec(self):
        return self.secs + self.nsecs / 1e9


@pytest.mark.parametrize('fault', [None, 'missing_scan', 'stale_scan'])
def test_assessment_with_strict_timestamp_types_accepts_fresh_data_and_rejects_sensor_faults(monkeypatch, fault):
    backend = Ros1FormationBackend(binding())
    stamp, now = RosStamp(1646, 183000000), RosStamp(1646, 209000000)
    ros = SimpleNamespace(get_time=now.to_sec, Time=SimpleNamespace(now=lambda: now),
        get_param=lambda key, default=None: True if key == '/use_sim_time' else backend.binding.raw['scene_id'])
    monkeypatch.setattr(backend, '_prepare', lambda: ros)
    backend.ros = ros
    queries = []
    def lookup(_frame, _child, query):
        queries.append(query)
        return (0., 0., 0.), (0., 0., 0., 1.)
    backend.listener = SimpleNamespace(getLatestCommonTime=lambda *_: stamp, lookupTransform=lookup)
    for member in backend.binding.raw['members']:
        velocity = SimpleNamespace(linear=SimpleNamespace(x=0., y=0.), angular=SimpleNamespace(z=0.))
        backend.odometry[member['robot_id']] = (time.monotonic(), SimpleNamespace(
            header=SimpleNamespace(stamp=stamp), child_frame_id=member['base_frame'],
            twist=SimpleNamespace(twist=velocity)))
        backend.scans[member['robot_id']] = (time.monotonic(), SimpleNamespace(
            header=SimpleNamespace(stamp=stamp, frame_id=member['scan_frame']),
            ranges=[float('inf')] * 360, angle_min=-math.pi, angle_increment=math.pi/180,
            range_min=.12, range_max=3.5))
    first_id = backend.binding.local_id
    if fault == 'missing_scan':
        backend.scans.pop(first_id)
    elif fault == 'stale_scan':
        backend.scans[first_id][1].header.stamp = RosStamp(1645, 0)
    if fault:
        members = backend._member_evidence()
        assert members[0]['fresh'] is False and members[1]['fresh'] is True
        assert members[0]['error_type'] == 'ValueError'
        assert ('No laser scan' if fault == 'missing_scan' else 'Stale/unexpected laser scan') in members[0]['feedback_error']
        return
    output = backend.assess(goal())
    assert output['eligible'] is True, output
    assert all(member['fresh'] is True and abs(member['laser_age_seconds'] - .026) < 1e-8
               for member in output['members'])
    assert all(query is stamp for query in queries)
    assert backend.process is None
