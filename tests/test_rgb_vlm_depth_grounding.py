"""Tests for P0-B aligned-depth RGB-D grounding -> Gateway -> FireClawEntity pipeline."""

from __future__ import annotations

from dataclasses import replace
import importlib
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace

import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_plugin_sdk import ObservationHost


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
SCOPE = {"mission_id": "mission-depth-1", "task_id": "task-1", "session_id": "session-1"}
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")
SCENE_WITH_AND_WITHOUT_BBOX = {
    "summary": "前方可见消防阀门箱与不明遮挡物。",
    "entities": [
        {
            "name": "消防阀门箱",
            "entity_kind": "equipment",
            "confidence": 0.9,
            "description": "位于画面中央前方2米处的红色箱体。",
            "bbox": [0.25, 0.25, 0.75, 0.75],
        },
        {
            "name": "远处烟雾",
            "entity_kind": "smoke_source",
            "confidence": 0.6,
            "description": "边界不清、无定位框。",
        },
    ],
}


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class FakeSource:
    last_error = None

    def __init__(self):
        self.started = self.stopped = 0

    def start(self, consumer):
        self.started += 1
        self.consumer = consumer

    def stop(self):
        self.stopped += 1


def _load(host, *, config=None):
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True, **(config or {})}},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok, report.to_dict()
    return registry


def _rgb_frame(
    service,
    clock,
    *,
    stamp: float = 10.0,
    frame_id: str = "fireclaw_camera_optical_frame",
    pixel_value: int = 120,
):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    module = sys.modules[type(service).__module__]
    frames = importlib.import_module(module.__package__ + ".frames")
    msg = SimpleNamespace(
        encoding="rgb8",
        width=20,
        height=20,
        step=60,
        data=bytes([pixel_value] * (20 * 20 * 3)),
        header=SimpleNamespace(frame_id=frame_id, stamp=SimpleNamespace(to_sec=lambda: stamp)),
    )
    return frames.encode_rgb_message(msg, received_at=clock(), max_bytes=service.policy.max_image_bytes)


def _depth_bundle(service, clock, *, depth_value_m: float = 2.0, stamp: float = 10.0):
    module = sys.modules[type(service).__module__]
    dg = importlib.import_module(module.__package__ + ".depth_grounding")
    depths = [depth_value_m] * (20 * 20)
    depth_msg = SimpleNamespace(
        encoding="32FC1",
        width=20,
        height=20,
        step=80,
        is_bigendian=0,
        data=struct.pack("<" + "f" * len(depths), *depths),
        header=SimpleNamespace(frame_id="fireclaw_camera_optical_frame", stamp=SimpleNamespace(to_sec=lambda: stamp)),
    )
    depth = dg.decode_depth_message(depth_msg, received_at=clock())
    intrinsics = dg.CameraIntrinsics(
        width=20, height=20, fx=20.0, fy=20.0, cx=9.5, cy=9.5, frame_id="fireclaw_camera_optical_frame"
    )
    tf = dg.RigidTransform3D(
        translation=(1.0, 2.0, 0.3),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="fireclaw_camera_optical_frame",
        stamp_seconds=stamp,
    )
    return depth, intrinsics, tf


def test_depth_policy_config_validation_and_host_authority_boundary(tmp_path):
    host = ObservationHost(
        "robot-1",
        "vision-test",
        tmp_path / "images",
        lambda m, t: json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False),
        lambda s, p, ts: "evt-1",
        depth_grounding_enabled=False,
    )
    reg = _load(host, config={"depth_grounding_enabled": True})
    service = reg.get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})
    rgb = _rgb_frame(service, clock)
    depth, info, tf = _depth_bundle(service, clock)
    service.offer_rgbd(rgb, depth=depth, camera_info=info, camera_to_map=tf)
    res = service.tick()
    assert res["status"] == "observed"
    assert res["position_status"] == "unknown"
    assert "pose" not in res["entities"][0]

    # Invalid depth policy fails registration cleanly
    bad = FireClawPluginHost()
    report = load_fireclaw_extensions(
        bad,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={
            PLUGIN_ID: {
                "enabled": True,
                "depth_grounding_enabled": True,
                "depth_min_range_m": 6.0,
                "depth_max_range_m": 2.0,
            }
        },
        services={HOST: replace(host, depth_grounding_enabled=True), "adapter": "ros1"},
    )
    assert not report.ok


