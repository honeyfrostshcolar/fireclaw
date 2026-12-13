from types import SimpleNamespace
import threading

import pytest

from formation_fixture import binding
from formation_test_plugin.adapter import Ros1FormationBackend
import formation_test_plugin.stop_evidence as witness
from fireclaw_plugin_sdk import stop_evidence_service_id
from test_plugin import register, PLUGIN


def fake_observer(monkeypatch, fault=None):
    clock = SimpleNamespace(now=0.)
    b = binding()
    backend = Ros1FormationBackend(b)
    subscribers, published, cancelled = [], [], []
    def update():
        stamp = 10. if fault == 'frozen' else 10. + clock.now
        if fault == 'stale': stamp -= 1.
        linear = SimpleNamespace(x=.1 if fault == 'moving' else 0., y=0., z=0.)
        angular = SimpleNamespace(x=.1 if fault == 'roll_motion' else 0., y=0., z=float('nan') if fault == 'invalid' else 0.)
        message = SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: stamp)),
            child_frame_id='wrong' if fault == 'frame' else b.local['base_frame'],
            twist=SimpleNamespace(twist=SimpleNamespace(linear=linear, angular=angular)))
        backend.own_odom = None if fault == 'missing' else (clock.now, message)
        for callback in subscribers:
            callback(SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 10.+clock.now)),
                status_list=[SimpleNamespace(status=1)] if fault == 'active' else []))
    def sleep(seconds):
        clock.now += seconds
        update()
    monkeypatch.setattr(witness, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    class Handle:
        def publish(self, message): published.append(message)
        def unregister(self): pass
    def subscribe(_topic, _kind, callback, **kwargs):
        subscribers.append(callback)
        update()
        return Handle()
    def graph():
        if fault == 'master': raise OSError('master unavailable')
        pubs = [[b.local['cmd_topic'], ['/foreign']]] if fault == 'publisher' else []
        if fault in ('active','inactive'):
            pubs.append([b.endpoint()+'/execute/status', ['/'+b.node_name]])
        return 1, '', [pubs, [], []]
    ros = SimpleNamespace(get_param=lambda *args: fault != 'real', get_time=lambda: 10.+clock.now,
        get_name=lambda: '/gateway', Publisher=lambda *args, **kwargs: Handle(), Subscriber=subscribe,
        get_master=lambda: SimpleNamespace(getSystemState=graph, lookupNode=lambda name: (-1,'',None)))
    backend._prepare = lambda: ros
    backend.client = SimpleNamespace(cancel_all_goals=lambda: cancelled.append(True))
    monkeypatch.setattr(witness.importlib, 'import_module', lambda name: SimpleNamespace(
        Twist=lambda: SimpleNamespace(linear=SimpleNamespace(x=0.,y=0.,z=0.),angular=SimpleNamespace(x=0.,y=0.,z=0.)),
        GoalStatusArray=object))
    update()
    return backend, published, cancelled


@pytest.mark.parametrize('fault', [None,'inactive','moving','roll_motion','invalid','frozen','stale','missing','frame','publisher','master','active','real'])
def test_recovery_requires_continuous_fresh_stationarity_and_inactive_runtime(monkeypatch, fault):
    backend, published, cancelled = fake_observer(monkeypatch, fault)
    result = witness.FormationStopEvidence(backend).collect_stop_evidence(robot_id=backend.binding.local_id)
    assert (result['status'] == 'stopped') == (fault in (None,'inactive')), result
    assert backend.process is None and backend.active is None
    assert not backend.execution_lock.locked()
    assert all(message.linear.x == message.angular.z == 0. for message in published)
    if result['status'] == 'stopped':
        assert result['details']['stationary_samples'] >= 3 and result['details']['observation_seconds'] >= .4
        assert cancelled


def test_recovery_witness_is_local_and_never_overlaps_an_active_handler(monkeypatch):
    backend, published, _ = fake_observer(monkeypatch)
    provider = witness.FormationStopEvidence(backend)
    with pytest.raises(ValueError, match='local robot'):
        provider.collect_stop_evidence(robot_id=backend.binding.peer['robot_id'])
    backend.execution_lock.acquire()
    try:
        assert provider.collect_stop_evidence(robot_id=backend.binding.local_id)['status'] == 'unknown'
    finally:
        backend.execution_lock.release()
    assert not published


def test_registered_witness_is_lazy_and_only_exposed_by_simulation_robot_gateway():
    name = stop_evidence_service_id(witness.FormationStopEvidence.provider_id)
    host = register()
    assert host.get('service', name).value.backend is host.get('service', PLUGIN.BACKEND_SERVICE).value
    assert host.get('service', name).value.backend.ros is None
    assert register(role='mission_agent').get('service', name) is None
    assert register(mode='real').get('service', name) is None


def test_only_confirmed_local_recovery_clears_backend_uncertainty():
    backend = Ros1FormationBackend(binding())
    backend.uncertain = True
    for kind, identity in (('resource_admission.recovery_requested',binding().local_id),
                           ('resource_admission.recovered','other')):
        backend.on_robot_event(dict(type=kind,payload=dict(robot_id=identity,status='recovered')))
        assert backend.uncertain
    backend.on_robot_event(dict(type='resource_admission.recovered',
        payload=dict(robot_id=binding().local_id,status='recovered')))
    assert not backend.uncertain
