from types import SimpleNamespace
import threading

import pytest

from fireclaw_core.agent.robot import Ros1RobotAdapter
from fireclaw_core.ros.ros1_config import Ros1AdapterConfig
from fireclaw_core.ros.ros1_sensor_stream import Ros1SensorStream
from fireclaw_core.sensors.backends import Ros1SensorDiscoveryBackend


@pytest.fixture
def stream_fixture(monkeypatch):
    from fireclaw_core.ros import ros1_sensor_stream as module
    clock = {'wall': 100.0, 'ros': 100.0}
    subscribers = []

    class Subscriber:
        def __init__(self, topic, kind, callback, **kwargs):
            self.topic, self.callback, self.closed = topic, callback, False
            subscribers.append(self)

        def unregister(self):
            self.closed = True

    rospy = SimpleNamespace(core=SimpleNamespace(is_initialized=lambda: True),
        get_name=lambda: '/test', Subscriber=Subscriber,
        Time=SimpleNamespace(now=lambda: SimpleNamespace(to_sec=lambda: clock['ros'])))
    actual_import = module.importlib.import_module
    monkeypatch.setattr(module.importlib, 'import_module', lambda name:
        rospy if name == 'rospy' else SimpleNamespace(get_message_class=lambda kind: object)
        if name == 'roslib.message' else actual_import(name))
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock['wall'])
    stream = Ros1SensorStream()
    stream._rospy = rospy
    topics = {'/scan': 'sensor_msgs/LaserScan', '/camera/image_raw': 'sensor_msgs/Image'}
    monkeypatch.setattr(stream, '_query_topics', lambda: dict(topics))
    return stream, clock, subscribers, topics


def message(stamp=100.0, *, ranges=(1.0, float('inf')), data=b'pixels', frame='base_scan'):
    return SimpleNamespace(header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: stamp),
        frame_id=frame), ranges=ranges, data=data)


def deliver(subscribers, **kwargs):
    for subscriber in subscribers:
        if not subscriber.closed:
            subscriber.callback(message(**kwargs))


def test_discover_is_nonblocking_and_never_performs_graph_or_message_io(stream_fixture, monkeypatch):
    stream, clock, subscribers, _ = stream_fixture
    assert stream.discover().verified_sensors() == []
    stream._refresh_graph()
    assert stream.discover().verified_sensors() == []
    deliver(subscribers)
    monkeypatch.setattr(stream, '_query_topics', lambda: pytest.fail('state read queried ROS master'))
    for _ in range(100):
        assert set(stream.discover().verified_sensors()) == {'rgb_camera', 'lidar'}
    # Health must age on *each* read, rather than reusing a 5-second report.
    clock['wall'] += 2.01
    report = stream.discover()
    assert report.verified_sensors() == []
    assert all(f.health_status == 'stale' for f in report.findings)


@pytest.mark.parametrize('stamp', [90.0, 101.0, float('nan'), float('inf'), 0.0])
def test_stale_future_or_invalid_source_stamp_cannot_verify_sensor(stream_fixture, stamp):
    stream, _, subscribers, _ = stream_fixture
    stream._refresh_graph()
    deliver(subscribers, stamp=stamp)
    assert stream.discover().verified_sensors() == []


def test_replayed_stamp_does_not_renew_sample_when_ros_clock_is_paused(stream_fixture):
    stream, clock, subscribers, _ = stream_fixture
    stream._refresh_graph()
    deliver(subscribers)
    clock['wall'] += 2.1
    deliver(subscribers)
    assert stream.discover().verified_sensors() == []


def test_invalid_current_payload_replaces_healthy_evidence(stream_fixture):
    stream, clock, subscribers, _ = stream_fixture
    stream._refresh_graph()
    deliver(subscribers)
    clock['ros'] += .1
    deliver(subscribers, stamp=100.1, ranges=(float('nan'), float('inf')), data=b'')
    report = stream.discover()
    assert report.verified_sensors() == []
    assert all(f.health_status == 'invalid' for f in report.findings)


def test_graph_expiry_invalidates_snapshot(stream_fixture):
    stream, clock, subscribers, _ = stream_fixture
    stream._refresh_graph()
    deliver(subscribers)
    clock['wall'] += 3.1
    assert stream.discover().runtime_fingerprint is None