def test_service_grounds_entity_with_depth_and_degrades_missing_bbox_or_stale_depth(tmp_path):
    calls, records = [], []

    def complete(messages, tokens):
        calls.append(messages)
        return json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False)

    def record(scope, payload, observed_at):
        records.append((dict(scope), payload, observed_at))
        return f"evt-{len(records)}"

    host = ObservationHost(
        "robot-1", "vision-test", tmp_path / "images", complete, record,
        depth_grounding_enabled=True,
    )
    service = _load(host, config={"depth_grounding_enabled": True}).get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})

    rgb = _rgb_frame(service, clock, stamp=10.0)
    depth, info, tf = _depth_bundle(service, clock, depth_value_m=2.0, stamp=10.0)
    service.offer_rgbd(rgb, depth=depth, camera_info=info, camera_to_map=tf)
    res = service.tick()

    assert res["status"] == "observed"
    assert "bounding box" in calls[0][0]["content"] or "bbox" in calls[0][0]["content"]
    assert res["position_status"] == "partial"
    payload = records[0][1]
    assert payload["authority"] == "advisory"
    assert payload["position_status"] == "partial"
    assert abs(payload["camera_pose"]["x"] - 1.0) < 1e-6

    grounded = payload["entities"][0]
    assert grounded["pose"]["frame_id"] == "map"
    assert abs(grounded["pose"]["x"] - 3.0) < 0.2
    assert abs(grounded["pose"]["y"] - 2.0) < 0.2
    assert grounded["attributes"]["grounding"] == "aligned_depth_median"
    assert grounded["attributes"]["position_status"] == "grounded"
    assert grounded["attributes"]["authority"] == "advisory"

    ungrounded = payload["entities"][1]
    assert "pose" not in ungrounded
    assert ungrounded["attributes"]["position_status"] == "unknown"
    assert ungrounded["attributes"]["grounding_reason"] == "missing_bbox"

    # Next interval: desynchronized depth degrades entire frame back to unknown safely
    clock.now += 15
    rgb2 = _rgb_frame(service, clock, stamp=25.0, pixel_value=210)
    stale_depth, _, _ = _depth_bundle(service, clock, stamp=20.0)  # delta = 5.0s > max_sync_delta_seconds
    service.offer_rgbd(rgb2, depth=stale_depth, camera_info=info, camera_to_map=tf)
    res2 = service.tick()
    assert res2["status"] == "observed"
    assert res2["position_status"] == "unknown"
    assert "pose" not in records[1][1]["entities"][0]
    assert records[1][1]["entities"][0]["attributes"]["grounding_reason"] == "depth_rgb_desync"


