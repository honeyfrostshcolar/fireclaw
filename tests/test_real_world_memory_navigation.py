"""End-to-end P1+P2 real-mode pipeline: static map WorldMemoryScope -> real RGB-D grounding -> world recall -> standoff navigation."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.config import load_config
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR, OperatorContext
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.infra.real_draft import generate_real_robot_draft
from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    LOCATE_ENTITY_TOOL,
    QUERY_WORLD_ENTITIES_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.reconciliation import (
    EmbodiedMemoryReconciler,
    EmbodiedMemoryReplicationExporter,
)
from fireclaw_core.memory.replication_security import (
    InMemoryReplicationKeyProvider,
    ReplicationNonceCache,
    ReplicationPeerPolicy,
    ReplicationRequestScope,
    ReplicationSigningIdentity,
    sign_payload,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_memory import MissionMemoryStore
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.plan_artifact import (
    PlanArtifactStore,
    assess_plan_risk,
    validate_plan_target_binding,
)
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.provider.model_catalog import ModelCatalog
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime


ROOT = Path(__file__).resolve().parents[1]
VISION_PLUGIN = ROOT / "extensions/rgb-vlm"
VISION_PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
OBS_TS = "2026-12-15T15:30:00+00:00"


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _FakeSource:
    last_error = None

    def start(self, consumer) -> None:
        self.consumer = consumer

    def stop(self) -> None:
        pass


class _FakeSubagentClient:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self._last_pose: dict[str, Any] = {}

    def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        return {
            "robot_id": entry.robot_id,
            "online": True,
            "last_seen_at": OBS_TS,
            "state": {
                "robot_state": {
                    "battery_percent": 90,
                    "current_floor": 1,
                    "localization": {
                        "frame_id": "map",
                        "pose": {"x": 0.0, "y": 0.0, "yaw": 0.0},
                    },
                },
                "environment_state": {"reachable_floors": [1]},
                "task_capacity": {"available_execution_slots": 1},
                "emergency_stop": {"active": False},
            },
        }

    def submit_task(self, entry: RobotRegistryEntry, **kwargs: Any) -> dict[str, Any]:
        self.submitted.append({"robot_id": entry.robot_id, **kwargs})
        structured = kwargs.get("structured_task") or {}
        self._last_pose = dict((structured.get("target") or {}).get("pose") or {})
        return {"status": "accepted", "task_id": f"task-{entry.robot_id}", "robot_id": entry.robot_id}

    def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
        ts = datetime.now(timezone.utc).isoformat()
        return {
            "status": "completed",
            "robot_id": entry.robot_id,
            "task_id": task_id,
            "result": {
                "status": "completed",
                "timestamp": ts,
                "execution": {
                    "steps": [
                        {
                            "skill_name": "navigate_to_point",
                            "status": "succeeded",
                            "output": {"timestamp": ts, "data": {"pose": dict(self._last_pose)}},
                        }
                    ]
                },
            },
        }

    def get_events(self, entry: RobotRegistryEntry, task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        del entry, task_id, limit
        return []


def _make_standoff_planner(tmp_path: Path, query_name: str, target_robot: str) -> tuple[LLMMissionPlanner, Any]:
    class _Provider:
        def __init__(self) -> None:
            self.turn = 0
            self.tool_names: list[str] = []

        def chat_completion(
            self,
            messages: list[dict[str, Any]],
            model: str,
            *,
            tools: list[dict[str, Any]] | None = None,
            **_kwargs: Any,
        ) -> ChatCompletion:
            del model
            if tools:
                self.tool_names = [str(item["function"]["name"]) for item in tools]
            self.turn += 1
            usage = TokenUsage(prompt_tokens=100, completion_tokens=30, total_tokens=130)
            if self.turn == 1:
                return ChatCompletion(
                    content=None,
                    tool_calls=[ToolCall(id="c1", name=LOCATE_ENTITY_TOOL, arguments={"name": query_name})],
                    usage=usage,
                    model="fake-real-standoff",
                    finish_reason="tool_calls",
                )
            payload = json.loads(str(messages[-1]["content"]))
            raw_obs = list(payload.get("observations") or [])
            advisory = (payload.get("planning_context") or {}).get("advisory") or {}
            raw_obs.extend(list(advisory.get("agent_tool_observations") or []))
            memory_obs = [
                obs["data"]
                for obs in raw_obs
                if isinstance(obs, dict) and obs.get("kind") in {LOCATE_ENTITY_TOOL, "mission_memory_query"}
            ]
            locate = memory_obs[-1] if memory_obs else {}
            candidates = list(locate.get("locations") or [])
            if locate.get("abstained") or not candidates:
                return ChatCompletion(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="c_abstain",
                            name="answer_operator",
                            arguments={"message": "记忆中没有当前地图下可用的目标位置，已停止派发运动。"},
                        )
                    ],
                    usage=usage,
                    model="fake-real-standoff",
                    finish_reason="tool_calls",
                )
            cand = candidates[0]
            standoff = cand["standoff_pose"]
            return ChatCompletion(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="c_plan",
                        name="propose_task_graph",
                        arguments={
                            "intent": "recon",
                            "knowledge_refs": [],
                            "nodes": [
                                {
                                    "node_id": "nav_to_memory_entity",
                                    "command": f"前往记住的{query_name}周围安全观测点",
                                    "robot_id": target_robot,
                                    "task_type": "navigation",
                                    "capability_required": "navigation",
                                    "target": {
                                        "frame_id": "map",
                                        "entity_id": cand["entity_id"],
                                        "pose": {
                                            "x": float(standoff["x"]),
                                            "y": float(standoff["y"]),
                                            "yaw": float(standoff["yaw"]),
                                        },
                                    },
                                    "depends_on": [],
                                    "belief_assumptions": [],
                                    "completion_goal": "抵达记忆目标安全观测停靠点",
                                }
                            ],
                        },
                    )
                ],
                usage=usage,
                model="fake-real-standoff",
                finish_reason="tool_calls",
            )

    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
        json.dumps({
            "default_model": "fake-real-standoff",
            "models": [{
                "id": "fake-real-standoff",
                "name": "Fake Real Standoff",
                "provider": "fake",
                "context_window": 65536,
                "max_tokens": 3072,
                "supports_tools": True,
            }],
        }),
        encoding="utf-8",
    )
    provider = _Provider()
    runtime = SimpleProviderRuntime(provider, "fake-real-standoff", catalog=ModelCatalog(catalog_path))
    return LLMMissionPlanner(provider_runtime=runtime, model_id="fake-real-standoff"), provider


def test_real_mode_static_map_rgbd_memory_recall_to_standoff_navigation_e2e(tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image", reason="optional perception extra")

    # 1) Create static map + real-robot draft with vision enabled.
    maps_dir = tmp_path / "maps"
    maps_dir.mkdir()
    pgm_path = maps_dir / "hall_real.pgm"
    pgm_path.write_bytes(b"P5\n2 2\n255\n\x00\x00\xfe\xfe")
    yaml_path = maps_dir / "hall_real.yaml"
    yaml_path.write_text("image: hall_real.pgm\nresolution: 0.05\norigin: [0.0, 0.0, 0.0]\n", encoding="utf-8")

    draft = generate_real_robot_draft(
        runtime_root=tmp_path / "rt",
        assets_root=tmp_path / "assets",
        output_dir=tmp_path / "draft",
        robot_id="wheeltec-01",
        include_vision=True,
        map_file=yaml_path,
        world_environment_id="wheeltec-hall",
        snapshot=VehicleHardwareSnapshot(report={"ros1": {"signals": []}}, discovery={}),
        adaptation={},
        probe_frames=False,
    )
    loaded = load_config(Path(draft["profile_path"]))
    world_scope = WorldMemoryScope.from_config(loaded["world_memory"])
    assert world_scope is not None

    # 2) Real-mode Robot Gateway records an RGB-D grounded observation under world_scope.
    vision_cfg = {
        "enabled": True,
        "real_observation_enabled": True,
        "depth_grounding_enabled": True,
        "real_depth_grounding_enabled": True,
    }
    robot_gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run",
        robot_id="wheeltec-01",
        extension_paths=(str(VISION_PLUGIN),),
        plugin_configs={VISION_PLUGIN_ID: vision_cfg},
        memory_path=str(tmp_path / "robot_mem.jsonl"),
        event_path=str(tmp_path / "robot_evt.jsonl"),
        task_queue_path=str(tmp_path / "robot_q.jsonl"),
        embodied_runtime_mode="real",
        embodied_memory_path=str(tmp_path / "robot_embodied.jsonl"),
        world_scope=world_scope,
    ))
    host = replace(
        robot_gateway._extension_services()[HOST],
        model="vision-real",
        complete=lambda _m, _t: json.dumps({
            "summary": "前方走廊可见消防阀门箱。",
            "entities": [{
                "name": "消防阀门箱",
                "entity_kind": "equipment",
                "confidence": 0.92,
                "description": "红色消防阀门箱",
                "bbox": [0.25, 0.25, 0.75, 0.75],
            }],
        }, ensure_ascii=False),
    )
    reg = FireClawPluginHost()
    report = load_fireclaw_extensions(
        reg, (VISION_PLUGIN,), mode="real", role="robot_agent",
        plugin_configs={VISION_PLUGIN_ID: vision_cfg},
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok, report.to_dict()
    service = reg.get("service", SERVICE).value
    service.clock = clock = _FakeClock()
    service.source = _FakeSource()
    service.on_robot_event({
        "type": "observation.task_started",
        "task_id": "task-1",
        "payload": {"mission_id": "mission-real-observe", "task_id": "task-1", "session_id": "s1"},
    })
    module = sys.modules[type(service).__module__]
    frames = importlib.import_module(module.__package__ + ".frames")
    dg = importlib.import_module(module.__package__ + ".depth_grounding")
    rgb = frames.encode_rgb_message(
        SimpleNamespace(
            encoding="rgb8", width=20, height=20, step=60,
            data=bytes([120] * (20 * 20 * 3)),
            header=SimpleNamespace(frame_id="cam_opt", stamp=SimpleNamespace(to_sec=lambda: 10.0)),
        ),
        received_at=clock(),
        max_bytes=service.policy.max_image_bytes,
    )
    depths = [2.0] * (20 * 20)
    depth = dg.decode_depth_message(
        SimpleNamespace(
            encoding="32FC1", width=20, height=20, step=80, is_bigendian=0,
            data=struct.pack("<" + "f" * len(depths), *depths),
            header=SimpleNamespace(frame_id="cam_opt", stamp=SimpleNamespace(to_sec=lambda: 10.0)),
        ),
        received_at=clock(),
    )
    info = dg.CameraIntrinsics(width=20, height=20, fx=20.0, fy=20.0, cx=9.5, cy=9.5, frame_id="cam_opt")
    tf = dg.RigidTransform3D(
        translation=(1.0, 2.0, 0.3),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="cam_opt",
        stamp_seconds=10.0,
    )
    service.offer_rgbd(rgb, depth=depth, camera_info=info, camera_to_map=tf)
    obs = service.tick()
    assert obs["status"] == "observed" and obs["position_status"] == "grounded"

    # 3) Signed replication from Robot Gateway into Mission Agent's real-mode world store.
    mission_store = EmbodiedMemoryStore(
        tmp_path / "mission_embodied.jsonl",
        index_path=tmp_path / "mission_index.sqlite3",
        world_scope=world_scope,
    )
    exporter = EmbodiedMemoryReplicationExporter(
        store=robot_gateway.embodied_memory,
        source_store_id="robot:wheeltec-01",
        source_robot_id="wheeltec-01",
    )
    reconciler = EmbodiedMemoryReconciler(
        destination=mission_store,
        state_path=tmp_path / "reconciliation.jsonl",
        runtime_mode="real",
    )
    policy = ReplicationPeerPolicy(
        policy_id="real-robot-policy",
        peer_id="wheeltec-01",
        allowed_robot_ids=frozenset({"wheeltec-01"}),
        allowed_runtime_modes=frozenset({"real"}),
        allowed_sensitivities=frozenset({"standard"}),
    )
    batch = exporter.export_batch(
        cursor=0,
        limit=20,
        mission_id="mission-real-observe",
        runtime_mode="real",
        peer_policy=policy,
    )
    with pytest.raises(ValueError, match="ingest_signed_payload"):
        reconciler.ingest_batch(
            batch, expected_robot_id="wheeltec-01", expected_mission_id="mission-real-observe",
        )
    keys = InMemoryReplicationKeyProvider()
    keys.register_key(peer_id="wheeltec-01", key_id="wheeltec-k1", secret=b"wheeltec-real-replication-secret-32b")
    req_scope = ReplicationRequestScope("mission-real-observe", "real", 0, 20)
    body = batch.to_dict()
    auth = sign_payload(
        payload=body,
        scope=req_scope,
        key_provider=keys,
        identity=ReplicationSigningIdentity(peer_id="wheeltec-01", key_id="wheeltec-k1"),
    )
    reconcile_report = reconciler.ingest_signed_payload(
        {**body, "auth": auth.to_dict()},
        expected_robot_id="wheeltec-01",
        expected_mission_id="mission-real-observe",
        expected_scope=req_scope,
        key_provider=keys,
        peer_policy=policy,
        nonce_cache=ReplicationNonceCache(max_entries=16),
    )
    assert not reconcile_report.rejected and reconcile_report.imported >= 1

    # 4) New mission in real mode queries spatial memory and plans standoff navigation.
    entity_service = EntityMemoryService(
        store=mission_store,
        runtime_mode="real",
        resolver_producer=EmbodiedMemoryProducer(mission_store, producer_type="entity_resolver", producer_id="res"),
    )
    facade = MissionMemoryFacade(store=mission_store, entity_memory=entity_service, runtime_mode="real")
    tools = MissionMemoryTools(facade)
    assert QUERY_WORLD_ENTITIES_TOOL in {s["function"]["name"] for s in tools.tool_schemas()}

    registry = RobotRegistry([RobotRegistryEntry("wheeltec-01", "https://wheeltec-01.local:8765", ("navigation",))])
    subagent = _FakeSubagentClient()
    planner, provider = _make_standoff_planner(tmp_path, "消防阀门箱", "wheeltec-01")
    operator = OperatorContext(
        operator_id=DEFAULT_LOCAL_OPERATOR.operator_id,
        role="operator",
        control_scopes={"plan.preview", "plan.confirm", "missions.write", "state.read",
                        "mission.plan", "mission.submit", "mission.read", "mission.cancel"},
    )
    agent = MissionAgent(
        registry=registry,
        planner=planner,
        subagent_client=subagent,
        mission_registry=JsonlMissionRegistry(str(tmp_path / "missions.jsonl")),
        mission_memory=MissionMemoryStore(tmp_path / "mission_mem.jsonl"),
        mission_memory_tools=tools,
        embodied_memory_producer=EmbodiedMemoryProducer(mission_store, producer_type="mission_agent", producer_id="ma"),
        embodied_runtime_mode="real",
        profile_skill_chains_by_robot={"wheeltec-01": {"navigation": ("navigate_to_point",)}},
        operator=operator,
    )
    presence = {"wheeltec-01": subagent.check_presence(registry.enabled_entries()[0])}
    preview = agent.deliberate_preview(
        "去上次看到的消防阀门箱附近查看状态",
        mission_id="mission-real-recall",
        presence=presence,
        available_robot_ids={"wheeltec-01"},
        operator_id=operator.operator_id,
        operator_context=operator,
    )
    assert LOCATE_ENTITY_TOOL in provider.tool_names
    assert QUERY_WORLD_ENTITIES_TOOL in provider.tool_names
    assert preview.status == "proposed"
    plan = preview.planning_result.plan
    assert plan is not None and len(plan.subtasks) == 1
    assert plan.subtasks[0].target["pose"]["x"] == pytest.approx(2.15, abs=0.1)
    assert plan.subtasks[0].target["pose"]["y"] == pytest.approx(2.0, abs=0.1)
    standoff_snapshot = {
        "robots": [],
        "memory_grounded_targets": facade.list_grounded_standoff_targets(
            MemoryAccessContext(
                mission_id="mission-real-recall",
                runtime_mode="real",
                requester_id=operator.operator_id,
                scopes=frozenset({"state.read"}),
            )
        ),
    }
    assert validate_plan_target_binding(plan, standoff_snapshot) == []

    # 5) Seal and execute the real-mode standoff plan.
    store = PlanArtifactStore(tmp_path / "artifacts.jsonl")
    issued = store.issue(
        plan,
        operator_id=operator.operator_id,
        session_id="mission-real-recall",
        robot_ids=["wheeltec-01"],
        runtime_epoch="epoch-1",
        runtime_mode="real",
        profile_revision="sha256:" + "a" * 64,
        readiness_revision="sha256:" + "b" * 64,
        risk_level=assess_plan_risk(plan, runtime_mode="real"),
        required_approvals=[{"kind": "operator_plan_confirmation", "status": "required", "scope": "plan_once"}],
    )
    consumed = store.consume(
        issued.token,
        artifact_id=issued.record.artifact_id,
        plan_digest=issued.record.plan_digest,
        status_version=issued.record.status_version,
        operator_id=operator.operator_id,
        session_id="mission-real-recall",
        robot_ids=["wheeltec-01"],
        runtime_epoch="epoch-1",
        mission_id="mission-real-recall",
    )
    outcome = agent.execute_sealed_plan(
        consumed.plan(),
        session_id="mission-real-recall",
        operator=operator.to_dict(),
        artifact_id=issued.record.artifact_id,
        plan_digest=issued.record.plan_digest,
    )
    assert outcome["status"] == "succeeded", outcome
    assert len(subagent.submitted) == 1
    assert subagent.submitted[0]["structured_task"]["target"]["pose"]["x"] == pytest.approx(2.15, abs=0.1)

    # 6) Negative isolation: rotating map_revision (or dropping world_scope) blocks old recall.
    rotated_store = EmbodiedMemoryStore(
        tmp_path / "mission_embodied.jsonl",
        world_scope=replace(world_scope, map_revision="map-sha256:rotated"),
    )
    rotated_service = EntityMemoryService(
        store=rotated_store,
        runtime_mode="real",
        resolver_producer=EmbodiedMemoryProducer(rotated_store, producer_type="entity_resolver", producer_id="res2"),
    )
    rotated_facade = MissionMemoryFacade(store=rotated_store, entity_memory=rotated_service, runtime_mode="real")
    access = MemoryAccessContext(
        mission_id="mission-real-rotated",
        runtime_mode="real",
        requester_id="op",
        scopes=frozenset({"state.read"}),
    )
    assert rotated_facade.query_world_entities(access, name="消防阀门箱")["count"] == 0
    rotated_locate = rotated_facade.locate_entity(access, name="消防阀门箱")
    assert rotated_locate["count"] == 0
    assert rotated_locate["locations"] == []

    unscoped_store = EmbodiedMemoryStore(tmp_path / "mission_embodied.jsonl", world_scope=None)
    unscoped_facade = MissionMemoryFacade(store=unscoped_store, entity_memory=entity_service, runtime_mode="real")
    assert QUERY_WORLD_ENTITIES_TOOL not in {
        s["function"]["name"] for s in MissionMemoryTools(unscoped_facade).tool_schemas()
    }