def test_background_graph_failure_invalidates_previously_healthy_snapshot(stream_fixture, monkeypatch):
    stream, _, subscribers, _ = stream_fixture
    stream._refresh_graph()
    deliver(subscribers)

    def fail():
        raise OSError('ROS master unavailable')

    monkeypatch.setattr(stream, '_query_topics', fail)
    monkeypatch.setattr(stream._stop, 'wait', lambda seconds: stream._stop.set())
    stream._run()
    assert stream._topics is None
    assert stream._graph_error == 'ROS master unavailable'
    assert stream.discover().verified_sensors() == []


def test_removed_sensor_and_old_callback_cannot_resurrect_evidence(stream_fixture):
    stream, _, subscribers, topics = stream_fixture
    stream._refresh_graph()
    deliver(subscribers)
    old = subscribers[0]
    topics.pop(old.topic)
    stream._refresh_graph()
    old.callback(message(stamp=100.1))
    assert old.closed
    assert all(f.topic != old.topic for f in stream.discover().findings)


def test_namespace_and_fingerprint_follow_existing_discovery_contract(stream_fixture):
    stream, _, subscribers, topics = stream_fixture
    stream = Ros1SensorStream(topic_namespace='/robot2')
    stream._rospy = stream_fixture[0]._rospy
    topics.update({'/robot2/scan': 'sensor_msgs/LaserScan'})
    stream._query_topics = lambda: dict(topics)
    stream._refresh_graph()
    deliver(subscribers)
    report = stream.discover()
    assert report.verified_sensors() == ['lidar']
    assert [f.topic for f in report.findings] == ['/robot2/scan']


def test_runtime_owns_subscription_start_and_stop(stream_fixture):
    stream, _, subscribers, _ = stream_fixture
    refreshed = threading.Event()
    refresh = stream._refresh_graph

    def run_once():
        refresh()
        refreshed.set()

    stream._refresh_graph = run_once
    wrapper = Ros1SensorDiscoveryBackend(stream)
    wrapper.start()
    assert refreshed.wait(1.0)
    thread = stream._thread
    wrapper.start()
    assert stream._thread is thread
    deliver(subscribers)
    wrapper.stop()
    assert not thread.is_alive()
    assert all(item.closed for item in subscribers)
    assert stream.discover().verified_sensors() == []


def test_adapter_starts_and_stops_sensor_backend_with_ros_runtime(monkeypatch):
    events = []
    robot = Ros1RobotAdapter(config=Ros1AdapterConfig(robot_id='r1'))
    robot.runtime_lifecycle = SimpleNamespace(
        start=lambda: (events.append('runtime_start') or SimpleNamespace(status='ready')),
        stop=lambda: (events.append('runtime_stop') or SimpleNamespace(to_dict=lambda: {})))
    robot.sensor_discovery = SimpleNamespace(start=lambda: events.append('sensors_start'),
                                            stop=lambda: events.append('sensors_stop'))
    monkeypatch.setattr(robot, '_lookup_pose', lambda **kwargs: {'x': 0})
    monkeypatch.setattr(robot, 'runtime_state', lambda: {})
    robot.start_runtime()
    robot.stop_runtime()
    assert events == ['runtime_start', 'sensors_start', 'sensors_stop', 'runtime_stop']


def test_state_pose_read_does_not_wait_for_new_transform(monkeypatch):
    robot = Ros1RobotAdapter(config=Ros1AdapterConfig(robot_id='r1'))
    timeouts = []
    monkeypatch.setattr(robot, '_lookup_pose', lambda **kwargs: timeouts.append(kwargs['timeout_seconds']))
    assert robot.get_robot_state().pose is None
    assert timeouts == [0.0]


@pytest.mark.parametrize('operation', ['start', 'stop'])
def test_sensor_lifecycle_failure_still_shuts_down_ros(operation):
    events = []

    def fail():
        raise OSError('sensor lifecycle failure')

    robot = Ros1RobotAdapter(config=Ros1AdapterConfig(robot_id='r1'))
    robot.runtime_lifecycle = SimpleNamespace(
        start=lambda: SimpleNamespace(status='ready'),
        stop=lambda: events.append('runtime_stop'))
    robot.sensor_discovery = SimpleNamespace(**{operation: fail})
    with pytest.raises(OSError, match='sensor lifecycle failure'):
        getattr(robot, operation + '_runtime')()
    assert events == ['runtime_stop']