def test_gateway_e2e_depth_grounding_persists_entity_pose_and_enforces_safety_gates(tmp_path):
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True, "depth_grounding_enabled": True}},
        memory_path=str(tmp_path / "memory.jsonl"),
        event_path=str(tmp_path / "events.jsonl"),
        task_queue_path=str(tmp_path / "queue.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))
    host = gateway._extension_services()[HOST]
    assert host.depth_grounding_enabled is True
    host = replace(
        host,
        model="vision-test",
        complete=lambda m, t: json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False),
    )
    service = _load(host, config={"depth_grounding_enabled": True}).get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})
    rgb = _rgb_frame(service, clock, stamp=10.0)
    depth, info, tf = _depth_bundle(service, clock, depth_value_m=2.0, stamp=10.0)
    service.offer_rgbd(rgb, depth=depth, camera_info=info, camera_to_map=tf)

    res = service.tick()
    assert res["status"] == "observed"
    assert res["position_status"] == "partial"

    # Verify FireClawEntity + SQLite R*Tree spatial query via EntityMemoryTools
    queried = gateway.entity_memory_tools.execute(
        "query_firefighting_entities",
        {"frame_id": "map", "near_x": 3.0, "near_y": 2.0, "radius_m": 1.0},
        mission_id="mission-depth-1",
    )
    assert queried["count"] == 1
    entity = queried["entities"][0]
    assert entity["canonical_name"] == "消防阀门箱"
    assert abs(entity["current_pose"]["x"] - 3.0) < 0.2
    assert abs(entity["current_pose"]["y"] - 2.0) < 0.2
    assert entity["advisory_only"] is True

    # Shared world query sees last_observed_pose while still prohibiting action authorization
    facade = MissionMemoryFacade(
        store=gateway.embodied_memory,
        entity_memory=gateway.entity_memory,
        runtime_mode="simulation",
    )
    recalled = facade.query_world_entities(
        MemoryAccessContext(
            mission_id="mission-depth-2",
            runtime_mode="simulation",
            requester_id="operator-1",
            scopes=frozenset({"state.read"}),
        ),
        name="消防阀门箱",
    )
    assert recalled["count"] == 1
    assert abs(recalled["entities"][0]["last_observed_pose"]["x"] - 3.0) < 0.2
    assert recalled["entities"][0]["can_authorize_action"] is False

    # Security rejection checks even with depth_grounding_enabled=True
    with pytest.raises(ValueError):
        gateway._record_plugin_observation(
            SCOPE,
            {
                "authority": "advisory",
                "position_status": "grounded",
                "pose": {"frame_id": "map", "x": 1.0, "y": 2.0},
                "entities": [],
            },
            "2026-12-09T00:00:00+00:00",
        )
    with pytest.raises(ValueError):
        gateway._record_plugin_observation(
            SCOPE,
            {
                "authority": "advisory",
                "position_status": "grounded",
                "entities": [
                    {
                        "name": "伪造物体",
                        "entity_kind": "obstacle",
                        "confidence": 0.5,
                        "pose": {"frame_id": "map", "x": 1.0, "y": 2.0},
                        "attributes": {"grounding": "vlm_guess", "position_status": "grounded", "authority": "advisory"},
                    }
                ],
            },
            "2026-12-09T00:00:00+00:00",
        )


def test_gateway_blocks_depth_grounding_when_disabled_or_outside_simulation(tmp_path):
    default_gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True}},
        memory_path=str(tmp_path / "m1.jsonl"),
        event_path=str(tmp_path / "e1.jsonl"),
        task_queue_path=str(tmp_path / "q1.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "b1.jsonl"),
        world_scope=WORLD,
    ))
    assert default_gateway._extension_services()[HOST].depth_grounding_enabled is False
    with pytest.raises(ValueError, match="visual_observation_requires_advisory_unknown_position"):
        default_gateway._record_plugin_observation(
            SCOPE,
            {
                "authority": "advisory",
                "position_status": "grounded",
                "entities": [],
            },
            "2026-12-09T00:00:00+00:00",
        )
    with pytest.raises(ValueError, match="visual_object_grounding_not_enabled"):
        default_gateway._record_plugin_observation(
            SCOPE,
            {
                "authority": "advisory",
                "position_status": "unknown",
                "entities": [{"name": "x", "pose": {"frame_id": "map", "x": 1.0, "y": 2.0}}],
            },
            "2026-12-09T00:00:00+00:00",
        )

    real_gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True, "depth_grounding_enabled": True}},
        memory_path=str(tmp_path / "m2.jsonl"),
        event_path=str(tmp_path / "e2.jsonl"),
        task_queue_path=str(tmp_path / "q2.jsonl"),
        embodied_runtime_mode="real",
        embodied_memory_path=str(tmp_path / "b2.jsonl"),
        world_scope=WORLD,
    ))
    assert real_gateway._extension_services()[HOST].depth_grounding_enabled is False
    with pytest.raises(ValueError, match="visual_object_grounding_not_enabled"):
        real_gateway._record_plugin_observation(
            SCOPE,
            {
                "authority": "advisory",
                "position_status": "unknown",
                "camera_pose": {"frame_id": "map", "x": 0.0, "y": 0.0},
                "entities": [],
            },
            "2026-12-09T00:00:00+00:00",
        )


