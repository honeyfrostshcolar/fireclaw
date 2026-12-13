"""Tests for P2.1 two-stage on-demand keyframe visual re-inspection."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")


def _load_keyframe_inspector():
    path = PLUGIN / "plugin/keyframe_inspector.py"
    spec = importlib.util.spec_from_file_location("fireclaw_test_kf_inspector", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_resolve_safe_archive_image_rejects_traversal_symlink_and_sha_mismatch(tmp_path: Path) -> None:
    ki = _load_keyframe_inspector()
    archive = tmp_path / "vision-evidence"
    archive.mkdir()
    jpeg = b"\xff\xd8\xff\xe0TESTJPEG"
    digest = hashlib.sha256(jpeg).hexdigest()
    good = archive / f"{digest}.jpg"
    good.write_bytes(jpeg)

    assert ki.resolve_safe_archive_image(archive, good.name, expected_sha256=digest, max_bytes=1024) == jpeg

    with pytest.raises(ValueError, match="unsafe_evidence_path"):
        ki.resolve_safe_archive_image(archive, "../secret.jpg", expected_sha256=None, max_bytes=1024)
    with pytest.raises(ValueError, match="evidence_integrity_error"):
        ki.resolve_safe_archive_image(archive, good.name, expected_sha256="0" * 64, max_bytes=1024)

    link = archive / ("a" * 64 + ".jpg")
    link.symlink_to(good)
    with pytest.raises(ValueError, match="unsafe_evidence_path"):
        ki.resolve_safe_archive_image(archive, link.name, expected_sha256=None, max_bytes=1024)


def test_parse_keyframe_inspection_rejects_coordinates_and_caps_confidence() -> None:
    ki = _load_keyframe_inspector()
    with pytest.raises(ValueError, match="inspection_forbids_coordinates"):
        ki.parse_keyframe_inspection_response(
            json.dumps({
                "answer": "罐体在 map (2.0, 1.0)",
                "confidence": 0.95,
                "sufficient_evidence": True,
                "cited_relative_paths": ["abc.jpg"],
                "observed_details": {"x": "2.0"},
            }),
            allowed_paths={"abc.jpg"},
        )
    parsed = ki.parse_keyframe_inspection_response(
        json.dumps({
            "answer": "绿色标签写有 CO2 灭火器",
            "confidence": 0.99,
            "sufficient_evidence": True,
            "cited_relative_paths": ["abc.jpg"],
            "observed_details": {"label_text": "CO2"},
        }),
        allowed_paths={"abc.jpg"},
    )
    assert parsed["confidence"] == 0.7
    assert parsed["observed_details"]["label_text"] == "CO2"


def test_gateway_e2e_stage2_keyframe_inspection_shares_budget_and_records_provenance(
    tmp_path: Path,
) -> None:
    manifest = json.loads((PLUGIN / "fireclaw.plugin.json").read_text(encoding="utf-8"))
    assert "keyframe_reinspection_enabled" in manifest["config_schema"]["properties"]
    assert "max_reinspection_frames" in manifest["config_schema"]["properties"]

    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True, "keyframe_reinspection_enabled": True}},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))
    evidence_dir = tmp_path / "vision-evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    jpeg = b"\xff\xd8\xff\xe0HAZMAT"
    digest = hashlib.sha256(jpeg).hexdigest()
    (evidence_dir / f"{digest}.jpg").write_bytes(jpeg)

    obs_id = gateway.robot_memory_recorder.record_visual_observation(
        mission_id="m-p2",
        robot_id="robot-1",
        subtask_id="t-p2",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T10:00:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "unknown",
            "trigger": "scene_change",
            "summary": "走廊旁有一个红色储罐。",
            "image": {"sha256": digest, "relative_path": f"{digest}.jpg", "width": 64, "height": 48},
            "entities": [{"name": "危险品罐", "entity_kind": "hazardous_material", "confidence": 0.6}],
        },
    )
    assert obs_id is not None
    entity = gateway.entity_memory.list_entities(mission_id="m-p2")[0]

    vlm_calls = 0

    def fake_vlm(messages: Any, timeout: float) -> str:
        nonlocal vlm_calls
        vlm_calls += 1
        return json.dumps({
            "answer": "罐体标签清晰显示‘压缩氩气’，阀门关闭。",
            "confidence": 0.92,
            "sufficient_evidence": True,
            "cited_relative_paths": [f"{digest}.jpg"],
            "observed_details": {"placard": "压缩氩气", "valve_state": "closed"},
        }, ensure_ascii=False)

    host = replace(gateway._extension_services()[HOST], model="vision-test", complete=fake_vlm)
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={
            PLUGIN_ID: {
                "enabled": True,
                "keyframe_reinspection_enabled": True,
                "max_requests_per_minute": 1,
                "max_reinspection_frames": 3,
            }
        },
        services={
            HOST: host,
            "adapter": "ros1",
            "fireclaw.robot-observation.scope": {"mission_id": "m-p2", "task_id": "t-p2", "session_id": "s-p2"},
        },
    )
    assert report.ok
    tool = registry.get("tool", "inspect_entity_keyframe").value
    assert tool.effect == "read"

    res1 = tool.handler({
        "entity_id": entity.entity_id,
        "question": "罐体上的标签文字和阀门状态是什么？",
        "limit": 1,
    })
    assert res1["status"] == "inspected"
    assert res1["authority"] == "advisory"
    assert res1["advisory_only"] is True
    assert res1["confidence"] == 0.7
    assert res1["observed_details"]["placard"] == "压缩氩气"
    assert obs_id in res1["evidence_event_ids"]
    assert res1["event_id"] is not None

    inspection_event = next(
        (e for e in gateway.embodied_memory.list_events(mission_id="m-p2") if e.event_id == res1["event_id"]),
        None,
    )
    assert inspection_event is not None
    assert inspection_event.event_type == "observation"
    assert inspection_event.provenance is not None
    assert inspection_event.provenance.evidence_kind == "cognitive_artifact"
    assert obs_id in inspection_event.derived_from

    # Shared minute budget (=1) blocks second call cleanly without extra VLM call
    res2 = tool.handler({
        "entity_id": entity.entity_id,
        "question": "再次检查",
        "limit": 1,
    })
    assert res2["status"] == "skipped"
    assert vlm_calls == 1