def test_navigation_projection_and_execution_recheck_live_bound_topics(stream_fixture, monkeypatch, tmp_path):
    from pathlib import Path
    from fireclaw_core.agent.agent import FireClawAgent
    from fireclaw_core.agent.robot_profile import load_robot_capability_profile
    from fireclaw_core.memory.memory import JsonlMemoryStore
    from fireclaw_core.plugin.extension_loader import discover_fireclaw_extensions
    from fireclaw_core.sensors.backends import create_profile_sensor_discovery_backend
    from fireclaw_core.sensors.tool_matching import HardwareMatcher

    fake, clock, subscribers, _ = stream_fixture
    root = Path(__file__).resolve().parents[1]
    profile = load_robot_capability_profile(root / "examples/robot_profiles/gazebo_turtlebot3.toml")
    paths = [root / "extensions/navigation-move-base"]
    manifests = [item.manifest for item in discover_fireclaw_extensions(paths).candidates]
    matcher = HardwareMatcher.bind(manifests, mode="real", profile=profile, configs={})
    backend = create_profile_sensor_discovery_backend(profile, matcher=matcher)
    stream = backend.delegate
    stream._rospy = fake._rospy
    topics = {"/scan": "sensor_msgs/LaserScan", "/odom": "nav_msgs/Odometry",
              "/move_base/status": "actionlib_msgs/GoalStatusArray", "/cmd_vel": "geometry_msgs/Twist",
              "/map": "nav_msgs/OccupancyGrid"}
    monkeypatch.setattr(stream, "_query_topics", lambda: topics)
    monkeypatch.setattr(stream, "_query_interfaces", lambda current: {
        "publishers": {key: ["/driver"] for key in current}, "subscribers": ["/cmd_vel"], "types": current,
    })
    stream._refresh_graph()
    deliver(subscribers)
    adapter = Ros1RobotAdapter(config=Ros1AdapterConfig(robot_id=profile.robot_id),
                               sensor_discovery=backend, hardware_matcher=matcher)
    monkeypatch.setattr(adapter, "_lookup_pose", lambda **kwargs: {
        "x": 0, "y": 0, "yaw": 0, "frame_id": "map",
    })
    agent = FireClawAgent(robot=adapter, robot_profile=profile, dry_run=False,
                          extension_paths=paths, plugin_services={"adapter": "ros1"},
                          memory=JsonlMemoryStore(tmp_path / "audit.jsonl"))
    name = "navigate_to_point"

    def context(phase):
        return agent._capability_policy_context(
            phase=phase, structured_task=None, robot_state=adapter.get_robot_state(),
        )

    initial = context("planning")
    assert name in initial.hardware_tools
    assert agent.capability_policy.project([name], context=initial).after == (name,)
    # Only odometry stops. Laser evidence is still healthy and cannot mask the lost stream.
    clock["wall"] += 2.1
    clock["ros"] += 2.1
    for subscriber in subscribers:
        if subscriber.topic != "/odom":
            subscriber.callback(message(stamp=102.1))
    latest = context("execution")
    assert "lidar" in latest.runtime_state.available_sensors
    assert not agent.capability_policy.project([name], context=context("planning")).after
    decision = agent.capability_policy.evaluate(name, {"x": 1.0, "y": 2.0}, context=latest)
    stage = next(stage for stage in decision.stages if stage.stage == "runtime_state")
    assert stage.reason_code == "hardware_requirements_unmet"
    assert stage.evidence["hardware_match"]["missing_signals"] == ["odometry"]
    assert decision.status == "block"
    deliver(subscribers, stamp=102.1)
    assert agent.capability_policy.project([name], context=context("planning")).after == (name,)
    # A failed state probe must not fall back to a static sensor list.
    adapter.sensor_discovery = None
    adapter.available_sensors = ["lidar"]
    assert not agent.capability_policy.project([name], context=context("planning")).after
    adapter.hardware_matcher = None
    assert not agent.capability_policy.project([name], context=context("planning")).after
    assert not adapter.commands