def test_ros1_rgbd_source_matches_closest_depth_and_prefers_stamped_tf(monkeypatch):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    host = ObservationHost(
        "robot-1",
        "vision-test",
        Path("/tmp"),
        lambda m, t: "{}",
        lambda s, p, ts: "evt-1",
    )
    service = _load(host).get("service", SERVICE).value
    frames = importlib.import_module(sys.modules[type(service).__module__].__package__ + ".frames")

    subscribers = {}
    tf_queries = []

    class _FakeTime:
        def __init__(self, sec: float):
            self._sec = float(sec)

        @classmethod
        def from_sec(cls, sec: float):
            return cls(sec)

        def to_sec(self) -> float:
            return self._sec

    class _FakeSub:
        def __init__(self):
            self.unregistered = False

        def unregister(self):
            self.unregistered = True

    def _subscribe(topic, msg_cls, callback, **_kwargs):
        sub = _FakeSub()
        subscribers[topic] = (callback, sub)
        return sub

    class _FakeTfBuffer:
        fail_stamped = False

        def lookup_transform(self, target_frame, source_frame, stamp_obj, timeout):
            stamp_sec = stamp_obj.to_sec()
            tf_queries.append((target_frame, source_frame, stamp_sec, timeout.to_sec()))
            if stamp_sec > 0.0:
                if self.fail_stamped:
                    raise RuntimeError("extrapolation")
                return SimpleNamespace(
                    header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: stamp_sec)),
                    transform=SimpleNamespace(
                        translation=SimpleNamespace(x=1.5, y=2.5, z=0.2),
                        rotation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
                    ),
                )
            return SimpleNamespace(
                header=SimpleNamespace(stamp=SimpleNamespace(to_sec=lambda: 99.0)),
                transform=SimpleNamespace(
                    translation=SimpleNamespace(x=9.0, y=9.0, z=0.2),
                    rotation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
                ),
            )

    fake_rospy = SimpleNamespace(
        core=SimpleNamespace(is_initialized=lambda: True),
        Time=_FakeTime,
        Duration=lambda sec: _FakeTime(sec),
        Subscriber=_subscribe,
    )
    fake_sensor_msgs = SimpleNamespace(Image=object, CameraInfo=object)
    fake_tf2 = SimpleNamespace(Buffer=_FakeTfBuffer, TransformListener=lambda buf: SimpleNamespace(buf=buf))

    monkeypatch.setitem(sys.modules, "rospy", fake_rospy)
    monkeypatch.setitem(sys.modules, "sensor_msgs", SimpleNamespace(msg=fake_sensor_msgs))
    monkeypatch.setitem(sys.modules, "sensor_msgs.msg", fake_sensor_msgs)
    monkeypatch.setitem(sys.modules, "tf2_ros", fake_tf2)

    source = frames.Ros1RgbdSource(
        "/camera/rgb/image_raw",
        "/camera/depth/image_raw",
        "/camera/rgb/camera_info",
        "map",
        0.0,
        64000,
    )
    samples = []
    source.start(samples.append)

    def _make_depth(stamp: float, value: float):
        depths = [value] * (20 * 20)
        return SimpleNamespace(
            encoding="32FC1",
            width=20,
            height=20,
            step=80,
            is_bigendian=0,
            data=struct.pack("<" + "f" * len(depths), *depths),
            header=SimpleNamespace(frame_id="fireclaw_camera_optical_frame", stamp=SimpleNamespace(to_sec=lambda: stamp)),
        )

    def _make_rgb(stamp: float):
        return SimpleNamespace(
            encoding="rgb8",
            width=20,
            height=20,
            step=60,
            data=bytes([120] * (20 * 20 * 3)),
            header=SimpleNamespace(frame_id="fireclaw_camera_optical_frame", stamp=SimpleNamespace(to_sec=lambda: stamp)),
        )

    on_depth = subscribers["/camera/depth/image_raw"][0]
    on_rgb = subscribers["/camera/rgb/image_raw"][0]

    # Latest depth is at 12.0s, while 10.01s matches the incoming RGB stamp (10.0s) closest.
    on_depth(_make_depth(8.0, 1.0))
    on_depth(_make_depth(10.01, 2.0))
    on_depth(_make_depth(12.0, 5.0))
    on_rgb(_make_rgb(10.0))

    assert len(samples) == 1
    assert samples[0].depth is not None
    assert samples[0].depth.sensor_stamp == pytest.approx(10.01)
    assert samples[0].camera_to_map is not None
    assert samples[0].camera_to_map.translation == pytest.approx((1.5, 2.5, 0.2))
    assert tf_queries[0][2] == pytest.approx(10.0)

    # When stamped lookup fails, fallback to Time(0) still returns a valid transform.
    source._tf_buffer.fail_stamped = True
    on_rgb(_make_rgb(10.2))
    assert len(samples) == 2
    assert samples[1].camera_to_map is not None
    assert samples[1].camera_to_map.translation == pytest.approx((9.0, 9.0, 0.2))
    assert tf_queries[-1][2] == pytest.approx(0.0)

    source._tf_buffer.fail_stamped = False
    on_depth(_make_depth(14.20, 2.0))
    on_rgb(_make_rgb(14.0))
    assert samples[-1].depth_to_map is not None

    source.stop()
    assert all(sub.unregistered for _cb, sub in subscribers.values())


