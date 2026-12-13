"""Tests for belief-driven loop bypass, stop-verified preemption, lateral standoffs, and prompt rules."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import threading
from typing import Any

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
    SpatialMemoryContext,
)
from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
)
from fireclaw_core.memory.mission_memory_tools import (
    RESOLVE_SEMANTIC_TARGET_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.execution_event import MissionExecutionEvent
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationLimits,
    MissionDeliberationRequest,
)
from fireclaw_core.mission.mission_gateway import (
    MissionGateway,
    MissionGatewayConfig,
)
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlannerContext,
    MissionSubtask,
)
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.mission_run import MissionRunManager
from fireclaw_core.mission.mission_state import MissionStateSnapshot
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding
from fireclaw_core.mission.runtime_identity import GatewayRuntimeIdentity
from fireclaw_core.mission.task_graph import task_graph_from_mission_plan
from fireclaw_core.mission.world_state_belief import WorldStateObservation
from fireclaw_core.monitoring.stream_events import StreamEvent
from fireclaw_core.planner.llm_planner import (
    LLMMissionPlanner,
    build_deliberation_system_prompt,
)
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall


_SCOPE = WorldMemoryScope("fireclaw-eval", "loop-fire-rescue-v1", "v1", "map", "team")


def _sample_spec() -> dict[str, Any]:
    return {
        "world_scope": _SCOPE.to_dict(),
        "zones": [
            {
                "zone_id": "corridor_west",
                "canonical_name": "西走廊",
                "aliases": ["west corridor", "西侧走廊"],
                "zone_kind": "corridor",
                "polygon_xy": [[-3.5, -2.5], [-0.5, -2.5], [-0.5, 2.5], [-3.5, 2.5]],
                "entry_standoff_pose": {"frame_id": "map", "x": -1.5, "y": 0.0, "yaw": 0.0},
            },
            {
                "zone_id": "room_east_storage",
                "canonical_name": "东屋",
                "aliases": ["东头储藏间", "east room"],
                "zone_kind": "room",
                "polygon_xy": [[0.5, -2.0], [3.5, -2.0], [3.5, 2.0], [0.5, 2.0]],
                "entry_standoff_pose": {"frame_id": "map", "x": 1.2, "y": -0.8, "yaw": 0.0},
            },
        ],
        "portals": [
            {
                "portal_id": "portal_east_north",
                "zone_a": "corridor_west",
                "zone_b": "room_east_storage",
                "aliases": ["东屋北门", "北门口"],
                "center_xy": [0.0, 1.2],
                "clearance_radius_m": 0.55,
                "outside_standoff_poses": {
                    "corridor_west": {"frame_id": "map", "x": -0.85, "y": 1.2, "yaw": 0.0},
                },
                "inside_standoff_poses": {
                    "room_east_storage": {"frame_id": "map", "x": 0.9, "y": 1.2, "yaw": 0.0},
                },
            },
            {
                "portal_id": "portal_east_south",
                "zone_a": "corridor_west",
                "zone_b": "room_east_storage",
                "aliases": ["东屋南门", "南门"],
                "center_xy": [0.0, -1.2],
                "clearance_radius_m": 0.55,
                "outside_standoff_poses": {
                    "corridor_west": {"frame_id": "map", "x": -0.85, "y": -1.2, "yaw": 0.0},
                },
                "inside_standoff_poses": {
                    "room_east_storage": {"frame_id": "map", "x": 0.9, "y": -1.2, "yaw": 0.0},
                },
            },
        ],
    }


def _record_entity(
    store: EmbodiedMemoryStore,
    pipeline: EntityExtractionPipeline,
    *,
    mission_id: str,
    event_id: str,
    name: str,
    entity_kind: str,
    pose: tuple[float, float, float],
    camera_pose: tuple[float, float, float],
    description: str,
    observed_at: str,
) -> tuple[str, str]:
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="rgb_cam")
    event = producer.record_event(
        mission_id=mission_id,
        event_id=event_id,
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=observed_at,
        confidence=0.9,
        pose=SpatialMemoryContext(
            frame_id="map",
            x=camera_pose[0],
            y=camera_pose[1],
            z=camera_pose[2],
            uncertainty_radius_m=0.05,
        ),
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "camera_pose": {"frame_id": "map", "x": camera_pose[0], "y": camera_pose[1], "z": camera_pose[2]},
            "entities": [
                {
                    "name": name,
                    "entity_kind": entity_kind,
                    "confidence": 0.9,
                    "pose": {
                        "frame_id": "map",
                        "x": pose[0],
                        "y": pose[1],
                        "z": pose[2],
                        "uncertainty_radius_m": 0.12,
                    },
                    "attributes": {"description": description, "position_status": "grounded"},
                }
            ],
        },
    )
    report = pipeline.process_observation(event)
    assert not report.issues
    assert len(report.entity_ids) == 1
    return event.event_id, report.entity_ids[0]


class _ProposeCoordProvider:
    """Minimal fake provider that proposes a single 2D map navigation task graph."""

    def __init__(self, *, x: float = 2.0, y: float = 1.5, robot_id: str = "gazebo_turtlebot3") -> None:
        self.x = x
        self.y = y
        self.robot_id = robot_id
        self.calls: int = 0
        self.planning_calls: int = 0
        self.report_calls: int = 0

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        *,
        tools: list[dict[str, Any]] | None = None,
        **_: Any,
    ) -> ChatCompletion:
        self.calls += 1
        system_text = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
        if "任务报告员" in system_text:
            self.report_calls += 1
            return ChatCompletion(
                content='{"summary":"已中止旧任务","completed":[],"needs_attention":[],"next_operator_action":"none"}',
                tool_calls=[],
                usage=TokenUsage(10, 10, 20),
                model=model,
                finish_reason="stop",
            )
        self.planning_calls += 1
        return ChatCompletion(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"call-propose-{self.planning_calls}",
                    name="propose_task_graph",
                    arguments={
                        "intent": "recon",
                        "nodes": [
                            {
                                "node_id": "preempt_nav",
                                "task_type": "navigation",
                                "command": f"前往 ({self.x}, {self.y}) 查看新火点",
                                "robot_id": self.robot_id,
                                "target": {
                                    "frame_id": "map",
                                    "pose": {"x": self.x, "y": self.y, "yaw": 0.0},
                                },
                                "capability_required": "navigation",
                                "completion_goal": "抵达目标坐标并核查火情",
                                "depends_on": [],
                                "execution_mode": "parallel",
                                "belief_assumptions": [],
                            }
                        ],
                        "knowledge_refs": [],
                    },
                )
            ],
            usage=TokenUsage(20, 20, 40),
            model=model,
            finish_reason="tool_calls",
        )


class _BlockingSubagentClient:
    """Subagent client double whose submitted tasks block until cancelled or released."""

    def __init__(self, *, cancel_unblocks: bool = True) -> None:
        self.cancel_unblocks = cancel_unblocks
        self.gates: dict[str, threading.Event] = {}
        self.submitted_missions: set[str] = set()
        self.cancelled_tasks: list[str] = []
        self.cancel_calls: list[str] = []
        self._lock = threading.Lock()

    def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        return {
            "robot_id": entry.robot_id,
            "online": True,
            "last_seen_at": datetime.now(timezone.utc).isoformat(),
            "state": {
                "robot_state": {
                    "battery_percent": 90,
                    "pose": {"frame_id": "map", "x": -2.9, "y": 0.0, "yaw": 0.0},
                }
            },
        }

    def submit_task(self, entry: RobotRegistryEntry, **kwargs: Any) -> dict[str, Any]:
        mission = kwargs.get("mission") or {}
        mission_id = str(mission.get("mission_id") or kwargs.get("session_id") or "m")
        task_id = f"task-{mission_id}"
        with self._lock:
            self.gates.setdefault(mission_id, threading.Event())
            self.submitted_missions.add(mission_id)
        return {
            "status": "accepted",
            "task_id": task_id,
            "robot_id": entry.robot_id,
        }

    def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
        mission_id = task_id.removeprefix("task-")
        with self._lock:
            gate = self.gates.get(mission_id)
            is_cancelled = task_id in self.cancelled_tasks
        if gate is not None and not gate.is_set():
            return {"task_id": task_id, "robot_id": entry.robot_id, "status": "running"}
        status = "cancelled" if is_cancelled else "succeeded"
        return {
            "task_id": task_id,
            "robot_id": entry.robot_id,
            "status": status,
            "result": {"status": status},
        }

    def cancel_task(self, entry: RobotRegistryEntry, task_id: str, *, operator: dict[str, Any] | None = None) -> dict[str, Any]:
        mission_id = task_id.removeprefix("task-")
        with self._lock:
            self.cancel_calls.append(task_id)
            if self.cancel_unblocks:
                self.cancelled_tasks.append(task_id)
                gate = self.gates.get(mission_id)
                if gate is not None:
                    gate.set()
                return {"status": "cancelled", "task_id": task_id, "robot_id": entry.robot_id}
        return {"status": "cancel_requested", "task_id": task_id, "robot_id": entry.robot_id}

    def release_all(self) -> None:
        with self._lock:
            for gate in self.gates.values():
                gate.set()


def _make_planner(provider: Any) -> LLMMissionPlanner:
    context_manager = ModelAwareContextManager(
        runtime=None,
        task="mission_planning",
        policy=ContextManagementPolicy(output_reserve_tokens=3072),
        model_descriptor=ModelDescriptor(
            id="test-model",
            name="test-model",
            provider="test",
            context_window=32768,
            max_tokens=4096,
            supports_tools=True,
        ),
    )
    return LLMMissionPlanner(provider=provider, model_id="test-model", context_manager=context_manager)


def _gateway_stack(
    tmp_path: Path,
    *,
    provider: Any | None = None,
    subagent_client: Any | None = None,
    mission_memory_tools: MissionMemoryTools | None = None,
    store: EmbodiedMemoryStore | None = None,
) -> tuple[MissionGateway, MissionAgent, _ProposeCoordProvider | Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    profile = tmp_path / "active-profile.toml"
    profile.write_text("[robot]\nrobot_id = 'gazebo_turtlebot3'\n", encoding="utf-8")
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    identity = GatewayRuntimeIdentity.create(
        runtime_mode="simulation",
        active_profile_path=profile,
        profile_sha256=digest,
        robot_id="gazebo_turtlebot3",
    )
    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="gazebo_turtlebot3",
            base_url="http://gazebo-turtlebot3.local:8765",
            capabilities=("navigation", "recon"),
        )
    ])
    fake_provider = provider or _ProposeCoordProvider()
    planner = _make_planner(fake_provider)
    client = subagent_client or _BlockingSubagentClient()
    mission_registry = JsonlMissionRegistry(str(tmp_path / "missions.jsonl"))
    producer = (
        EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="ma-gw")
        if store is not None
        else None
    )
    agent = MissionAgent(
        registry=registry,
        planner=planner,
        subagent_client=client,
        mission_registry=mission_registry,
        embodied_memory_producer=producer,
        embodied_runtime_mode="simulation" if (producer is not None or mission_memory_tools is not None) else None,
        mission_memory_tools=mission_memory_tools,
        mission_deliberation_limits=MissionDeliberationLimits(max_iterations=6),
    )
    now_iso = datetime.now(timezone.utc).isoformat()

    def readiness() -> dict[str, Any]:
        def ev(val: Any) -> dict[str, Any]:
            return {
                "value": val,
                "source": "test-readiness",
                "freshness": "fresh",
                "observed_at": now_iso,
                "evidence_id": "sha256:test",
            }

        return {
            "observations": {
                "admission_phase": ev("ready"),
                "admission_safe_state": ev("operational"),
                "reason_code": ev("ready"),
            },
            "robot_readiness": [
                {
                    "robot_id": "gazebo_turtlebot3",
                    "readiness": ev({
                        "status": "online",
                        "last_seen_at": now_iso,
                        "declared_capabilities": ["navigation", "recon"],
                        "state": {
                            "robot_state": {
                                "battery_percent": 90,
                                "pose": {"frame_id": "map", "x": -2.9, "y": 0.0, "yaw": 0.0},
                            }
                        },
                    }),
                }
            ],
        }

    gateway = MissionGateway(
        MissionGatewayConfig(host="127.0.0.1", port=0),
        mission_agent=agent,
        registry=registry,
        subagent_client=client,
        runtime_identity=identity,
        plan_readiness_provider=readiness,
        runtime_epoch="test-epoch",
    )
    return gateway, agent, fake_provider


def _start_blocking_run(
    run_manager: MissionRunManager,
    client: _BlockingSubagentClient,
    mission_id: str,
    *,
    command: str = "前往 (0.5, 0.5) 查看箱子",
) -> None:
    gate = threading.Event()
    client.gates[mission_id] = gate
    plan = MissionPlan(
        intent="recon",
        command=command,
        subtasks=[
            MissionSubtask(
                robot_id="gazebo_turtlebot3",
                command=command,
                floor=None,
                capability_required="navigation",
                target={"frame_id": "map", "pose": {"x": 0.5, "y": 0.5, "yaw": 0.0}},
            )
        ],
    )
    accepted = run_manager.submit_preplanned(
        plan,
        mission_id=mission_id,
        operator=DEFAULT_LOCAL_OPERATOR.to_dict(),
        artifact_id=f"art-{mission_id}",
        plan_digest="sha256:" + "a" * 64,
    )
    assert accepted["status"] == "accepted"
    # Wait briefly until the background worker has submitted the subtask and is running
    deadline = datetime.now(timezone.utc).timestamp() + 2.0
    while datetime.now(timezone.utc).timestamp() < deadline:
        info = run_manager.get(mission_id)
        if info.get("status") == "running" and mission_id in client.submitted_missions:
            break
        threading.Event().wait(0.01)


def test_preempt_and_preview_requires_verified_stop_settlement(tmp_path: Path) -> None:
    # 1) Unsettled stop (explicit wait_for_stop_settlement=False + default non-terminal cancel_requested) fails closed.
    client_stuck = _BlockingSubagentClient(cancel_unblocks=False)
    gw_stuck, _, provider_stuck = _gateway_stack(tmp_path / "stuck", subagent_client=client_stuck)
    events_stuck: list[StreamEvent] = []
    gw_stuck._event_bus.subscribe(events_stuck.append)

    try:
        _start_blocking_run(gw_stuck.mission_run_manager, client_stuck, "m-low-1")
        with pytest.raises(ValueError, match="settle_timeout_seconds"):
            gw_stuck.preempt_and_preview(
                "前往 (2.0, 1.5) 查看新火点",
                active_mission_id="m-low-1",
                settle_timeout_seconds=-1.0,
            )
        with pytest.raises(ValueError, match="settle_timeout_seconds"):
            gw_stuck.preempt_and_preview(
                "前往 (2.0, 1.5) 查看新火点",
                active_mission_id="m-low-1",
                settle_timeout_seconds=float("nan"),
            )
        with pytest.raises(ValueError, match="settle_timeout_seconds"):
            gw_stuck.preempt_and_preview(
                "前往 (2.0, 1.5) 查看新火点",
                active_mission_id="m-low-1",
                settle_timeout_seconds=True,  # type: ignore[arg-type]
            )

        res_unsettled = gw_stuck.preempt_and_preview(
            "别管那箱子了，赶紧去 (2.0, 1.5) 看看新冒烟火点",
            active_mission_id="m-low-1",
            settle_timeout_seconds=0.05,
            operator=DEFAULT_LOCAL_OPERATOR,
            wait_for_stop_settlement=lambda mid: False,
        )
        assert res_unsettled["status"] == "blocked"
        assert res_unsettled["reason_code"] == "preemption_stop_not_verified"
        assert res_unsettled["preempted_mission_id"] == "m-low-1"
        assert res_unsettled["preview_created"] is False
        assert provider_stuck.planning_calls == 0

        # Default verification (wait_for_stop_settlement=None) when cancel_requested never reaches terminal status
        res_default_unsettled = gw_stuck.preempt_and_preview(
            "赶紧去 (2.0, 1.5) 看看",
            active_mission_id="m-low-1",
            settle_timeout_seconds=0.06,
            operator=DEFAULT_LOCAL_OPERATOR,
        )
        assert res_default_unsettled["status"] == "blocked"
        assert res_default_unsettled["reason_code"] == "preemption_stop_not_verified"
        assert res_default_unsettled["preview_created"] is False
        assert provider_stuck.planning_calls == 0
        assert any(e.event_type == "mission.preemption_blocked" for e in events_stuck)
        assert not any(e.event_type == "mission.preempted" for e in events_stuck)
    finally:
        client_stuck.release_all()
        gw_stuck.mission_run_manager.shutdown(wait=True)

    # 2) Settled stop publishes mission.preempted and creates preview with supersedes_mission_id.
    client_ok = _BlockingSubagentClient(cancel_unblocks=True)
    gw_ok, _, provider_ok = _gateway_stack(tmp_path / "ok", subagent_client=client_ok)
    events_ok: list[StreamEvent] = []
    gw_ok._event_bus.subscribe(events_ok.append)

    try:
        _start_blocking_run(gw_ok.mission_run_manager, client_ok, "m-low-2")
        res_ok = gw_ok.preempt_and_preview(
            "别管那箱子了，赶紧去 (2.0, 1.5) 看看新火点",
            active_mission_id="m-low-2",
            settle_timeout_seconds=3.0,
            operator=DEFAULT_LOCAL_OPERATOR,
            target_robot="gazebo_turtlebot3",
        )
        assert res_ok["status"] == "preview_ready"
        assert res_ok["preview_created"] is True
        assert res_ok["preempted_mission_id"] == "m-low-2"
        assert res_ok["supersedes_mission_id"] == "m-low-2"
        assert res_ok["artifact_id"]
        assert provider_ok.planning_calls == 1
        preempted_events = [e for e in events_ok if e.event_type == "mission.preempted"]
        assert len(preempted_events) == 1
        assert preempted_events[0].mission_id == "m-low-2"
        assert preempted_events[0].payload["supersedes_mission_id"] == "m-low-2"
    finally:
        client_ok.release_all()
        gw_ok.mission_run_manager.shutdown(wait=True)


def test_preempt_and_preview_auto_resolves_single_active_run_and_blocks_ambiguous_multi_run(tmp_path: Path) -> None:
    client = _BlockingSubagentClient(cancel_unblocks=True)
    gw, _, provider = _gateway_stack(tmp_path, subagent_client=client)

    try:
        # 0 active runs -> clean preview with preempted_mission_id=None
        res_none = gw.preempt_and_preview(
            "前往 (2.0, 1.5) 侦察",
            operator=DEFAULT_LOCAL_OPERATOR,
        )
        assert res_none["status"] == "preview_ready"
        assert res_none["preview_created"] is True
        assert res_none["preempted_mission_id"] is None
        assert provider.planning_calls == 1

        # 1 active run -> auto-resolves active run ID via active_run_ids()
        _start_blocking_run(gw.mission_run_manager, client, "m-single-1")
        assert gw.mission_run_manager.active_run_ids() == ("m-single-1",)
        res_single = gw.preempt_and_preview(
            "前往 (2.0, 1.5) 改查新火点",
            settle_timeout_seconds=3.0,
            operator=DEFAULT_LOCAL_OPERATOR,
        )
        assert res_single["status"] == "preview_ready"
        assert res_single["preempted_mission_id"] == "m-single-1"
        assert res_single["supersedes_mission_id"] == "m-single-1"
        assert provider.planning_calls == 2

        # 2 active runs -> fail-closed ambiguous_active_missions_for_preemption without cancelling either
        _start_blocking_run(gw.mission_run_manager, client, "m-multi-1")
        _start_blocking_run(gw.mission_run_manager, client, "m-multi-2")
        assert set(gw.mission_run_manager.active_run_ids()) == {"m-multi-1", "m-multi-2"}
        prev_cancels = len(client.cancel_calls)
        res_multi = gw.preempt_and_preview(
            "前往 (2.0, 1.5) 改查新火点",
            operator=DEFAULT_LOCAL_OPERATOR,
        )
        assert res_multi["status"] == "blocked"
        assert res_multi["reason_code"] == "ambiguous_active_missions_for_preemption"
        assert set(res_multi["active_mission_ids"]) == {"m-multi-1", "m-multi-2"}
        assert res_multi["preview_created"] is False
        assert len(client.cancel_calls) == prev_cancels
        assert provider.planning_calls == 2
    finally:
        client.release_all()
        gw.mission_run_manager.shutdown(wait=True)


def test_zone_graph_belief_projection_and_route_blocked_loop_bypass_revision(tmp_path: Path) -> None:
    store = EmbodiedMemoryStore(
        tmp_path / "memory.jsonl",
        index_path=tmp_path / "index.sqlite",
        world_scope=_SCOPE,
    )
    resolver = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="resolver")
    svc = EntityMemoryService(store=store, resolver_producer=resolver, runtime_mode="simulation")
    pipeline = EntityExtractionPipeline(store=store, entity_memory=svc, runtime_mode="simulation")
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=_SCOPE)
    facade = MissionMemoryFacade(
        store=store,
        runtime_mode="simulation",
        entity_memory=svc,
        zone_graph=graph,
    )
    tools = MissionMemoryTools(facade)

    now_iso = datetime.now(timezone.utc).isoformat()
    _, blue_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-bypass-1",
        event_id="obs-blue-1",
        name="blue_supply_barrel",
        entity_kind="equipment",
        pose=(-2.2, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝色物资桶",
        observed_at=now_iso,
    )
    _, crate_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-bypass-1",
        event_id="obs-crate-1",
        name="rescue_crate_orange",
        entity_kind="equipment",
        pose=(-1.4, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝桶后面的橙色箱子",
        observed_at=now_iso,
    )

    class _BypassRevisionProvider:
        supports_plan_revision = True

        def __init__(self) -> None:
            self.step = 0
            self.seen_beliefs: list[dict[str, Any]] = []

        def chat_completion(
            self,
            messages: list[dict[str, Any]],
            model: str,
            *,
            tools: list[dict[str, Any]] | None = None,
            **_: Any,
        ) -> ChatCompletion:
            self.step += 1
            if self.step == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call-inspect-beliefs",
                            name="inspect_mission_state",
                            arguments={"kind": "environment_beliefs"},
                        )
                    ],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            if self.step == 2:
                for msg in messages:
                    content = str(msg.get("content", ""))
                    if "portal_east_south" in content and "belief_id" in content:
                        # Capture observed environment beliefs from deliberation observation payload
                        import json as _json
                        try:
                            payload = _json.loads(content)
                            pc = payload.get("planning_context", payload)
                            obs_list = pc.get("authoritative", {}).get("observations", [])
                            for obs in obs_list:
                                if obs.get("kind") == "environment_beliefs":
                                    self.seen_beliefs = obs.get("data", {}).get("environment_beliefs", [])
                        except Exception:
                            pass
                return ChatCompletion(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call-resolve-south",
                            name=RESOLVE_SEMANTIC_TARGET_TOOL,
                            arguments={
                                "portal_query": "东屋南门",
                                "relative_relation": "outside_entry",
                                "robot_pose": {"frame_id": "map", "x": -1.5, "y": 0.0, "yaw": 0.0},
                            },
                        )
                    ],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )

            south_belief = next(
                b for b in self.seen_beliefs
                if b.get("subject_id") == "portal_east_south" and b.get("kind") == "passage_open"
            )
            east_hazard_belief = next(
                b for b in self.seen_beliefs
                if b.get("subject_id") == "room_east_storage" and b.get("kind") == "hazard_level"
            )
            return ChatCompletion(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call-propose-bypass",
                        name="propose_task_graph",
                        arguments={
                            "intent": "recon",
                            "nodes": [
                                {
                                    "node_id": "bypass_east_south",
                                    "task_type": "navigation",
                                    "command": "北门受阻，改走东屋南门安全停靠点绕行查看",
                                    "robot_id": "gazebo_turtlebot3",
                                    "target": {
                                        "frame_id": "map",
                                        "entity_id": "portal_east_south",
                                        "pose": {"x": -0.85, "y": -1.2, "yaw": 0.0},
                                    },
                                    "capability_required": "navigation",
                                    "completion_goal": "抵达东屋南门外侧安全停靠点",
                                    "depends_on": [],
                                    "execution_mode": "parallel",
                                    "belief_assumptions": [
                                        {
                                            "belief_id": south_belief["belief_id"],
                                            "expected_value": True,
                                        },
                                        {
                                            "belief_id": east_hazard_belief["belief_id"],
                                            "expected_value": "none",
                                        },
                                    ],
                                }
                            ],
                            "knowledge_refs": [],
                        },
                    )
                ],
                usage=TokenUsage(20, 20, 40),
                model=model,
                finish_reason="tool_calls",
            )

    registry = RobotRegistry([
        RobotRegistryEntry(
            robot_id="gazebo_turtlebot3",
            base_url="http://gazebo-turtlebot3.local:8765",
            capabilities=("navigation", "recon"),
        )
    ])
    provider = _BypassRevisionProvider()
    agent = MissionAgent(
        registry=registry,
        planner=_make_planner(provider),
        subagent_client=_BlockingSubagentClient(),
        embodied_memory_producer=EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="ma-bypass"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=tools,
        mission_deliberation_limits=MissionDeliberationLimits(max_iterations=6),
    )

    # Verify lateral standoff targets & open portal entries in SemanticZoneGraph.list_standoff_targets()
    standoffs = agent._memory_grounded_targets("m-bypass-1")
    assert any(
        item.get("portal_id") == "portal_east_south"
        and item.get("zone_id") == "room_east_storage"
        for item in standoffs
    )
    rel_resolved = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {
            "anchor_name": "蓝桶",
            "relative_relation": "behind",
            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.0, "yaw": 0.0},
            "require_lateral_view": True,
        },
        access=MemoryAccessContext(
            mission_id="m-bypass-1",
            runtime_mode="simulation",
            requester_id="mission-agent",
            scopes=frozenset({"state.read"}),
        ),
    )
    assert rel_resolved["abstained"] is False
    assert rel_resolved["anchor_entity_id"] == blue_eid
    assert any(
        item.get("entity_id") == crate_eid and item.get("anchor_entity_id") == blue_eid
        for item in standoffs
    )
    lateral_plan = MissionPlan(
        intent="recon",
        command="去蓝桶后面的橙色箱子侧面查看",
        subtasks=[
            MissionSubtask(
                robot_id="gazebo_turtlebot3",
                command="前往蓝桶后面橙色箱子的侧向观测停靠位",
                floor=None,
                capability_required="navigation",
                target={
                    "frame_id": "map",
                    "entity_id": crate_eid,
                    "anchor_entity_id": blue_eid,
                    "pose": {
                        "x": rel_resolved["standoff_pose"]["x"],
                        "y": rel_resolved["standoff_pose"]["y"],
                        "yaw": rel_resolved["standoff_pose"]["yaw"],
                    },
                },
            )
        ],
    )
    assert validate_plan_target_binding(
        lateral_plan,
        state_snapshot={"robots": [], "memory_grounded_targets": standoffs},
    ) == []

    # Verify record_zone_belief_update validation and belief projection
    with pytest.raises(TypeError):
        agent.record_zone_belief_update(["not-an-observation"])  # type: ignore[list-item]
    for bad_ts in ("not-a-timestamp", "2026-12-10T09:00:00"):
        with pytest.raises(ValueError, match="observed_at"):
            agent.record_zone_belief_update([
                WorldStateObservation(
                    observation_id="obs-bad-ts",
                    subject_id="portal_east_north",
                    kind="passage_open",
                    value=False,
                    source="execution_monitor",
                    observed_at=bad_ts,
                    evidence_ids=("ev-bad",),
                    confidence=0.95,
                )
            ])

    # Older timestamp for same (subject_id, kind, source) must NOT overwrite a newer update.
    earlier_iso = "2020-01-01T00:00:00+00:00"
    agent.record_zone_belief_update([
        WorldStateObservation(
            observation_id="obs-north-blocked",
            subject_id="portal_east_north",
            kind="passage_open",
            value=False,
            source="execution_monitor",
            observed_at=now_iso,
            evidence_ids=("ev-north-blocked",),
            confidence=0.95,
        ),
        WorldStateObservation(
            observation_id="obs-north-old-open",
            subject_id="portal_east_north",
            kind="passage_open",
            value=True,
            source="execution_monitor",
            observed_at=earlier_iso,
            evidence_ids=("ev-north-old",),
            confidence=0.95,
        ),
    ])

    presence = {
        "gazebo_turtlebot3": {
            "online": True,
            "last_seen_at": now_iso,
            "state": {
                "robot_state": {
                    "battery_percent": 90,
                    "pose": {"frame_id": "map", "x": -1.5, "y": 0.0, "yaw": 0.0},
                }
            },
        }
    }
    snap_v1 = agent._build_mission_state_snapshot("m-bypass-1", presence)
    belief_by_key = {(b.subject_id, b.kind): b for b in snap_v1.environment_beliefs}
    assert belief_by_key[("portal_east_north", "passage_open")].status == "confirmed"
    assert belief_by_key[("portal_east_north", "passage_open")].value is False
    assert belief_by_key[("portal_east_south", "passage_open")].status == "confirmed"
    assert belief_by_key[("portal_east_south", "passage_open")].value is True
    assert belief_by_key[("room_east_storage", "hazard_level")].value == "none"

    initial_plan = MissionPlan(
        intent="recon",
        command="去东屋北门口看看，如果北门堵了就走安全备用入口绕行",
        subtasks=[
            MissionSubtask(
                node_id="task-1",
                robot_id="gazebo_turtlebot3",
                task_type="navigation",
                command="前往东屋北门口",
                floor=None,
                capability_required="navigation",
                target={
                    "frame_id": "map",
                    "entity_id": "portal_east_north",
                    "pose": {"x": -0.85, "y": 1.2, "yaw": 0.0},
                },
            )
        ],
    )
    current_graph = task_graph_from_mission_plan(
        initial_plan,
        mission_id="m-bypass-1",
        plan_id="m-bypass-1:plan:1",
        state_snapshot_id=snap_v1.snapshot_id,
        revision=1,
    )
    event = MissionExecutionEvent(
        event_id="ev-route-blocked-1",
        mission_id="m-bypass-1",
        event_type="route_blocked",
        evidence_id="ev-north-blocked",
        source_type="execution_monitor",
        observed_at=now_iso,
        robot_id="gazebo_turtlebot3",
        node_id="task-1",
        details={"blocked_portal_id": "portal_east_north"},
    )
    assert agent.mission_plan_revision_coordinator is not None
    rev_result = agent.mission_plan_revision_coordinator.coordinate(
        event=event,
        current_graph=current_graph,
        presence=presence,
        planner_context=MissionPlannerContext(
            mission_memory_reader=agent._mission_memory_reader("m-bypass-1"),
        ),
        snapshot_version=2,
        previous_snapshot_id=snap_v1.snapshot_id,
    )
    assert rev_result.status == "revised"
    assert rev_result.state_snapshot is not None
    rev_beliefs = {(b.subject_id, b.kind): b for b in rev_result.state_snapshot.environment_beliefs}
    assert rev_beliefs[("portal_east_north", "passage_open")].value is False
    assert rev_beliefs[("portal_east_south", "passage_open")].value is True
    assert rev_result.revised_task_graph is not None
    assert rev_result.revised_task_graph.revision == 2
    assert rev_result.revised_task_graph.supersedes_plan_id == "m-bypass-1:plan:1"
    revised_node = rev_result.revised_task_graph.nodes[0]
    assert revised_node.target.entity_id == "portal_east_south"
    assert revised_node.target.pose is not None
    assert revised_node.target.pose["x"] == -0.85
    assert revised_node.target.pose["y"] == -1.2
    assert validate_plan_target_binding(
        rev_result.deliberation_result.planning_result.plan,  # type: ignore[union-attr]
        state_snapshot={"robots": [], "memory_grounded_targets": standoffs},
    ) == []


def test_relative_anchor_noncollinear_beside_and_nonlateral_target_binding(tmp_path: Path) -> None:
    store = EmbodiedMemoryStore(
        tmp_path / "memory.jsonl",
        index_path=tmp_path / "index.sqlite",
        world_scope=_SCOPE,
    )
    resolver = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="resolver")
    svc = EntityMemoryService(store=store, resolver_producer=resolver, runtime_mode="simulation")
    pipeline = EntityExtractionPipeline(store=store, entity_memory=svc, runtime_mode="simulation")
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=_SCOPE)
    facade = MissionMemoryFacade(
        store=store,
        runtime_mode="simulation",
        entity_memory=svc,
        zone_graph=graph,
    )
    tools = MissionMemoryTools(facade)
    now_iso = datetime.now(timezone.utc).isoformat()
    _, blue_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-rel-bind",
        event_id="obs-blue",
        name="blue_supply_barrel",
        entity_kind="equipment",
        pose=(-2.2, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝色物资桶",
        observed_at=now_iso,
    )
    _, crate_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-rel-bind",
        event_id="obs-crate",
        name="rescue_crate_orange",
        entity_kind="equipment",
        pose=(-1.4, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝桶后面的橙色箱子",
        observed_at=now_iso,
    )
    _, side_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-rel-bind",
        event_id="obs-side",
        name="oxygen_tank_side",
        entity_kind="equipment",
        pose=(-2.2, 0.9, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝色物资桶旁边的氧气瓶",
        observed_at=now_iso,
    )

    access = MemoryAccessContext(
        mission_id="m-rel-bind",
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=frozenset({"state.read"}),
    )
    standoffs = facade.list_grounded_standoff_targets(access)
    snapshot = {"robots": [], "memory_grounded_targets": standoffs}

    # a) Non-collinear "behind" with require_lateral_view=True
    off_axis_behind = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {
            "anchor_name": "蓝桶",
            "relative_relation": "behind",
            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.35, "yaw": 0.0},
            "require_lateral_view": True,
        },
        access=access,
    )
    assert off_axis_behind["abstained"] is False
    assert off_axis_behind["entity_id"] == crate_eid
    assert off_axis_behind["anchor_entity_id"] == blue_eid
    assert validate_plan_target_binding(
        MissionPlan(
            intent="recon",
            command="去蓝桶后面的橙色箱子侧面查看",
            subtasks=[
                MissionSubtask(
                    robot_id="gazebo_turtlebot3",
                    command="侧向绕看蓝桶后面的橙色箱子",
                    floor=None,
                    capability_required="navigation",
                    target={
                        "frame_id": "map",
                        "entity_id": crate_eid,
                        "anchor_entity_id": blue_eid,
                        "pose": {
                            "x": off_axis_behind["standoff_pose"]["x"],
                            "y": off_axis_behind["standoff_pose"]["y"],
                            "yaw": off_axis_behind["standoff_pose"]["yaw"],
                        },
                    },
                )
            ],
        ),
        state_snapshot=snapshot,
    ) == []

    # b) "beside" with require_lateral_view=True and robot_pose
    beside_lat = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {
            "anchor_name": "蓝桶",
            "relative_relation": "beside",
            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.35, "yaw": 0.0},
            "require_lateral_view": True,
        },
        access=access,
    )
    assert beside_lat["abstained"] is False
    assert beside_lat["entity_id"] == side_eid
    assert beside_lat["anchor_entity_id"] == blue_eid
    assert validate_plan_target_binding(
        MissionPlan(
            intent="recon",
            command="去蓝桶旁边的氧气瓶侧面查看",
            subtasks=[
                MissionSubtask(
                    robot_id="gazebo_turtlebot3",
                    command="侧向查看蓝桶旁边的氧气瓶",
                    floor=None,
                    capability_required="navigation",
                    target={
                        "frame_id": "map",
                        "entity_id": side_eid,
                        "anchor_entity_id": blue_eid,
                        "pose": {
                            "x": beside_lat["standoff_pose"]["x"],
                            "y": beside_lat["standoff_pose"]["y"],
                            "yaw": beside_lat["standoff_pose"]["yaw"],
                        },
                    },
                )
            ],
        ),
        state_snapshot=snapshot,
    ) == []

    # c) "behind" with require_lateral_view=False, robot_pose supplied, anchor_entity_id retained
    non_lateral_behind = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {
            "anchor_name": "蓝桶",
            "relative_relation": "behind",
            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.35, "yaw": 0.0},
            "require_lateral_view": False,
        },
        access=access,
    )
    assert non_lateral_behind["abstained"] is False
    assert non_lateral_behind["entity_id"] == crate_eid
    assert non_lateral_behind["anchor_entity_id"] == blue_eid
    assert validate_plan_target_binding(
        MissionPlan(
            intent="recon",
            command="去蓝桶后面的橙色箱子查看",
            subtasks=[
                MissionSubtask(
                    robot_id="gazebo_turtlebot3",
                    command="前往蓝桶后面的橙色箱子停靠点",
                    floor=None,
                    capability_required="navigation",
                    target={
                        "frame_id": "map",
                        "entity_id": crate_eid,
                        "anchor_entity_id": blue_eid,
                        "pose": {
                            "x": non_lateral_behind["standoff_pose"]["x"],
                            "y": non_lateral_behind["standoff_pose"]["y"],
                            "yaw": non_lateral_behind["standoff_pose"]["yaw"],
                        },
                    },
                )
            ],
        ),
        state_snapshot=snapshot,
    ) == []


def test_deliberation_prompt_includes_colloquial_spatial_and_bypass_rules() -> None:
    robots = (
        RobotRegistryEntry(
            robot_id="gazebo_turtlebot3",
            base_url="http://gazebo-turtlebot3.local:8765",
            capabilities=("navigation",),
        ),
    )
    snapshot = MissionStateSnapshot(
        snapshot_id="snap-p1",
        mission_id="m-p1",
        version=1,
        captured_at=datetime.now(timezone.utc).isoformat(),
        robots=(),
    )
    req_with_memory = MissionDeliberationRequest(
        mission_id="m-p1",
        command="1号车去东屋北门口瞅一眼",
        planner_context=MissionPlannerContext(
            available_robots=robots,
            state_snapshot=snapshot.to_dict(),
            mission_memory_reader=lambda *_: {},
        ),
        state_snapshot=snapshot,
        iteration=1,
        history_queries_remaining=4,
    )
    prompt_with = build_deliberation_system_prompt(req_with_memory)
    assert "resolve_semantic_spatial_target" in prompt_with
    assert "query_semantic_zones" in prompt_with
    assert "require_lateral_view=true" in prompt_with
    assert "include_zone" in prompt_with and "exclude_zone" in prompt_with
    assert "request_clarification" in prompt_with
    assert "alternate_entry" in prompt_with
    assert "belief_assumptions" in prompt_with
    assert "escalate" in prompt_with
    assert "东屋北门口" not in prompt_with
    assert "蓝桶后面的橙色箱子" not in prompt_with

    req_without_memory = MissionDeliberationRequest(
        mission_id="m-p2",
        command="1号车去东屋北门口瞅一眼",
        planner_context=MissionPlannerContext(
            available_robots=robots,
            state_snapshot=snapshot.to_dict(),
            mission_memory_reader=None,
        ),
        state_snapshot=snapshot,
        iteration=1,
        history_queries_remaining=4,
    )
    prompt_without = build_deliberation_system_prompt(req_without_memory)
    assert "resolve_semantic_spatial_target" not in prompt_without
    assert "query_semantic_zones" not in prompt_without
    assert "escalate" in prompt_without


def test_preempt_and_preview_blocks_on_mismatched_active_mission_id_while_other_run_active(tmp_path: Path) -> None:
    client = _BlockingSubagentClient(cancel_unblocks=True)
    gateway, _agent, _ = _gateway_stack(tmp_path, provider=_ProposeCoordProvider(x=-1.5, y=0.0), subagent_client=client)
    try:
        _start_blocking_run(gateway.mission_run_manager, client, "run-alive-1")
        assert "run-alive-1" in client.submitted_missions
        assert "run-alive-1" in gateway.mission_run_manager.active_run_ids()

        blocked = gateway.preempt_and_preview(
            "紧急切换任务",
            active_mission_id="wrong-nonexistent-mission-id",
            settle_timeout_seconds=0.0,
            operator=DEFAULT_LOCAL_OPERATOR,
            target_robot="gazebo_turtlebot3",
        )
        assert blocked["status"] == "blocked"
        assert blocked["reason_code"] == "preemption_stop_not_verified"
        assert blocked["preview_created"] is False
    finally:
        client.release_all()


def test_plan_revision_enforces_target_binding_and_2d_validation(tmp_path: Path) -> None:
    class _UngroundedRevisionProvider(_ProposeCoordProvider):
        def chat_completion(
            self,
            messages: list[dict[str, Any]],
            model: str,
            *,
            tools: list[dict[str, Any]] | None = None,
            **kwargs: Any,
        ) -> ChatCompletion:
            self.calls += 1
            if self.calls == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(id="call-insp-1", name="inspect_mission_state", arguments={"kind": "environment_beliefs"})],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            if self.calls == 2:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(id="call-insp-2", name="inspect_mission_state", arguments={"kind": "fleet_state"})],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            resp = super().chat_completion(messages, model, tools=tools, **kwargs)
            if resp.tool_calls:
                node = resp.tool_calls[0].arguments["nodes"][0]
                node["command"] = "直接前往东屋南门"
                node["target"] = {
                    "frame_id": "map",
                    "portal_id": "portal_east_south",
                    "pose": {"x": 9.9, "y": -9.9, "yaw": 0.0},
                }
            return resp

    store = EmbodiedMemoryStore(str(tmp_path / "emem.jsonl"))
    resolver = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="resolver")
    svc = EntityMemoryService(store=store, resolver_producer=resolver, runtime_mode="simulation")
    pipeline = EntityExtractionPipeline(store=store, entity_memory=svc, runtime_mode="simulation")
    zg = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=_SCOPE)
    facade = MissionMemoryFacade(
        store=store,
        runtime_mode="simulation",
        entity_memory=svc,
        zone_graph=zg,
    )
    tools = MissionMemoryTools(facade)
    provider = _UngroundedRevisionProvider()
    gateway, agent, _ = _gateway_stack(
        tmp_path,
        provider=provider,
        mission_memory_tools=tools,
        store=store,
    )
    _ = gateway
    mid = "m-rev-bind"
    presence = agent.check_fleet_presence()
    assert agent.mission_plan_revision_coordinator is not None
    snap_v1 = agent._build_mission_state_snapshot(mid, presence)
    agent._record_mission_state_snapshot(snap_v1)
    init_plan = MissionPlan(
        intent="recon",
        command="去东屋北门看看",
        subtasks=[
            MissionSubtask(
                node_id="task-1",
                robot_id="gazebo_turtlebot3",
                task_type="navigation",
                command="前往东屋北门",
                floor=None,
                capability_required="navigation",
                target={"frame_id": "map", "entity_id": "portal_east_north", "pose": {"x": -0.85, "y": 1.2, "yaw": 0.0}},
            )
        ],
    )
    from dataclasses import replace
    from fireclaw_core.mission.task_graph import MissionTaskGraph

    base_graph = task_graph_from_mission_plan(init_plan, mission_id=mid, plan_id="plan-rev-bind-1", state_snapshot_id=snap_v1.snapshot_id, revision=1)
    base_graph = replace(
        base_graph,
        nodes=(replace(base_graph.nodes[0], exclusive_resources=("portal_east_north",)),),
    )
    _ = MissionTaskGraph
    assert agent.restore_active_task_graph(base_graph) == []
    initial_rev = base_graph.revision

    res = agent.handle_execution_event(
        MissionExecutionEvent(
            mission_id=mid,
            event_id="ev-rev-bind-1",
            event_type="route_blocked",
            evidence_id="evid-rev-bind-1",
            source_type="execution_monitor",
            robot_id="gazebo_turtlebot3",
            node_id="task-1",
            resource_id="portal_east_north",
            observed_at=datetime.now(timezone.utc).isoformat(),
            details={"blocked_portal_id": "portal_east_north"},
        )
    )
    assert provider.planning_calls >= 1
    assert res["status"] != "revised", f"unexpected revised: {res}"
    assert agent._active_task_graphs[mid].revision == initial_rev
    assert any(
        "portal_east_south" in str(err)
        or "standoff" in str(err)
        or "bound to an explicit coordinate" in str(err)
        for err in res.get("validation_errors", ())
    ), f"validation_errors={res.get('validation_errors')}"
