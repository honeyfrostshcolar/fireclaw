"""Tests for P1.2 dual-channel Learning-from-Doing interaction analyzer & entity updates."""

from __future__ import annotations

from dataclasses import replace
import importlib
import importlib.util
import json
from pathlib import Path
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


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")


def _load_ia_module():
    path = PLUGIN / "plugin/interaction_analyzer.py"
    spec = importlib.util.spec_from_file_location("fireclaw_test_interaction_analyzer", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_deterministic_channel_separates_environment_constraint_from_execution_failure():
    ia = _load_ia_module()
    target = {"entity_id": "ent-door", "name": "防火门", "entity_kind": "exit"}

    blocked = ia.analyze_interaction(
        ia.InteractionAnalysisInput(
            mission_id="m-ia",
            task_id="t-1",
            robot_id="robot-1",
            skill_name="navigate_to_point",
            operation_id="op-1",
            execution_status="failed",
            inputs={"frame_id": "map", "x": 2.0, "y": 1.0, "yaw": 0.0},
            error="path blocked by rubble",
            failure_category="target_unreachable",
            pre_frame=None,
            post_frame=None,
            target_entity=target,
            observed_at="2026-12-09T08:10:00+00:00",
        )
    )
    assert blocked.outcome_attribution == "environment_constraint"
    assert blocked.analysis_source == "deterministic_rule"
    assert blocked.retry_recommended is False
    assert blocked.properties_updates["accessible"]["value"] is False
    assert blocked.properties_updates["blocked"]["value"] is True

    transient = ia.analyze_interaction(
        ia.InteractionAnalysisInput(
            mission_id="m-ia",
            task_id="t-1",
            robot_id="robot-1",
            skill_name="navigate_to_point",
            operation_id="op-2",
            execution_status="failed",
            inputs={"frame_id": "map", "x": 2.0, "y": 1.0, "yaw": 0.0},
            error="action server timed out",
            failure_category="timeout",
            pre_frame=None,
            post_frame=None,
            target_entity=target,
            observed_at="2026-12-09T08:10:10+00:00",
        )
    )
    assert transient.outcome_attribution == "execution_failure"
    assert transient.analysis_source == "deterministic_rule"
    assert transient.retry_recommended is True
    assert "blocked" not in transient.properties_updates

    ok = ia.analyze_interaction(
        ia.InteractionAnalysisInput(
            mission_id="m-ia",
            task_id="t-1",
            robot_id="robot-1",
            skill_name="navigate_to_point",
            operation_id="op-3",
            execution_status="succeeded",
            inputs={"frame_id": "map", "x": 2.0, "y": 1.0, "yaw": 0.0},
            error=None,
            failure_category=None,
            pre_frame=None,
            post_frame=None,
            target_entity=target,
            observed_at="2026-12-09T08:10:20+00:00",
        )
    )
    assert ok.outcome_attribution == "succeeded"
    assert ok.retry_recommended is False
    assert ok.properties_updates["accessible"]["value"] is True
    assert ok.properties_updates["blocked"]["value"] is False


def test_vlm_pre_post_channel_analyzes_frames_caps_confidence_and_falls_back_on_error(tmp_path):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    ia = _load_ia_module()
    from PIL import Image
    from io import BytesIO
    buf = BytesIO()
    Image.new("RGB", (16, 16), (80, 20, 20)).save(buf, format="JPEG")
    jpeg = buf.getvalue()
    pre = SimpleNamespace(jpeg=jpeg, observed_at="2026-12-09T08:11:00+00:00", frame_id="cam", sensor_stamp=1.0)
    post = SimpleNamespace(jpeg=jpeg, observed_at="2026-12-09T08:11:05+00:00", frame_id="cam", sensor_stamp=6.0)

    def good_vlm(messages, max_tokens):
        assert len(messages) == 2
        assert max_tokens <= 2048
        return json.dumps({
            "outcome_attribution": "environment_constraint",
            "summary": "机器人在门前停滞，前后图像显示防火门把手未动且处于锁闭状态。",
            "failure_reason": "fire door appears locked",
            "retry_recommended": False,
            "properties_updates": {
                "locked": {"value": True, "confidence": 0.95, "reasoning": "Door latch held rigid."},
                "openable": {"value": False, "confidence": 0.9, "reasoning": "Did not swing open."},
            },
        }, ensure_ascii=False)

    matched = ia.select_target_entity(
        inputs={"frame_id": "map", "x": 2.0, "y": 1.0},
        entities=[
            {"entity_id": "e-far", "canonical_name": "消火栓", "entity_kind": "equipment", "status": "candidate",
             "current_pose": {"frame_id": "map", "x": 8.0, "y": 8.0, "uncertainty_radius_m": 0.2}},
            {"entity_id": "e-door", "canonical_name": "防火门", "entity_kind": "exit", "status": "candidate",
             "current_pose": {"frame_id": "map", "x": 2.3, "y": 1.2, "uncertainty_radius_m": 0.4}},
        ],
    )
    assert matched is not None and matched["entity_id"] == "e-door"

    res = ia.analyze_interaction(
        ia.InteractionAnalysisInput(
            mission_id="m-ia",
            task_id="t-1",
            robot_id="robot-1",
            skill_name="navigate_to_point",
            operation_id="op-1",
            execution_status="failed",
            inputs={"frame_id": "map", "x": 2.0, "y": 1.0},
            error="stalled",
            failure_category="target_unreachable",
            pre_frame=pre,
            post_frame=post,
            target_entity=matched,
            observed_at="2026-12-09T08:11:05+00:00",
        ),
        vlm_complete=good_vlm,
    )
    assert res.analysis_source == "vlm_pre_post"
    assert res.outcome_attribution == "environment_constraint"
    assert res.properties_updates["locked"]["value"] is True
    assert res.properties_updates["locked"]["confidence"] == 0.7
    assert res.properties_updates["openable"]["value"] is False
    assert res.target_entity_id == "e-door"

    # Malformed or coordinate-smuggling VLM output falls back cleanly to deterministic rule
    def unsafe_vlm(messages, max_tokens):
        return json.dumps({
            "outcome_attribution": "execution_failure",
            "summary": "bad",
            "retry_recommended": True,
            "properties_updates": {"pose": {"value": [1, 2, 3], "confidence": 0.9, "reasoning": "illegal"}},
        })

    fallback = ia.analyze_interaction(
        ia.InteractionAnalysisInput(
            mission_id="m-ia",
            task_id="t-1",
            robot_id="robot-1",
            skill_name="navigate_to_point",
            operation_id="op-1",
            execution_status="failed",
            inputs={"frame_id": "map", "x": 2.0, "y": 1.0},
            error="stalled",
            failure_category="target_unreachable",
            pre_frame=pre,
            post_frame=post,
            target_entity=matched,
            observed_at="2026-12-09T08:11:06+00:00",
        ),
        vlm_complete=unsafe_vlm,
    )
    assert fallback.analysis_source == "deterministic_rule"
    assert fallback.outcome_attribution == "environment_constraint"
    assert fallback.properties_updates["blocked"]["value"] is True


def test_gateway_e2e_interaction_update_overwrites_stale_properties_and_records_task_history(tmp_path):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True, "depth_grounding_enabled": True, "interaction_analysis_enabled": True}},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))
    # Seed a positioned FireClawEntity ("防火门") at map (2.2, 1.0)
    obs_id = gateway.robot_memory_recorder.record_visual_observation(
        mission_id="m-int",
        robot_id="robot-1",
        subtask_id="t-int",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T08:00:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": "走廊尽头可见防火门。",
            "image": {"sha256": "seedimg", "relative_path": "seedimg.jpg", "width": 20, "height": 20},
            "entities": [
                {
                    "name": "防火门",
                    "entity_kind": "exit",
                    "confidence": 0.7,
                    "pose": {"frame_id": "map", "x": 2.2, "y": 1.0, "z": 0.5, "uncertainty_radius_m": 0.2},
                    "attributes": {"grounding": "aligned_depth_median", "position_status": "grounded", "authority": "advisory"},
                }
            ],
        },
    )
    assert obs_id is not None
    seeded = gateway.entity_memory.list_entities(mission_id="m-int")[0]

    vlm_responses = iter([
        json.dumps({
            "outcome_attribution": "environment_constraint",
            "summary": "门被锁闭且前方受阻。",
            "failure_reason": "locked door",
            "retry_recommended": False,
            "properties_updates": {
                "locked": {"value": True, "confidence": 0.9, "reasoning": "Door failed to open."},
                "blocked": {"value": True, "confidence": 0.9, "reasoning": "Route blocked."},
                "accessible": {"value": False, "confidence": 0.9, "reasoning": "Cannot enter."},
            },
        }, ensure_ascii=False),
        json.dumps({
            "outcome_attribution": "succeeded",
            "summary": "防火门已解锁并打开。",
            "retry_recommended": False,
            "properties_updates": {
                "locked": {"value": False, "confidence": 0.9, "reasoning": "Door unlocked and open."},
                "blocked": {"value": False, "confidence": 0.9, "reasoning": "Passage clear."},
                "accessible": {"value": True, "confidence": 0.9, "reasoning": "Robot passed through."},
            },
        }, ensure_ascii=False),
    ])
    host = replace(
        gateway._extension_services()[HOST],
        model="vision-test",
        complete=lambda m, t: next(vlm_responses),
    )
    assert host.record_interaction is not None and host.list_active_entities is not None

    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry, (PLUGIN,), mode="simulation", role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True, "interaction_analysis_enabled": True}},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok
    service = registry.get("service", SERVICE).value

    class FakeClock:
        def __init__(self):
            self.now = 100.0
        def __call__(self):
            return self.now

    class FakeSource:
        last_error = None
        def start(self, consumer): pass
        def stop(self): pass

    service.clock = clock = FakeClock()
    service.source = FakeSource()
    frames_mod = importlib.import_module(sys.modules[type(service).__module__].__package__ + ".frames")

    def push_rgb(stamp: float, val: int):
        msg = SimpleNamespace(
            encoding="rgb8", width=16, height=16, step=48,
            data=bytes([val] * (16 * 16 * 3)),
            header=SimpleNamespace(frame_id="cam", stamp=SimpleNamespace(to_sec=lambda: stamp)),
        )
        service.offer_frame(frames_mod.encode_rgb_message(msg, received_at=clock(), max_bytes=service.policy.max_image_bytes))

    scope = {"mission_id": "m-int", "task_id": "t-int", "session_id": "s-int"}
    service.on_robot_event({"type": "observation.task_started", "task_id": "t-int", "payload": scope})
    push_rgb(1.0, 50)
    service.on_robot_event({
        "type": "skill.started", "task_id": "t-int",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-1", "inputs": {"frame_id": "map", "x": 2.0, "y": 1.0}},
    })
    clock.now += 2.0
    push_rgb(3.0, 60)
    service.on_robot_event({
        "type": "skill.failed", "task_id": "t-int",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-1", "status": "failed",
                    "error": "route blocked", "failure_category": "target_unreachable"},
    })
    processed = service.process_pending_interactions()
    assert len(processed) == 1
    assert processed[0]["outcome_attribution"] == "environment_constraint"

    entity = gateway.entity_memory.get_entity(mission_id="m-int", entity_id=seeded.entity_id)
    assert entity is not None
    assert entity.properties["locked"]["value"] is True
    assert entity.properties["locked"]["confidence"] == 0.7
    assert entity.properties["blocked"]["value"] is True
    assert entity.properties["accessible"]["value"] is False
    assert len(entity.task_history) == 1
    assert entity.task_history[0]["outcome_attribution"] == "environment_constraint"

    # Second interaction succeeds -> overwrites stale locked/blocked properties!
    clock.now += 15.0
    push_rgb(18.0, 120)
    service.on_robot_event({
        "type": "skill.started", "task_id": "t-int",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-2", "inputs": {"frame_id": "map", "x": 2.0, "y": 1.0}},
    })
    clock.now += 2.0
    push_rgb(20.0, 180)
    service.on_robot_event({
        "type": "skill.succeeded", "task_id": "t-int",
        "payload": {"skill_name": "navigate_to_point", "operation_id": "op-2", "status": "succeeded"},
    })
    processed2 = service.process_pending_interactions()
    assert len(processed2) == 1 and processed2[0]["outcome_attribution"] == "succeeded"

    updated = gateway.entity_memory.get_entity(mission_id="m-int", entity_id=seeded.entity_id)
    assert updated is not None
    assert updated.properties["locked"]["value"] is False
    assert updated.properties["blocked"]["value"] is False
    assert updated.properties["accessible"]["value"] is True
    assert len(updated.task_history) == 2

    # Shared-world facade surfaces updated properties safely with advisory lock
    facade = MissionMemoryFacade(store=gateway.embodied_memory, entity_memory=gateway.entity_memory, runtime_mode="simulation")
    recalled = facade.query_world_entities(
        MemoryAccessContext(mission_id="m-other", runtime_mode="simulation", requester_id="op", scopes=frozenset({"state.read"})),
        name="防火门",
        max_chars=16000,
    )
    assert recalled["entities"][0]["properties"]["locked"]["value"] is False
    assert recalled["entities"][0]["can_authorize_action"] is False

    # Gateway security rejects unallowed property keys or non-advisory authority
    with pytest.raises(ValueError):
        gateway._record_plugin_interaction(
            scope,
            {"authority": "authoritative", "outcome_attribution": "succeeded", "summary": "bad"},
            "2026-12-09T08:12:00+00:00",
        )