def test_service_rejects_excessive_depth_iqr_when_policy_configured(tmp_path):
    records = []

    def complete(messages, tokens):
        return json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False)

    def record(scope, payload, observed_at):
        records.append((dict(scope), payload, observed_at))
        return f"evt-{len(records)}"

    bad_host = ObservationHost(
        "robot-1", "vision-test", tmp_path / "bad_images", complete, record,
        depth_grounding_enabled=True,
    )
    bad = FireClawPluginHost()
    bad_report = load_fireclaw_extensions(
        bad,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True, "depth_grounding_enabled": True, "max_depth_iqr_m": 0.0}},
        services={HOST: bad_host, "adapter": "ros1"},
    )
    assert not bad_report.ok

    host = ObservationHost(
        "robot-1", "vision-test", tmp_path / "images", complete, record,
        depth_grounding_enabled=True,
    )
    service = _load(host, config={"depth_grounding_enabled": True, "max_depth_iqr_m": 0.35}).get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})

    # Build a bimodal half-foreground (0.6m) / half-background (4.2m) 20x20 depth image.
    rgb = _rgb_frame(service, clock, stamp=10.0)
    base_depth, info, tf = _depth_bundle(service, clock, depth_value_m=2.0, stamp=10.0)
    bimodal_depths = [0.6 if (col < 10) else 4.2 for _row in range(20) for col in range(20)]
    bimodal_depth = replace(base_depth, depths_m=tuple(bimodal_depths))
    service.offer_rgbd(rgb, depth=bimodal_depth, camera_info=info, camera_to_map=tf)
    res = service.tick()
    assert res["status"] == "observed"
    assert res["position_status"] == "unknown"
    grounded = records[0][1]["entities"][0]
    assert "pose" not in grounded
    assert grounded["attributes"]["grounding_reason"] == "excessive_depth_iqr"


