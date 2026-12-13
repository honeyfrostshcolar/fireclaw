"""Tests for P1.1 entity-linked keyframe metadata, SQLite cache round-trip, and tool queries."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
)
from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.entity_tools import EntityMemoryTools
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
)
from fireclaw_core.memory.robot_memory import RobotMemoryRecorder
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_plugin_sdk import ObservationHost


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"


def _build_memory_stack(tmp_path: Path):
    store = EmbodiedMemoryStore(
        tmp_path / "embodied.jsonl",
        index_path=tmp_path / "embodied.sqlite3",
    )
    entity_memory = EntityMemoryService(
        store=store,
        resolver_producer=EmbodiedMemoryProducer(
            store, producer_type="entity_resolver", producer_id="r1:resolver"
        ),
        runtime_mode="simulation",
    )
    pipeline = EntityExtractionPipeline(
        store=store, entity_memory=entity_memory, runtime_mode="simulation"
    )
    recorder = RobotMemoryRecorder(
        robot_producer=EmbodiedMemoryProducer(
            store, producer_type="robot_adapter", producer_id="r1:robot"
        ),
        sensor_producer=EmbodiedMemoryProducer(
            store, producer_type="sensor_adapter", producer_id="r1:sensor"
        ),
        runtime_mode="simulation",
        entity_extraction_pipeline=pipeline,
        perception_producer=EmbodiedMemoryProducer(
            store, producer_type="perception", producer_id="r1:perception"
        ),
    )
    return store, entity_memory, recorder


def test_entity_projects_compact_keyframes_and_roundtrips_sqlite_cache(tmp_path):
    store, entity_memory, recorder = _build_memory_stack(tmp_path)

    obs1 = recorder.record_visual_observation(
        mission_id="m-kf",
        robot_id="robot-1",
        subtask_id="t-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T08:00:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "unknown",
            "trigger": "task_start",
            "summary": "走廊入口处可见灭火器。",
            "camera_pose": {"frame_id": "map", "x": 0.5, "y": 1.0, "z": 0.2, "uncertainty_radius_m": 0.05},
            "image": {
                "sha256": "aaa111",
                "relative_path": "aaa111.jpg",
                "width": 640,
                "height": 480,
            },
            "entities": [
                {
                    "name": "灭火器",
                    "entity_kind": "equipment",
                    "confidence": 0.7,
                    "source_track_namespace": "rgb-vlm",
                    "source_track_id": "trk-1",
                    "attributes": {
                        "image_bbox_normalized": [0.2, 0.3, 0.5, 0.8],
                        "position_status": "unknown",
                    },
                }
            ],
        },
    )
    obs2 = recorder.record_visual_observation(
        mission_id="m-kf",
        robot_id="robot-1",
        subtask_id="t-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T08:00:15+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "unknown",
            "trigger": "action_boundary",
            "action_context": {
                "skill_name": "navigate_to_point",
                "operation_id": "op-1",
                "phase": "post",
                "status": "succeeded",
            },
            "keyframe": {"trigger": "interaction_post"},
            "summary": "靠近后再次看到灭火器且通道畅通。",
            "image": {
                "sha256": "bbb222",
                "relative_path": "bbb222.jpg",
                "width": 640,
                "height": 480,
            },
            "entities": [
                {
                    "name": "灭火器",
                    "entity_kind": "equipment",
                    "confidence": 0.7,
                    "source_track_namespace": "rgb-vlm",
                    "source_track_id": "trk-1",
                    "attributes": {
                        "image_bbox_normalized": [0.3, 0.25, 0.6, 0.85],
                        "position_status": "unknown",
                    },
                }
            ],
        },
    )
    assert obs1 and obs2

    entities = entity_memory.list_entities(mission_id="m-kf")
    assert len(entities) == 1
    entity = entities[0]
    assert len(entity.keyframes) == 2
    assert entity.keyframes[0]["image_sha256"] == "aaa111"
    assert entity.keyframes[0]["trigger"] == "task_start"
    assert entity.keyframes[0]["camera_pose"]["x"] == 0.5
    assert entity.keyframes[0]["bbox_normalized"] == [0.2, 0.3, 0.5, 0.8]
    assert entity.keyframes[1]["image_sha256"] == "bbb222"
    assert entity.keyframes[1]["trigger"] == "interaction_post"
    assert entity.keyframes[1]["action"]["skill_name"] == "navigate_to_point"
    assert "data:image" not in json.dumps(entity.keyframes, ensure_ascii=False)

    # Fresh EntityMemoryService reads projected SQLite cache
    fresh_service = EntityMemoryService(
        store=store,
        resolver_producer=EmbodiedMemoryProducer(
            store, producer_type="entity_resolver", producer_id="r1:resolver-2"
        ),
        runtime_mode="simulation",
    )
    cached = fresh_service.get_entity(mission_id="m-kf", entity_id=entity.entity_id)
    assert cached is not None
    assert cached.keyframes == entity.keyframes

    # Tool and facade queries filter cleanly
    tools = EntityMemoryTools(fresh_service)
    assert "get_entity_keyframes" in {t["function"]["name"] for t in tools.tool_schemas()}
    tool_res = tools.execute(
        "get_entity_keyframes",
        {"entity_id": entity.entity_id, "trigger": "interaction_post", "limit": 5},
        mission_id="m-kf",
    )
    assert tool_res["advisory_only"] is True
    assert tool_res["count"] == 1
    assert tool_res["keyframes"][0]["image_sha256"] == "bbb222"

    facade = MissionMemoryFacade(store=store, entity_memory=fresh_service, runtime_mode="simulation")
    facade_res = facade.get_entity_keyframes(
        MemoryAccessContext(
            mission_id="m-kf",
            runtime_mode="simulation",
            requester_id="operator",
            scopes=frozenset({"state.read"}),
        ),
        entity_id=entity.entity_id,
    )
    assert facade_res["count"] == 2
    assert facade_res["safety"]["can_authorize_action"] is False


def test_visual_service_tracks_action_context_and_keeps_interaction_frames(tmp_path):
    pytest.importorskip("PIL.Image", reason="optional perception extra")

    class FakeClock:
        def __init__(self):
            self.now = 100.0
        def __call__(self):
            return self.now

    class FakeSource:
        last_error = None
        def start(self, consumer):
            self.consumer = consumer
        def stop(self):
            pass

    records = []
    scene = {
        "summary": "门前有箱子。",
        "entities": [
            {"name": "箱子", "entity_kind": "obstacle", "confidence": 0.8, "description": "静态箱子", "bbox": [0.1, 0.2, 0.4, 0.6]}
        ],
    }
    host = ObservationHost(
        "robot-1",
        "vision-test",
        tmp_path / "images",
        lambda m, t: json.dumps(scene, ensure_ascii=False),
        lambda scope, payload, ts: records.append((dict(scope), payload, ts)) or f"evt-{len(records)}",
    )
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True}},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok
    service = registry.get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()

    frames_mod = importlib.import_module(sys.modules[type(service).__module__].__package__ + ".frames")

    def push_frame(stamp: float):
        msg = SimpleNamespace(
            encoding="rgb8", width=16, height=16, step=48,
            data=bytes([90] * (16 * 16 * 3)),
            header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: stamp)),
        )
        service.offer_frame(frames_mod.encode_rgb_message(msg, received_at=clock(), max_bytes=service.policy.max_image_bytes))

    scope = {"mission_id": "m-act", "task_id": "t-1", "session_id": "s-1"}
    service.on_robot_event({"type": "observation.task_started", "task_id": "t-1", "payload": scope})
    push_frame(1.0)
    assert service.tick()["status"] == "observed"

    # Skill starts -> snapshots pre_frame; skill finishes -> identical pixels still observed as interaction_post
    clock.now += 11.0
    push_frame(12.0)
    service.on_robot_event({
        "type": "skill.started",
        "task_id": "t-1",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-99", "inputs": {"x": 1.0, "y": 0.0}},
    })
    assert ("t-1", "op-99") in service._pre_frames
    clock.now += 1.0
    service.on_robot_event({
        "type": "skill.succeeded",
        "task_id": "t-1",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-99", "status": "succeeded"},
    })
    push_frame(13.0)
    res = service.tick()
    assert res["status"] == "observed"
    post_payload = records[-1][1]
    assert post_payload["trigger"] == "action_boundary"
    assert post_payload["action_context"]["skill_name"] == "navigate_to_point"
    assert post_payload["action_context"]["phase"] == "post"
    assert post_payload["keyframe"]["trigger"] == "interaction_post"
