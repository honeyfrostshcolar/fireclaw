"""Offline RGB -> VLM -> entity-memory checks. Never start ROS or a listener."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import httpx
import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.reconciliation import EmbodiedMemoryReconciler
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_plugin_sdk import GatewayServiceSpec, ObservationHost


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
SCOPE = {"mission_id": "mission-A", "task_id": "task-1", "session_id": "session-1"}
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")
SCENE = {"summary": "画面中有一个红色箱子。", "entities": [
    {"name": "红色箱子", "entity_kind": "equipment", "confidence": 0.95,
     "description": "可见红色长方形容器，具体用途不确定。", "bbox": [0.1, 0.2, 0.5, 0.8]},
]}


class FakeClock:
    def __init__(self):
        self.now = 100.0
    def __call__(self):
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


def _load(host, *, mode="simulation", role="robot_agent", extra=None, config=None):
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry, (PLUGIN,), mode=mode, role=role,
        plugin_configs={PLUGIN_ID: {"enabled": True, **(config or {})}},
        services={HOST: host, "adapter": "ros1", **(extra or {})},
    )
    assert report.ok, report.to_dict()
    return registry


def _service(tmp_path, **config):
    calls, records = [], []
    def complete(messages, tokens):
        calls.append((messages, tokens))
        return json.dumps(SCENE, ensure_ascii=False)
    def record(scope, payload, observed_at):
        records.append((dict(scope), payload, observed_at))
        return f"event-{len(records)}"
    host = ObservationHost("robot-1", "vision-test", tmp_path / "images", complete, record)
    registry = _load(host, config=config)
    service = registry.get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    return service, clock, calls, records, registry


def _event(service, kind="observation.task_started", scope=SCOPE):
    service.on_robot_event({"type": kind, "task_id": scope["task_id"], "payload": dict(scope)})


def _frame(service, clock, *, value=20, age=0):
    pytest.importorskip("PIL.Image", reason="optional perception extra")
    module = sys.modules[type(service).__module__]
    # Real RGB encoding, not a Gazebo screenshot or ground-truth object list.
    frames = importlib.import_module(module.__package__ + ".frames")
    message = SimpleNamespace(
        encoding="rgb8", width=32, height=24, step=32 * 3,
        data=bytes([value] * (32 * 24 * 3)),
        header=SimpleNamespace(frame_id="test-camera", stamp=SimpleNamespace(to_sec=lambda: 12.5)),
    )
    frame = frames.encode_rgb_message(message, received_at=clock() - age,
                                      max_bytes=service.policy.max_image_bytes)
    service.offer_frame(frame)
    return frame


def test_registration_is_inert_and_mission_real_modes_have_no_camera_or_tools(tmp_path):
    service, _, calls, records, registry = _service(tmp_path)
    assert service.source.started == 0 and service._thread is None
    assert not calls and not records and not (tmp_path / "images").exists()
    assert isinstance(registry.get("service", "fireclaw.perception.rgb-vlm.lifecycle").value, GatewayServiceSpec)
    other = _load(service.host, mode="real", role="robot_agent")
    assert not other.contributions("tool") and not other.contributions("service")
    assert not other.contributions("physical_capability")
    mission = _load(service.host, mode="simulation", role="mission_agent")
    assert not mission.contributions("tool") and not mission.contributions("physical_capability")
    assert [item.contribution_id for item in mission.contributions("service")] == ["fireclaw.task-type.visual_observation"]
    mismatched = _load(replace(service.host, runtime_mode="real"))
    assert not mismatched.contributions("service")
    assert not mismatched.contributions("physical_capability")
    real_host = replace(service.host, runtime_mode="real")
    real_enabled = _load(real_host, mode="real", role="robot_agent", config={"real_observation_enabled": True})
    assert [item.contribution_id for item in real_enabled.contributions("physical_capability")] == ["capture_scene"]
    assert {item.contribution_id for item in real_enabled.contributions("tool")} >= {
        "observe_scene", "get_scene_observation_status",
    }


def test_explicit_capture_waits_for_new_frame_and_keeps_scoped_evidence(tmp_path):
    import threading
    import time
    service, clock, calls, records, _ = _service(tmp_path)
    _event(service);_frame(service,clock)
    clock.now += 1
    def fresh():
        time.sleep(.15)
        clock.now += 1
        _frame(service,clock,value=80)
    worker=threading.Thread(target=fresh);worker.start()
    try:
        result=service.capture(SCOPE,wait_timeout_seconds=31)
    finally:
        worker.join()
    assert result["status"]=="observed" and len(calls)==1
    assert result["event_id"] and result["image_sha256"]
    assert records[0][0]["task_id"]==SCOPE["task_id"]
    assert service._latest.received_at==clock.now


def test_explicit_capture_does_not_bypass_cancellation_backoff_or_deadline(tmp_path):
    service, clock, calls, *_ = _service(tmp_path)
    _event(service);_frame(service,clock)
    assert service.capture(SCOPE,cancellation_requested=lambda:True)["status"]=="cancelled"
    service._backoff_until=clock.now+30
    assert service.capture(SCOPE,wait_timeout_seconds=.01)["reason"]=="capture_deadline"
    service._backoff_until=0
    assert service.capture(SCOPE,wait_timeout_seconds=.01)["reason"]=="capture_deadline"
    assert not calls


def test_explicit_capture_waits_for_existing_backoff_instead_of_clearing_it(tmp_path):
    import threading
    import time
    service,clock,calls,_,_=_service(tmp_path)
    _event(service);_frame(service,clock)
    service._backoff_until=clock.now+30
    def elapsed():
        time.sleep(.15)
        assert not calls
        clock.now+=31
        _frame(service,clock)
    worker=threading.Thread(target=elapsed);worker.start()
    try:
        assert service.capture(SCOPE,wait_timeout_seconds=31)["status"]=="observed"
    finally:
        worker.join()
    assert len(calls)==1


def test_visual_task_contract_and_executable_tool_are_plugin_owned(tmp_path):
    from fireclaw_core.plugin.task_types import task_type_registry_from_host
    from fireclaw_core.execution.skill_plugin import PhysicalSkillCatalog
    _,_,_,_,host=_service(tmp_path)
    contract=task_type_registry_from_host(host).require("visual_observation")
    assert contract.allowed_capabilities==("rgb_observation",)
    assert contract.success_skills==("capture_scene",)
    assert contract.reference_pose_parameter=="observation_pose"
    tool=PhysicalSkillCatalog(host).get("capture_scene")
    assert tool and tool.resource_locks==("rgb_camera",)
    assert tool.allow_real_robot and tool.required_sensors==("rgb_camera",)
    assert tool.metadata["deployment_modes"]==["simulation", "real"]


def test_capture_task_reuses_grounded_location_without_an_object_pose(tmp_path):
    from fireclaw_core.plugin.task_types import task_type_registry_from_host
    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
    from fireclaw_core.mission.plan_artifact import validate_plan_2d, validate_plan_target_binding
    _,_,_,_,host=_service(tmp_path)
    registry=task_type_registry_from_host(host)
    pose={"x":2.,"y":1.,"yaw":0.}
    target={"frame_id":"map","parameters":{"source":"current_camera","observation_pose":{"frame_id":"map",**pose}}}
    plan=MissionPlan("patrol","Go to (2, 1), yaw=0 then capture the current scene",[
        MissionSubtask(robot_id="a",command="Go",floor=None,task_type="navigation",capability_required="navigation",target={"frame_id":"map","pose":pose}),
        MissionSubtask(robot_id="a",command="Capture",floor=None,task_type="visual_observation",capability_required="rgb_observation",target=target,execution_group=1)])
    assert not validate_plan_2d(plan,task_type_registry=registry)
    assert not validate_plan_target_binding(plan,task_type_registry=registry)
    assert "pose" not in target
    target["parameters"]["observation_pose"]["x"]=9.
    assert validate_plan_target_binding(plan,task_type_registry=registry)


def test_idle_stale_and_ambiguous_scope_never_upload(tmp_path):
    service, clock, calls, *_ = _service(tmp_path)
    _frame(service, clock)
    assert service.tick()["reason"] == "idle_or_ambiguous_task_scope"
    _event(service)
    assert service.tick({"mission_id": "wrong", "task_id": "task-1"})["reason"] == "no_active_task_scope"
    clock.now += 5
    assert service.tick()["reason"] == "no_fresh_rgb_frame"
    _frame(service, clock)
    _event(service, scope={**SCOPE, "task_id": "task-2"})
    assert service.tick()["reason"] == "idle_or_ambiguous_task_scope"
    assert not calls


def test_observation_uses_multimodal_message_persists_hash_and_never_adds_object_pose(tmp_path):
    service, clock, calls, records, _ = _service(tmp_path)
    _event(service)
    frame = _frame(service, clock)
    result = service.tick()
    assert result["status"] == "observed"
    assert calls[0][1] == 4096
    parts = calls[0][0][1]["content"]
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    scope, payload, timestamp = records[0]
    assert scope["mission_id"] == "mission-A" and scope["session_id"] == "session-1"
    assert timestamp == frame.observed_at
    assert payload["image"]["sha256"] == hashlib.sha256(frame.jpeg).hexdigest()
    assert (tmp_path / "images" / payload["image"]["relative_path"]).read_bytes() == frame.jpeg
    assert payload["image"]["ros_stamp_seconds"] == 12.5
    assert "data:image" not in json.dumps(payload)
    assert "pose" not in payload and "pose" not in payload["entities"][0]
    assert payload["entities"][0]["confidence"] == 0.7
    assert payload["entities"][0]["attributes"]["position_status"] == "unknown"
    assert not payload["entities"][0]["attributes"]["confidence_calibrated"]
    assert len(list((tmp_path / "images").iterdir())) == 1


def test_changes_heartbeat_and_all_forced_triggers_share_limits(tmp_path):
    service, clock, calls, *_ = _service(tmp_path)
    _event(service)
    _frame(service, clock)
    assert service.tick()["status"] == "observed"
    clock.now += 2
    _frame(service, clock, value=220)
    assert service.tick(SCOPE)["reason"] == "minimum_interval"
    clock.now = 110
    _frame(service, clock, value=220)
    assert service.tick()["status"] == "observed"
    clock.now = 120
    _frame(service, clock, value=220)
    assert service.tick()["reason"] == "scene_unchanged"
    clock.now = 140
    _frame(service, clock, value=220)
    assert service.tick()["status"] == "observed"
    assert len(calls) == 3


def test_boundary_waits_for_new_frame_and_new_task_is_not_blocked_by_finished_task(tmp_path):
    service, clock, calls, records, _ = _service(tmp_path)
    _event(service)
    _frame(service, clock)
    service.tick()
    clock.now = 111
    _event(service, "skill.succeeded")
    assert service.tick()["reason"] == "no_fresh_rgb_frame"
    _frame(service, clock)
    clock.now += 1
    _event(service, "observation.task_finished")
    assert service.tick()["reason"] == "waiting_for_boundary_frame"
    next_scope = {"mission_id": "mission-B", "task_id": "task-2"}
    _event(service, scope=next_scope)
    _frame(service, clock)
    assert service.tick()["status"] == "observed"
    assert records[-1][0]["mission_id"] == "mission-B"
    assert len(calls) == 2


def test_minute_mission_budgets_and_single_flight(tmp_path):
    service, clock, calls, *_ = _service(tmp_path, max_requests_per_minute=2, max_requests_per_mission=3)
    _event(service)
    for value in (100, 110):
        clock.now = value
        _frame(service, clock)
        assert service.tick(SCOPE)["status"] == "observed"
    clock.now = 120
    _frame(service, clock)
    assert service.tick(SCOPE)["reason"] == "minute_budget"
    clock.now = 161
    _frame(service, clock)
    assert service.tick(SCOPE)["status"] == "observed"
    clock.now = 222
    _frame(service, clock)
    assert service.tick(SCOPE)["reason"] == "mission_budget"
    service._flight.acquire()
    try:
        assert service.tick(SCOPE)["reason"] == "in_flight"
    finally:
        service._flight.release()
    assert len(calls) == 3


def test_failed_inference_retains_image_not_fake_empty_observation_and_backs_off(tmp_path):
    service, clock, calls, records, _ = _service(tmp_path)
    def bad(messages, tokens):
        calls.append(messages)
        return '{"summary":"guessed", "entities":[{"pose":{"x":1}}]}'
    service.host = replace(service.host, complete=bad)
    _event(service)
    _frame(service, clock)
    assert service.tick()["status"] == "failed"
    assert records[0][1]["status"] == "failed"
    assert "entities" not in records[0][1]
    assert records[0][1]["image"]["sha256"]
    clock.now += 11
    _frame(service, clock)
    assert service.tick()["reason"] == "provider_backoff"
    assert len(calls) == 1


@pytest.mark.parametrize("repair_succeeds", [True, False])
def test_scene_syntax_failure_gets_one_fresh_budgeted_request_not_local_repair(tmp_path, repair_succeeds):
    service,clock,calls,records,_=_service(tmp_path)
    def complete(messages,tokens):
        calls.append((messages,tokens))
        return json.dumps(SCENE)+( "}" if len(calls)==1 or not repair_succeeds else "")
    service.host=replace(service.host,complete=complete)
    _event(service);first=_frame(service,clock)
    failed=service.tick(SCOPE)
    assert failed["status"]=="failed" and failed["protocol_repair_scheduled"]
    assert records[0][1]["status"]=="failed" and "entities" not in records[0][1]
    # A duplicate lifecycle event does not renew the one corrective opportunity.
    _event(service)
    clock.now+=9;_frame(service,clock,value=80)
    assert service.tick(SCOPE)["status"]=="skipped" and len(calls)==1
    clock.now+=1;second=_frame(service,clock,value=100)
    result=service.tick(SCOPE)
    assert len(calls)==2 and all(tokens==4096 for _,tokens in calls)
    assert result["protocol_repair_request"] and not result["protocol_repair_scheduled"]
    assert "previous response failed JSON" in calls[1][0][0]["content"]
    assert first.jpeg!=second.jpeg and records[-1][1]["image"]["sha256"]==hashlib.sha256(second.jpeg).hexdigest()
    assert result["status"]==("observed" if repair_succeeds else "failed")
    if not repair_succeeds:
        clock.now+=11;_frame(service,clock)
        assert service.tick(SCOPE)["reason"]=="provider_backoff"
        assert len(calls)==2


def test_scene_syntax_repair_cannot_exceed_mission_request_budget(tmp_path):
    service,clock,calls,_,_=_service(tmp_path,max_requests_per_mission=1)
    def bad(messages,tokens):
        calls.append(messages)
        return json.dumps(SCENE)+"}"
    service.host=replace(service.host,complete=bad)
    _event(service);_frame(service,clock)
    assert service.tick(SCOPE)["protocol_repair_scheduled"]
    clock.now+=11;_frame(service,clock)
    assert service.tick(SCOPE)["reason"]=="mission_budget"
    assert len(calls)==1


def test_explicit_capture_finishes_after_one_fresh_scene_syntax_correction(tmp_path):
    import threading
    import time
    service,clock,calls,records,_=_service(tmp_path)
    def complete(messages,tokens):
        calls.append((messages,tokens))
        return json.dumps(SCENE)+("}" if len(calls)==1 else "")
    service.host=replace(service.host,complete=complete)
    _event(service);_frame(service,clock);clock.now+=1
    def frames():
        time.sleep(.15);clock.now+=11;_frame(service,clock,value=80)
        time.sleep(.2);clock.now+=11;_frame(service,clock,value=100)
    producer=threading.Thread(target=frames);producer.start()
    try:
        result=service.capture(SCOPE,wait_timeout_seconds=35)
    finally:
        producer.join()
    assert result["status"]=="observed" and result["protocol_repair_request"]
    assert len(calls)==2 and [record[1]["status"] for record in records]==["failed","observed"]
    assert records[0][1]["image"]["sha256"]!=result["image_sha256"]


@pytest.mark.parametrize("mutation", [
    lambda s: s.update(pose={"x": 1, "y": 2}),
    lambda s: s["entities"][0].update(pose={"x": 1}),
    lambda s: s["entities"][0].update(source_track_id="guessed"),
    lambda s: s["entities"][0].update(confidence=True),
    lambda s: s["entities"][0].update(confidence=float("nan")),
    lambda s: s["entities"][0].update(bbox=[0.9, 0, 0.2, 1]),
    lambda s: s.update(summary="x" * 1001),
    lambda s: s.update(entities=s["entities"] * 13),
])
def test_scene_validation_rejects_unbounded_or_unlocalized_output(tmp_path, mutation):
    service, *_ = _service(tmp_path)
    module = sys.modules[type(service).__module__]
    scene = json.loads(json.dumps(SCENE))
    mutation(scene)
    with pytest.raises(ValueError):
        module.parse_scene(json.dumps(scene))


def test_parse_scene_normalizes_permille_integer_bboxes_and_rejects_mixed_or_pixel_scales(tmp_path):
    service, *_ = _service(tmp_path)
    module = sys.modules[type(service).__module__]
    permille_scene = {
        "summary": "图像中可见深蓝色圆柱与灰色地面。",
        "entities": [
            {
                "name": "深蓝色圆柱体",
                "entity_kind": "obstacle",
                "confidence": 0.9,
                "description": "位于画面中央的障碍物。",
                "bbox": [290, 0, 595, 795],
            },
            {
                "name": "地面",
                "entity_kind": "room_or_zone",
                "confidence": 0.8,
                "description": "底部区域。",
                "bbox": [0, 560, 1000, 1000],
            },
        ],
    }
    parsed = module.parse_scene(json.dumps(permille_scene, ensure_ascii=False))
    assert parsed["entities"][0]["attributes"]["image_bbox_normalized"] == [0.29, 0.0, 0.595, 0.795]
    assert parsed["entities"][1]["attributes"]["image_bbox_normalized"] == [0.0, 0.56, 1.0, 1.0]

    for invalid_entities in (
        [{"name": "float_gt_one", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [1.5, 0.1, 2.0, 0.8]}],
        [{"name": "pixel_gt_1000", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [0, 100, 1280, 720]}],
        [{"name": "neg_permille", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [-10, 0, 500, 500]}],
        [{"name": "inverted_permille", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [600, 100, 300, 500]}],
        [
            {"name": "unit_box", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [0.25, 0.1, 0.75, 0.9]},
            {"name": "permille_box", "entity_kind": "obstacle", "confidence": 0.8, "description": "d", "bbox": [100, 100, 500, 500]},
        ],
    ):
        with pytest.raises(ValueError, match="invalid_image_bbox"):
            module.parse_scene(json.dumps({"summary": "ok", "entities": invalid_entities}))


def test_archive_budget_does_not_delete_or_overwrite_existing_evidence(tmp_path):
    service, clock, calls, *_ = _service(tmp_path, max_archive_images=1)
    _event(service)
    first = _frame(service, clock)
    assert service.tick()["status"] == "observed"
    clock.now += 11
    _frame(service, clock, value=220)
    assert service.tick(SCOPE)["reason"] == "evidence_archive_full"
    path = next((tmp_path / "images").iterdir())
    assert path.read_bytes() == first.jpeg and len(calls) == 1


def test_latest_only_buffer_and_frame_encoding_stride_validation(tmp_path):
    service, clock, *_ = _service(tmp_path)
    for index in range(50):
        frame = _frame(service, clock, value=index)
    assert service._latest is frame and service.status()["buffered_frames"] == 1
    assert frame.width == 32 and frame.height == 24 and frame.jpeg[:2] == b"\xff\xd8"
    module = sys.modules[type(service).__module__]
    frames = importlib.import_module(module.__package__ + ".frames")
    for encoding, step, data in (("16UC1", 6, b"0" * 6), ("rgb8", 2, b"0" * 2), ("rgb8", 6, b"0")):
        with pytest.raises(ValueError):
            frames.encode_rgb_message(SimpleNamespace(encoding=encoding, width=2, height=1, step=step, data=data),
                                      received_at=0, max_bytes=262144)


@pytest.mark.parametrize("config", [
    {"min_interval_seconds": 0}, {"max_requests_per_minute": True},
    {"change_threshold": 1.1}, {"max_requests_per_mission": 2.2},
    {"heartbeat_seconds": 2}, {"topic": "relative"}, {"unknown": 1},
])
def test_invalid_policy_fails_plugin_registration(tmp_path, config):
    host = ObservationHost("r", "v", tmp_path, lambda m, t: "", lambda s, p, t: None)
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(registry, (PLUGIN,), mode="simulation", role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True, **config}}, services={HOST: host, "adapter": "ros1"})
    assert not report.ok and not registry.contributions("tool")


def test_gateway_bound_memory_cross_task_query_and_no_object_location(tmp_path):
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1", robot_id="robot-1", extension_paths=(str(PLUGIN),),
        memory_path=str(tmp_path / "memory.jsonl"), event_path=str(tmp_path / "events.jsonl"),
        task_queue_path=str(tmp_path / "queue.jsonl"),
        embodied_runtime_mode="simulation", embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))
    # No .start(), HTTP server, ROS node, adapter runtime or model request.
    host = gateway._extension_services()[HOST]
    calls = []
    host = replace(host, model="test-vision", complete=lambda m, t: calls.append(m) or json.dumps(SCENE))
    service = _load(host).get("service", SERVICE).value
    service.clock = clock = FakeClock()
    service.source = FakeSource()
    _event(service)
    _frame(service, clock)
    result = service.tick()
    assert result["status"] == "observed"
    events = gateway.embodied_memory.list_events(mission_id="mission-A")
    acquisition = next(event for event in events if event.source_type == "rgb_camera_frame")
    observation = next(event for event in events if event.source_type == "rgb_vlm_scene")
    mention = next(event for event in events if event.event_type == "entity_mention")
    assert observation.pose is None and mention.pose is None
    assert observation.world_scope == WORLD and mention.world_scope == WORLD
    assert observation.subtask_id == "task-1"
    assert observation.provenance.method_id == "fireclaw.rgb-vlm:v1"
    assert observation.provenance.source_id == result["image_sha256"]
    assert observation.provenance.evidence_kind == "cognitive_artifact"
    assert observation.derived_from == (acquisition.event_id,)
    facade = MissionMemoryFacade(store=gateway.embodied_memory, entity_memory=gateway.entity_memory, runtime_mode="simulation")
    recalled = facade.query_world_entities(MemoryAccessContext(
        mission_id="mission-B", runtime_mode="simulation", requester_id="operator-1", scopes=frozenset({"state.read"}),
    ), name="红色箱子")
    assert recalled["count"] == 1
    assert recalled["entities"][0]["last_observed_pose"] is None
    assert recalled["entities"][0]["can_authorize_action"] is False
    assert gateway._server is None and service.source.started == 0
    assert "data:image" not in (tmp_path / "embodied.jsonl").read_text()
    # The Mission side consumes the existing replication protocol, not a new
    # chat-only cache. No networking; simulation legacy mode is explicit here.
    destination = EmbodiedMemoryStore(tmp_path / "mission/embodied.jsonl", world_scope=WORLD)
    reconciler = EmbodiedMemoryReconciler(
        destination=destination, state_path=tmp_path / "reconciliation.jsonl",
        runtime_mode="simulation", allow_legacy_unsigned=True,
    )
    batch = gateway.memory_replication_exporter.export_batch(mission_id="mission-A", runtime_mode="simulation")
    report = reconciler.ingest_batch(batch, expected_robot_id="robot-1", expected_mission_id="mission-A")
    assert not report.rejected and not report.pending_relations
    mission_entities = EntityMemoryService(
        store=destination, runtime_mode="simulation",
        resolver_producer=EmbodiedMemoryProducer(destination, producer_type="entity_resolver", producer_id="mission-resolver"),
    )
    mission_facade = MissionMemoryFacade(store=destination, entity_memory=mission_entities, runtime_mode="simulation")
    recalled_from_mission = mission_facade.query_world_entities(MemoryAccessContext(
        mission_id="mission-B", runtime_mode="simulation", requester_id="operator-1", scopes=frozenset({"state.read"}),
    ), name="红色箱子")
    assert recalled_from_mission["count"] == 1
    assert recalled_from_mission["entities"][0]["last_observed_pose"] is None
    assert all(event.world_scope == WORLD for event in destination.list_events())


@pytest.mark.parametrize("requested_tokens,expected_tokens", [(1600, 1600), (4096, 4096), (8192, 4096)])
@pytest.mark.parametrize("provider_name", [None,"openrouter"])
@pytest.mark.parametrize("timeout", [12, 90])
def test_gateway_visual_budget_reaches_provider_without_old_1600_cap(tmp_path, monkeypatch, requested_tokens, expected_tokens, provider_name, timeout):
    from fireclaw_core.provider import provider as provider_module

    captured, settings = [], []
    content = json.dumps(SCENE)
    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "vision-test",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })
    provider_class = provider_module.OpenAICompatProvider
    def make_provider(**kwargs):
        settings.append(kwargs)
        return provider_class(**kwargs, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(provider_module, "OpenAICompatProvider", make_provider)
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1", extension_paths=(), memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"), task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation", embodied_memory_path=str(tmp_path / "b.jsonl"),
        robot_agent_model="vision-test", robot_agent_provider_base_url="https://vision-provider.invalid/v1",
        robot_agent_provider_name=provider_name,
        robot_agent_provider_api_key="fixture-key", robot_agent_provider_timeout_seconds=timeout,
    ))
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {
        "url": "data:image/jpeg;base64,ZmFrZQ==",
    }}]}]
    assert gateway._complete_observation_image(messages, requested_tokens) == content
    assert captured[0]["max_tokens"] == expected_tokens
    assert captured[0]["messages"] == messages and "tools" not in captured[0]
    assert captured[0]["response_format"]=={"type":"json_object"}
    assert settings[0]["timeout"] == settings[0]["total_timeout_seconds"] == min(60, timeout)
    assert gateway._extension_services()[HOST].completion_timeout_seconds == min(60, timeout)
    assert settings[0]["max_response_bytes"] == 128 * 1024
    if provider_name=="openrouter":
        assert captured[0]["reasoning"]=={"enabled":False} and "thinking" not in captured[0]
    else:
        assert captured[0]["thinking"]=={"type":"disabled"} and "reasoning" not in captured[0]
    assert gateway._server is None


@pytest.mark.parametrize("robot_override", [None,"other-provider"])
def test_robot_provider_identity_is_preserved_through_config_fallback(tmp_path,robot_override):
    from fireclaw_core.gateway.config import load_config
    path=tmp_path/"source.toml"
    path.write_text('[provider]\nname="openrouter"\nbase_url="http://127.0.0.1:12345"\n'+
        ('[robot_agent.provider]\nname="'+robot_override+'"\n' if robot_override else ''))
    assert load_config(path)["robot_agent_provider_name"]==(robot_override or "openrouter")


def test_visual_failure_retains_protocol_code_instead_of_calling_http_200_an_outage(tmp_path):
    from fireclaw_core.provider.provider import ProviderResponseError
    service,clock,_,records,_=_service(tmp_path)
    def truncated(messages,tokens):
        raise ProviderResponseError(200,"Incomplete output",code="provider_response_truncated")
    service.host=replace(service.host,complete=truncated)
    _event(service);_frame(service,clock)
    assert service.tick(SCOPE)["reason"]=="provider_response_truncated"
    assert records[0][1]["status"]=="failed" and "entities" not in records[0][1]


def test_gateway_rejects_visual_coordinate_injection(tmp_path):
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1", extension_paths=(), memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"), task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation", embodied_memory_path=str(tmp_path / "b.jsonl"),
    ))
    with pytest.raises(ValueError, match="grounding_not_enabled"):
        gateway._record_plugin_observation(SCOPE, {
            "authority": "advisory", "position_status": "unknown", "entities": [{"pose": {"x": 1, "y": 2}}],
        }, datetime.now(timezone.utc).isoformat())
    assert not gateway.embodied_memory.list_events()


def test_real_service_lifecycle_owns_and_releases_only_fake_source(tmp_path):
    service, _, calls, *_ = _service(tmp_path)
    service.start()
    try:
        service.start()
        assert service.source.started == 1
        assert service._thread.is_alive()
    finally:
        service.stop()
    assert service._thread is None and service.source.stopped == 1
    assert not calls


def test_capture_uses_advertised_completion_budget_instead_of_hardcoded_thirty(tmp_path):
    import threading
    import time

    original, clock, calls, _, _ = _service(tmp_path)
    service = type(original)(replace(original.host, completion_timeout_seconds=.05),
                             FakeSource(), original.policy, clock=clock)
    _event(service)
    def fresh():
        time.sleep(.03)
        clock.now += 1
        _frame(service, clock)
    worker = threading.Thread(target=fresh)
    worker.start()
    try:
        assert service.capture(SCOPE, wait_timeout_seconds=1)["status"] == "observed"
        assert len(calls) == 1
    finally:
        worker.join(timeout=2)
        service.stop()


def test_shutdown_waits_for_owned_completion_and_does_not_publish_after_stop(tmp_path):
    import threading

    original, clock, _, records, _ = _service(tmp_path)
    started, release = threading.Event(), threading.Event()
    def complete(_messages, _tokens):
        started.set()
        assert release.wait(timeout=1)
        return json.dumps(SCENE)
    service = type(original)(replace(original.host, complete=complete, completion_timeout_seconds=1),
                             FakeSource(), original.policy, clock=clock)
    _event(service)
    _frame(service, clock)
    worker = threading.Thread(target=service.tick)
    worker.start()
    assert started.wait(timeout=1)
    timer = threading.Timer(.05, release.set)
    timer.start()
    try:
        service.stop()
        worker.join(timeout=1)
        assert not worker.is_alive() and not service._flight.locked()
        assert not records
    finally:
        release.set()
        worker.join(timeout=2)
        timer.join(timeout=2)


@pytest.mark.parametrize("timeout", [True, 0, -1, float('nan'), float('inf'), 61])
def test_service_rejects_invalid_host_deadlines(tmp_path, timeout):
    service, *_ = _service(tmp_path)
    with pytest.raises(ValueError, match="invalid_observation_host_deadline"):
        type(service)(replace(service.host, completion_timeout_seconds=timeout), FakeSource(), service.policy)


def test_gateway_reuses_service_binds_tool_scope_and_finishes_even_on_error(tmp_path, monkeypatch):
    service, clock, calls, records, _ = _service(tmp_path)
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1", robot_id="robot-1", extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True}},
        memory_path=str(tmp_path / "m.jsonl"), event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
    ), plugin_services={HOST: service.host, SERVICE: service})
    assert service.source.started == 0
    assert gateway._extension_services()[SERVICE] is service
    agent = gateway._create_agent(task_id="task-1", session_id="session-1", observation_scope=SCOPE)
    observe = agent.plugin_host.get("tool", "observe_scene").value
    assert observe.handler({})["reason"] == "no_active_task_scope"
    # Start only a Plugin with a fake source, not Gateway/ROS/listeners.
    gateway._gateway_services.start()
    try:
        def impl(**kwargs):
            assert kwargs["observation_scope"] == SCOPE
            _frame(service, clock)
            assert observe.handler({})["status"] == "observed"
            raise ValueError("fixture-task-failure")
        monkeypatch.setattr(gateway, "_execute_agent_task_impl", impl)
        with pytest.raises(ValueError, match="fixture-task-failure"):
            gateway._execute_agent_task(
                command="fixture", session_id="session-1", task_id="task-1",
                record_received=True, structured_task={"mission_id": "mission-A"},
            )
        types = [event["type"] for event in gateway.events.events_for_task("task-1")]
        assert types == ["observation.task_started", "observation.task_finished"]
        assert len(calls) == 1 and records[0][0]["mission_id"] == "mission-A"
    finally:
        gateway._gateway_services.stop()
    assert gateway._server is None and service._thread is None


def test_status_is_not_an_unscoped_previous_mission_summary_tool(tmp_path):
    service, clock, *_ = _service(tmp_path)
    _event(service)
    _frame(service, clock)
    service.tick()
    status = service.status()
    assert "summary" not in status and "entities" not in status
    assert "红色箱子" not in json.dumps(status, ensure_ascii=False)


def test_end_boundary_observation_requires_post_arrival_frame_and_expires(tmp_path):
    service, clock, calls, records, _ = _service(tmp_path)
    _event(service)
    _frame(service, clock)
    service.tick()
    clock.now += 11
    _event(service, "observation.task_finished")
    _frame(service, clock, value=180)
    assert service.tick()["status"] == "observed"
    assert records[-1][1]["trigger"] == "task_end"
    clock.now += 11
    _frame(service, clock, value=0)
    assert service.tick()["reason"] == "idle_or_ambiguous_task_scope"
    _event(service, scope={**SCOPE, "task_id": "task-2"})
    _event(service, "observation.task_finished", scope={**SCOPE, "task_id": "task-2"})
    clock.now += 41
    _frame(service, clock)
    assert service.tick()["reason"] == "idle_or_ambiguous_task_scope"
    assert len(calls) == 2


@pytest.mark.skipif(not Path("/opt/ros/noetic/bin/xacro").exists(), reason="optional local ROS xacro compiler")
@pytest.mark.parametrize("enabled", [True, False])
def test_burger_xacro_compiles_offline_camera_toggle_no_depth(tmp_path, enabled):
    ros_cache = tmp_path / "ros-cache"
    ros_cache.mkdir()
    wrapper = ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/urdf/fireclaw_turtlebot3.urdf.xacro"
    result = subprocess.run([
        "bash", "-c",
        "source /opt/ros/noetic/setup.bash; "
        'export ROS_PACKAGE_PATH="$1/robots/turtlebot3_burger/ros_ws/src:${ROS_PACKAGE_PATH:-}"; '
        '/opt/ros/noetic/bin/xacro "$2" model:=burger "rgb_camera:=$3"',
        "xacro-test", str(ROOT), str(wrapper), str(enabled).lower(),
    ], env={**os.environ, "ROS_HOME": str(ros_cache)}, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    root = ET.fromstring(result.stdout)
    cameras = root.findall("./gazebo/sensor[@type='camera']")
    assert len(cameras) == int(enabled)
    assert not root.findall("./gazebo/sensor[@type='depth']")
    if enabled:
        assert cameras[0].find("plugin").attrib["filename"] == "libgazebo_ros_camera.so"
        assert cameras[0].findtext("plugin/imageTopicName") == "image_raw"
        assert cameras[0].findtext("camera/image/width") == "640"


def test_burger_xacro_and_launch_expose_opt_in_depth_camera_toggle():
    wrapper = ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/urdf/fireclaw_turtlebot3.urdf.xacro"
    xacro_root = ET.parse(wrapper).getroot()
    ns = {"xacro": "http://ros.org/wiki/xacro"}
    depth_args = [
        el for el in xacro_root.findall("xacro:arg", ns)
        if el.attrib.get("name") == "depth_camera"
    ]
    assert len(depth_args) == 1 and depth_args[0].attrib.get("default") == "false"
    depth_sensors = xacro_root.findall(".//sensor[@type='depth']")
    assert len(depth_sensors) == 1
    assert depth_sensors[0].find("plugin").attrib["filename"] == "libgazebo_ros_openni_kinect.so"
    assert depth_sensors[0].findtext("plugin/depthImageTopicName") == "depth/image_raw"
    assert depth_sensors[0].findtext("plugin/depthImageCameraInfoTopicName") == "depth/camera_info"

    base_launch = ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/launch/robot_base.launch"
    launch_root = ET.parse(base_launch).getroot()
    assert any(
        arg.attrib.get("name") == "depth_camera" and arg.attrib.get("default") == "false"
        for arg in launch_root.findall("arg")
    )
    desc = launch_root.find("param[@name='robot_description']")
    assert desc is not None and "depth_camera:=$(arg depth_camera)" in desc.attrib["command"]


@pytest.mark.skipif(not Path("/opt/ros/noetic/bin/xacro").exists(), reason="optional local ROS xacro compiler")
def test_burger_xacro_compiles_offline_depth_camera_enabled(tmp_path):
    ros_cache = tmp_path / "ros-cache"
    ros_cache.mkdir()
    wrapper = ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/urdf/fireclaw_turtlebot3.urdf.xacro"
    result = subprocess.run([
        "bash", "-c",
        "source /opt/ros/noetic/setup.bash; "
        'export ROS_PACKAGE_PATH="$1/robots/turtlebot3_burger/ros_ws/src:${ROS_PACKAGE_PATH:-}"; '
        '/opt/ros/noetic/bin/xacro "$2" model:=burger rgb_camera:=true depth_camera:=true',
        "xacro-test", str(ROOT), str(wrapper),
    ], env={**os.environ, "ROS_HOME": str(ros_cache)}, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    root = ET.fromstring(result.stdout)
    depths = root.findall("./gazebo/sensor[@type='depth']")
    assert len(depths) == 1
    assert not root.findall("./gazebo/sensor[@type='camera']")
    assert depths[0].find("plugin").attrib["filename"] == "libgazebo_ros_openni_kinect.so"
    assert depths[0].findtext("plugin/depthImageTopicName") == "depth/image_raw"


def test_both_launches_use_one_owned_camera_description_without_upstream_overwrite():
    paths = [ROOT / "extensions/navigation-move-base/launch/fireclaw_acceptance_world.launch",
             ROOT / "robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/launch/robot_base.launch"]
    for path in paths:
        root = ET.parse(path).getroot()
        descriptions = root.findall("param[@name='robot_description']")
        assert len(descriptions) == 1
        assert "fireclaw_turtlebot3.urdf.xacro" in descriptions[0].attrib["command"]
        assert not any("turtlebot3_remote.launch" in inc.attrib.get("file", "") for inc in root.findall("include"))


@pytest.mark.parametrize("producer_type,derived_from", [("mission_agent", ("image-1",)), ("perception", ())])
def test_cognitive_observation_does_not_expand_planner_authority_or_lose_image_source(tmp_path, producer_type, derived_from):
    store = EmbodiedMemoryStore(tmp_path / "evidence.jsonl")
    producer = EmbodiedMemoryProducer(store, producer_type=producer_type, producer_id="fixture")
    with pytest.raises(ValueError, match="cognitive observations"):
        producer.record_event(
            mission_id="m", event_type="observation", evidence_kind="cognitive_artifact",
            source_type="rgb_vlm_scene", method_id="fixture", payload={"summary": "test"},
            runtime_mode="simulation", derived_from=derived_from,
        )
    assert not store.list_events()


def test_provider_rate_limit_is_explained_without_echoing_response_or_secret(tmp_path):
    service, clock, _, records, _ = _service(tmp_path)
    from fireclaw_core.provider.provider import ProviderAPIError
    def limited(messages, tokens):
        raise ProviderAPIError(429, "sensitive fixture response must not be echoed")
    service.host = replace(service.host, complete=limited)
    _event(service)
    _frame(service, clock)
    result = service.tick()
    assert result["reason"] == "provider_http_429"
    assert "sensitive fixture" not in json.dumps(records)