def test_service_rejects_rotation_sheared_rgbd_and_allows_stationary_sync_lag(tmp_path):
    import math

    records = []

    def complete(messages, tokens):
        return json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False)

    def record(scope, payload, observed_at):
        records.append((dict(scope), payload, observed_at))
        return f"evt-{len(records)}"

    host = ObservationHost(
        "robot-1", "vision-test", tmp_path / "rot_images", complete, record,
        depth_grounding_enabled=True,
    )
    service = _load(host, config={"depth_grounding_enabled": True, "max_depth_sync_yaw_rad": 0.05}).get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})

    # 1. Stationary 0.20s RGB/Depth stagger with 0.0 rad yaw delta grounds cleanly.
    rgb1 = _rgb_frame(service, clock, stamp=10.2)
    depth1, info1, tf1 = _depth_bundle(service, clock, depth_value_m=2.0, stamp=10.0)
    service.offer_rgbd(rgb1, depth=depth1, camera_info=info1, camera_to_map=tf1, depth_to_map=tf1)
    res1 = service.tick()
    assert res1["position_status"] == "partial"

    # 2. Fast spin (~0.30 rad yaw shift between RGB and Depth stamps) degrades to depth_rgb_rotation_desync.
    clock.now += 15
    rgb2 = _rgb_frame(service, clock, stamp=25.2, pixel_value=210)
    depth2, info2, tf2 = _depth_bundle(service, clock, depth_value_m=2.0, stamp=25.0)
    spun_depth_tf = replace(
        tf2,
        rotation_xyzw=(0.0, 0.0, math.sin(0.15), math.cos(0.15)),
        stamp_seconds=25.0,
    )
    service.offer_rgbd(rgb2, depth=depth2, camera_info=info2, camera_to_map=tf2, depth_to_map=spun_depth_tf)
    res2 = service.tick()
    assert res2["position_status"] == "unknown"
    assert records[-1][1]["entities"][0]["attributes"]["grounding_reason"] == "depth_rgb_rotation_desync"


def test_real_mode_gateway_enables_depth_grounding_only_with_explicit_opt_in_and_strict_tf(tmp_path):
    # RGB observation enabled in real mode WITHOUT real_depth_grounding_enabled stays ungrounded.
    rgb_only_gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {
            "enabled": True,
            "real_observation_enabled": True,
            "depth_grounding_enabled": True,
        }},
        memory_path=str(tmp_path / "m1.jsonl"),
        event_path=str(tmp_path / "e1.jsonl"),
        task_queue_path=str(tmp_path / "q1.jsonl"),
        embodied_runtime_mode="real",
        embodied_memory_path=str(tmp_path / "b1.jsonl"),
        world_scope=WORLD,
    ))
    assert rgb_only_gateway._extension_services()[HOST].depth_grounding_enabled is False

    # Full opt-in real RGB-D depth grounding.
    full_cfg = {
        "enabled": True,
        "real_observation_enabled": True,
        "depth_grounding_enabled": True,
        "real_depth_grounding_enabled": True,
    }
    real_gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: full_cfg},
        memory_path=str(tmp_path / "m2.jsonl"),
        event_path=str(tmp_path / "e2.jsonl"),
        task_queue_path=str(tmp_path / "q2.jsonl"),
        embodied_runtime_mode="real",
        embodied_memory_path=str(tmp_path / "b2.jsonl"),
        world_scope=WORLD,
    ))
    host = real_gateway._extension_services()[HOST]
    assert host.runtime_mode == "real"
    assert host.depth_grounding_enabled is True
    host = replace(
        host,
        model="vision-real",
        complete=lambda m, t: json.dumps(SCENE_WITH_AND_WITHOUT_BBOX, ensure_ascii=False),
    )
    reg = FireClawPluginHost()
    report = load_fireclaw_extensions(
        reg,
        (PLUGIN,),
        mode="real",
        role="robot_agent",
        plugin_configs={PLUGIN_ID: full_cfg},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok, report.to_dict()
    service = reg.get("service", SERVICE).value
    assert service.depth_grounding_active is True
    assert service.source.allow_latest_tf_fallback is False
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    service.on_robot_event({"type": "observation.task_started", "task_id": "task-1", "payload": dict(SCOPE)})
    rgb = _rgb_frame(service, clock, stamp=10.0)
    depth, info, tf = _depth_bundle(service, clock, depth_value_m=2.0, stamp=10.0)
    service.offer_rgbd(rgb, depth=depth, camera_info=info, camera_to_map=tf)

    res = service.tick()
    assert res["status"] == "observed"
    assert res["position_status"] == "partial"

    queried = real_gateway.entity_memory_tools.execute(
        "query_firefighting_entities",
        {"frame_id": "map", "near_x": 3.0, "near_y": 2.0, "radius_m": 1.0},
        mission_id="mission-depth-1",
    )
    assert queried["count"] == 1
    assert queried["entities"][0]["advisory_only"] is True
    assert abs(queried["entities"][0]["current_pose"]["x"] - 3.0) < 0.2

    facade = MissionMemoryFacade(
        store=real_gateway.embodied_memory,
        entity_memory=real_gateway.entity_memory,
        runtime_mode="real",
    )
    recalled = facade.query_world_entities(
        MemoryAccessContext(
            mission_id="mission-depth-2",
            runtime_mode="real",
            requester_id="operator-1",
            scopes=frozenset({"state.read"}),
        ),
        name="消防阀门箱",
    )
    assert recalled["count"] == 1
    assert recalled["entities"][0]["can_authorize_action"] is False


def test_ros1_rgbd_source_real_mode_rejects_unstamped_tf_fallback(monkeypatch):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    host = ObservationHost(
        "robot-1",
        "vision-test",
        Path("/tmp"),
        lambda m, t: "{}",
        lambda s, p, ts: "evt-1",
        runtime_mode="real",
        depth_grounding_enabled=True,
    )
    reg = FireClawPluginHost()
    report = load_fireclaw_extensions(
        reg,
        (PLUGIN,),
        mode="real",
        role="robot_agent",
        plugin_configs={PLUGIN_ID: {
            "enabled": True,
            "real_observation_enabled": True,
            "depth_grounding_enabled": True,
            "real_depth_grounding_enabled": True,
        }},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok, report.to_dict()
    source = reg.get("service", SERVICE).value.source
    assert source.allow_latest_tf_fallback is False

    subscribers = {}

    class _FakeTime:
        def __init__(self, sec: float):
            self._sec = float(sec)

        @classmethod
        def from_sec(cls, sec: float):
            return cls(sec)

        def to_sec(self) -> float:
            return self._sec

    class _FakeSub:
        def unregister(self):
            pass

    class _FakeTfBuffer:
        def lookup_transform(self, target_frame, source_frame, stamp_obj, timeout):
            if stamp_obj.to_sec() > 0.0:
                raise RuntimeError("extrapolation_error")
            raise AssertionError("real mode must not fall back to Time(0)")

    monkeypatch.setitem(sys.modules, "rospy", SimpleNamespace(
        core=SimpleNamespace(is_initialized=lambda: True),
        Subscriber=lambda t, _cls, cb, **_kw: subscribers.setdefault(t, cb) and _FakeSub(),
        Time=_FakeTime,
        Duration=lambda sec: _FakeTime(sec),
    ))
    monkeypatch.setitem(sys.modules, "sensor_msgs.msg", SimpleNamespace(Image=object, CameraInfo=object))
    monkeypatch.setitem(sys.modules, "tf2_ros", SimpleNamespace(
        Buffer=lambda: _FakeTfBuffer(),
        TransformListener=lambda buf: object(),
    ))

    samples = []
    source.start(samples.append)
    subscribers["/camera/image_raw"](SimpleNamespace(
        encoding="rgb8", width=4, height=4, step=12,
        data=bytes([90] * (4 * 4 * 3)),
        header=SimpleNamespace(frame_id="cam_opt", stamp=_FakeTime(10.0)),
    ))
    assert len(samples) == 1
    assert samples[0].camera_to_map is None
    assert samples[0].tf_error == "missing_camera_transform"
    source.stop()
