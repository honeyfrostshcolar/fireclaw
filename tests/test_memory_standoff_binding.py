"""Tests for auditable memory standoff derivation, target binding, and preview sync."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR, OperatorContext
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
    SpatialMemoryContext,
)
from fireclaw_core.memory.entity_memory import (
    EntityMemoryService,
    ExtractedEntityMention,
    FireClawEntity,
)
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
    compute_entity_standoff_pose,
)
from fireclaw_core.memory.mission_memory_tools import (
    LOCATE_ENTITY_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.reconciliation import EmbodiedMemoryReconciler
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.mission.mission_memory import MissionMemoryStore
from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding
from fireclaw_core.mission.runtime_identity import GatewayRuntimeIdentity
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.model_catalog import ModelCatalog, ModelDescriptor
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime


WORLD = WorldMemoryScope("sim-world", "hall-rgbd-v1", "rev-1", "map", "rescue-team")
OBS_TS = "2026-12-09T09:00:00+00:00"
NOW_TS = "2026-12-09T09:01:00+00:00"


class _FakeSubagentClient:
    def __init__(self) -> None:
        self.calls: list[tuple[RobotRegistryEntry, dict[str, Any]]] = []
        self.presence_results: dict[str, dict[str, Any]] = {}

    def submit_task(self, entry: RobotRegistryEntry, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((entry, dict(kwargs)))
        return {
            "status": "accepted",
            "task_id": f"task-{entry.robot_id}",
            "session_id": kwargs.get("session_id"),
            "robot_id": entry.robot_id,
        }

    def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
        return {"status": "running", "robot_id": entry.robot_id, "task_id": task_id}

    def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        return self.presence_results.get(
            entry.robot_id,
            {
                "robot_id": entry.robot_id,
                "online": True,
                "last_seen_at": OBS_TS,
                "state": {
                    "robot_state": {
                        "battery_percent": 92,
                        "current_floor": 1,
                        "localization": {
                            "frame_id": "map",
                            "pose": {"x": -2.0, "y": -0.5, "yaw": 0.0},
                        },
                    },
                    "environment_state": {"reachable_floors": [1]},
                    "task_capacity": {"available_execution_slots": 1},
                    "emergency_stop": {"active": False},
                },
            },
        )


def _memory_stack(tmp_path: Path, *, with_world: bool = True):
    scope = WORLD if with_world else None
    store = EmbodiedMemoryStore(tmp_path / "embodied_events.jsonl", world_scope=scope)
    service = EntityMemoryService(
        store=store,
        runtime_mode="simulation",
        resolver_producer=EmbodiedMemoryProducer(
            store,
            producer_type="entity_resolver",
            producer_id="resolver",
        ),
        operator_producer=EmbodiedMemoryProducer(
            store,
            producer_type="approval_runtime",
            producer_id="operator",
        ),
    )
    facade = MissionMemoryFacade(store=store, entity_memory=service, runtime_mode="simulation")
    tools = MissionMemoryTools(facade)
    return store, service, facade, tools


def _record_grounded_observation(
    store: EmbodiedMemoryStore,
    service: EntityMemoryService,
    *,
    mission_id: str,
    robot_id: str,
    event_id: str,
    name: str,
    description: str,
    entity_pose: tuple[float, float, float],
    camera_pose: tuple[float, float, float] | None,
    blocked: bool = False,
) -> tuple[str, str]:
    cam_payload = (
        {
            "frame_id": "map",
            "x": camera_pose[0],
            "y": camera_pose[1],
            "z": 0.14,
            "yaw": camera_pose[2],
        }
        if camera_pose is not None
        else None
    )
    spatial_cam = (
        SpatialMemoryContext(
            frame_id="map",
            x=camera_pose[0],
            y=camera_pose[1],
            z=0.14,
            uncertainty_radius_m=0.05,
        )
        if camera_pose is not None
        else None
    )
    event = EmbodiedMemoryProducer(
        store,
        producer_type="perception",
        producer_id=f"{robot_id}-camera",
    ).record_event(
        mission_id=mission_id,
        event_id=event_id,
        event_type="observation",
        source_type="vision",
        runtime_mode="simulation",
        observed_at=OBS_TS,
        robot_id=robot_id,
        sensor_id="rgbd_front",
        evidence_kind="sensor_evidence",
        confidence=0.92,
        pose=spatial_cam,
        payload={
            "summary": description,
            "camera_pose": cam_payload,
            "entities": [{"name": name, "description": description}],
        },
    )
    attrs: dict[str, Any] = {
        "description": description,
        "model_id": name,
        "pose_grounding_source": "depth_aligned_backprojection",
    }
    if blocked:
        attrs["blocked"] = True
    mention = ExtractedEntityMention(
        name=name,
        entity_kind="equipment",
        observation_event_id=event.event_id,
        confidence=0.92,
        pose=SpatialMemoryContext(
            frame_id="map",
            x=entity_pose[0],
            y=entity_pose[1],
            z=entity_pose[2],
            uncertainty_radius_m=0.08,
        ),
        attributes=attrs,
    )
    resolved = service.record_mention(
        mission_id=mission_id,
        mention=mention,
        extractor_method_id="sim_vlm_depth",
        robot_id=robot_id,
    )
    return event.event_id, resolved.entity.entity_id


def _operator() -> OperatorContext:
    return OperatorContext(
        operator_id=DEFAULT_LOCAL_OPERATOR.operator_id,
        role="operator",
        control_scopes={"plan.preview", "plan.confirm", "missions.write", "state.read"},
    )


def _registry(robot_ids: tuple[str, ...]) -> RobotRegistry:
    return RobotRegistry([
        RobotRegistryEntry(
            robot_id=rid,
            base_url=f"http://{rid}.local:8765",
            capabilities=("navigation", "victim_search"),
        )
        for rid in robot_ids
    ])


def _readiness(robot_ids: tuple[str, ...]) -> dict[str, Any]:
    def ev(val: Any) -> dict[str, Any]:
        return {
            "value": val,
            "source": "test-readiness",
            "freshness": "fresh",
            "observed_at": NOW_TS,
            "evidence_id": "sha256:test-readiness",
        }

    return {
        "observations": {
            "admission_phase": ev("ready"),
            "admission_safe_state": ev("operational"),
            "reason_code": ev("ready"),
        },
        "robot_readiness": [
            {
                "robot_id": rid,
                "readiness": ev({
                    "status": "online",
                    "last_seen_at": NOW_TS,
                    "declared_capabilities": ["navigation", "victim_search"],
                }),
            }
            for rid in robot_ids
        ],
    }


def _navigation_subtask(*, robot_id: str, command: str, target: dict[str, Any]) -> MissionSubtask:
    return MissionSubtask(
        robot_id=robot_id,
        command=command,
        floor=None,
        capability_required="navigation",
        execution_group=0,
        node_id="inspect_target",
        task_type="navigation",
        target=target,
        completion_goal="抵达目标周围并拍摄确认帧",
        completion_contract={
            "task_type": "navigation",
            "risk_level": "medium",
            "success_criteria": ["arrived_at_standoff"],
            "result_evidence": ["navigation_terminal_state"],
        },
        belief_requirements=[],
    )


def _make_standoff_planner(provider: Any, tmp_path: Path) -> LLMMissionPlanner:
    catalog_path = tmp_path / "standoff-catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "default_model": "fake-standoff-llm",
                "models": [
                    {
                        "id": "fake-standoff-llm",
                        "name": "Fake Standoff LLM",
                        "provider": "fake",
                        "context_window": 65536,
                        "max_tokens": 3072,
                        "supports_tools": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    catalog = ModelCatalog(catalog_path)
    runtime = SimpleProviderRuntime(provider, "fake-standoff-llm", catalog=catalog)
    return LLMMissionPlanner(provider_runtime=runtime, model_id="fake-standoff-llm")


def _make_standoff_llm_provider(*, query_name: str, target_robot: str) -> Any:
    """Two-step deterministic provider: first queries locate_entity, then acts on standoff_pose or abstains."""

    class _Provider:
        def __init__(self) -> None:
            self.turn = 0
            self.tool_names_seen: list[str] = []

        def chat_completion(
            self,
            messages: list[dict[str, Any]],
            model: str,
            *,
            tools: list[dict[str, Any]] | None = None,
            temperature: float = 0.0,
            max_tokens: int = 4096,
            seed: int | None = None,
            tool_choice: str | None = None,
        ) -> ChatCompletion:
            del model, temperature, max_tokens, seed, tool_choice
            if tools:
                self.tool_names_seen = [
                    str(item.get("function", {}).get("name") or "") for item in tools
                ]
            self.turn += 1
            usage = TokenUsage(prompt_tokens=100, completion_tokens=40, total_tokens=140)
            if self.turn == 1:
                return ChatCompletion(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_locate_1",
                            name=LOCATE_ENTITY_TOOL,
                            arguments={"name": query_name},
                        )
                    ],
                    usage=usage,
                    model="fake-standoff-llm",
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
            locate_data = memory_obs[-1] if memory_obs else {}
            candidates = list(locate_data.get("locations") or locate_data.get("candidates") or [])
            if locate_data.get("abstained") or not candidates:
                return ChatCompletion(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_answer_abstain",
                            name="answer_operator",
                            arguments={
                                "message": "目标在记忆中仅剩 stale 过时记录，已停止派遣物理导航，请重新现场探测。"
                            },
                        )
                    ],
                    usage=usage,
                    model="fake-standoff-llm",
                    finish_reason="tool_calls",
                )

            cand = candidates[0]
            standoff = cand["standoff_pose"]
            return ChatCompletion(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="call_propose_standoff",
                        name="propose_task_graph",
                        arguments={
                            "intent": "recon",
                            "nodes": [
                                {
                                    "node_id": "move_to_remembered_standoff",
                                    "robot_id": target_robot,
                                    "task_type": "navigation",
                                    "command": f"控制 {target_robot} 前往 {cand['canonical_name']} 安全观测停靠点",
                                    "target": {
                                        "frame_id": "map",
                                        "entity_id": cand["entity_id"],
                                        "pose": {
                                            "x": float(standoff["x"]),
                                            "y": float(standoff["y"]),
                                            "yaw": float(standoff["yaw"]),
                                        },
                                    },
                                    "capability_required": "navigation",
                                    "completion_goal": "到达记忆实体周围安全观测停靠点",
                                    "depends_on": [],
                                    "belief_assumptions": [],
                                }
                            ],
                        },
                    )
                ],
                usage=usage,
                model="fake-standoff-llm",
                finish_reason="tool_calls",
            )

    return _Provider()


def test_compute_entity_standoff_pose_camera_reuse_ray_standoff_and_rejections(tmp_path: Path) -> None:
    store, service, _, _ = _memory_stack(tmp_path, with_world=False)

    # 1) Distance within [0.40, 1.25] m reuses observation_camera_pose directly.
    ev_close, eid_close = _record_grounded_observation(
        store,
        service,
        mission_id="m-close",
        robot_id="gazebo_turtlebot3",
        event_id="obs-close",
        name="红色灭火器",
        description="大厅红色灭火器",
        entity_pose=(-0.75, -0.72, 0.22),
        camera_pose=(-1.65, -0.72, 0.0),
    )
    events = {ev.event_id: ev for ev in store.list_events()}
    ent_close = service.get_entity(mission_id="m-close", entity_id=eid_close)
    assert ent_close is not None
    standoff_close = compute_entity_standoff_pose(ent_close, events)
    assert standoff_close is not None
    assert standoff_close["source"] == "observation_camera_pose"
    assert standoff_close["x"] == pytest.approx(-1.65, abs=1e-4)
    assert standoff_close["y"] == pytest.approx(-0.72, abs=1e-4)
    assert standoff_close["yaw"] == pytest.approx(0.0, abs=1e-4)
    assert standoff_close["distance_to_entity_m"] == pytest.approx(0.90, abs=1e-3)
    assert standoff_close["observation_event_id"] == ev_close
    assert standoff_close["advisory_only"] is True

    # 2) Long ray (> 1.25 m) places standoff ~0.85 m back along object->camera ray.
    _, eid_far = _record_grounded_observation(
        store,
        service,
        mission_id="m-far",
        robot_id="gazebo_turtlebot3",
        event_id="obs-far",
        name="红色伤员标记",
        description="A室门口观测到的灭火器",
        entity_pose=(1.20, -1.35, 0.22),
        camera_pose=(-0.95, -1.35, 0.0),
    )
    events = {ev.event_id: ev for ev in store.list_events()}
    ent_far = service.get_entity(mission_id="m-far", entity_id=eid_far)
    assert ent_far is not None
    standoff_far = compute_entity_standoff_pose(ent_far, events, preferred_distance_m=0.85)
    assert standoff_far is not None
    assert standoff_far["source"] == "observation_ray_standoff"
    assert standoff_far["x"] == pytest.approx(0.35, abs=1e-3)
    assert standoff_far["y"] == pytest.approx(-1.35, abs=1e-3)
    assert standoff_far["distance_to_entity_m"] == pytest.approx(0.85, abs=1e-3)

    # 3) Invalid cases: too close (<0.40 m), stale entity, non-map frame, missing camera pose.
    _, eid_too_close = _record_grounded_observation(
        store,
        service,
        mission_id="m-close-fail",
        robot_id="gazebo_turtlebot3",
        event_id="obs-too-close",
        name="过近物体",
        description="距离小于0.4m",
        entity_pose=(0.0, 0.0, 0.2),
        camera_pose=(-0.25, 0.0, 0.0),
    )
    events = {ev.event_id: ev for ev in store.list_events()}
    ent_too_close = service.get_entity(mission_id="m-close-fail", entity_id=eid_too_close)
    assert ent_too_close is not None
    assert compute_entity_standoff_pose(ent_too_close, events) is None

    service.mark_entity_stale(
        mission_id="m-close",
        entity_id=eid_close,
        reason="visibility_clear_view_miss",
        observed_at=NOW_TS,
    )
    ent_stale = service.get_entity(mission_id="m-close", entity_id=eid_close)
    assert ent_stale is not None
    assert compute_entity_standoff_pose(ent_stale, events) is None

    odom_entity = FireClawEntity(
        entity_id="ent-odom",
        mission_id="m-odom",
        runtime_mode="simulation",
        entity_kind="equipment",
        canonical_name="odom-obj",
        aliases=("odom-obj",),
        status="candidate",
        first_seen_at=OBS_TS,
        last_seen_at=OBS_TS,
        observation_count=1,
        mention_event_ids=("m-1",),
        observation_event_ids=(ev_close,),
        tracking_keys=(),
        evidence_source_ids=(),
        confidence_min=0.9,
        confidence_max=0.9,
        latest_confidence=0.9,
        current_pose=SpatialMemoryContext(frame_id="odom", x=1.0, y=2.0),
        location_history=(),
        attributes=(),
    )
    assert compute_entity_standoff_pose(odom_entity, events) is None


def test_facade_locate_query_world_and_standoff_targets_filter_stale_and_blocked(tmp_path: Path) -> None:
    store, service, facade, _ = _memory_stack(tmp_path, with_world=True)
    _, active_eid = _record_grounded_observation(
        store,
        service,
        mission_id="prior-r1-mission",
        robot_id="gazebo_turtlebot3",
        event_id="obs-r1-extinguisher",
        name="红色灭火器",
        description="fire_extinguisher_red near hall",
        entity_pose=(-0.75, -0.72, 0.22),
        camera_pose=(-1.65, -0.72, 0.0),
    )
    _, blocked_eid = _record_grounded_observation(
        store,
        service,
        mission_id="prior-r1-mission",
        robot_id="gazebo_turtlebot3",
        event_id="obs-r1-blocked",
        name="橙色救援箱",
        description="rescue_crate_orange hard blocked barrier",
        entity_pose=(0.20, -1.65, 0.17),
        camera_pose=(-0.80, -1.65, 0.0),
        blocked=True,
    )
    service.record_interaction_update(
        mission_id="prior-r1-mission",
        entity_id=blocked_eid,
        properties_updates={"blocked": True, "passable": False},
        task_history_entry={"outcome": "blocked", "note": "navigation collision"},
        observed_at=OBS_TS,
        robot_id="gazebo_turtlebot3",
    )
    _, stale_eid = _record_grounded_observation(
        store,
        service,
        mission_id="prior-r1-mission",
        robot_id="gazebo_turtlebot3",
        event_id="obs-r1-stale",
        name="黄色危化桶",
        description="hazmat_drum_yellow old location",
        entity_pose=(1.50, 1.35, 0.23),
        camera_pose=(0.45, 1.35, 0.0),
    )
    service.mark_entity_stale(
        mission_id="prior-r1-mission",
        entity_id=stale_eid,
        reason="visibility_clear_view_miss",
        observed_at=NOW_TS,
    )

    # Different mission reading from shared world memory sees standoff_pose on active entity only.
    access = MemoryAccessContext(
        mission_id="new-r2-mission",
        runtime_mode="simulation",
        requester_id="operator",
        scopes=frozenset({"state.read"}),
    )
    located = facade.locate_entity(access, name="红色灭火器")
    assert located["count"] == 1
    assert located["abstained"] is False
    assert located["locations"][0]["entity_id"] == active_eid
    assert located["locations"][0]["standoff_pose"]["x"] == pytest.approx(-1.65, abs=1e-4)

    world_page = facade.query_world_entities(access, name="红色灭火器")
    assert len(world_page["entities"]) == 1
    assert world_page["entities"][0]["standoff_pose"]["y"] == pytest.approx(-0.72, abs=1e-4)

    # Stale entity returns abstained=True with zero candidates (even when queried explicitly).
    stale_located = facade.locate_entity(access, name="黄色危化桶")
    assert stale_located["count"] == 0
    assert stale_located["abstained"] is True
    assert stale_located["locations"] == []

    # Grounded standoff target list excludes both stale and blocked=True entities.
    standoff_targets = facade.list_grounded_standoff_targets(access)
    returned_ids = {item["entity_id"] for item in standoff_targets}
    assert returned_ids == {active_eid}
    assert blocked_eid not in returned_ids
    assert stale_eid not in returned_ids
    assert standoff_targets[0]["memory_scope"] == "shared_world"


def test_validate_plan_target_binding_accepts_memory_standoff_and_rejects_violations(tmp_path: Path) -> None:
    store, service, facade, _ = _memory_stack(tmp_path, with_world=True)
    _, active_eid = _record_grounded_observation(
        store,
        service,
        mission_id="m-nav",
        robot_id="gazebo_turtlebot3",
        event_id="obs-nav-1",
        name="红色灭火器",
        description="fire_extinguisher_red",
        entity_pose=(-0.75, -0.72, 0.22),
        camera_pose=(-1.65, -0.72, 0.0),
    )
    _, stale_eid = _record_grounded_observation(
        store,
        service,
        mission_id="m-nav",
        robot_id="gazebo_turtlebot3",
        event_id="obs-nav-stale",
        name="旧危化桶",
        description="old hazmat drum",
        entity_pose=(1.50, 1.35, 0.23),
        camera_pose=(0.45, 1.35, 0.0),
    )
    service.mark_entity_stale(
        mission_id="m-nav",
        entity_id=stale_eid,
        reason="visibility_clear_view_miss",
        observed_at=NOW_TS,
    )

    access = MemoryAccessContext(
        mission_id="m-nav",
        runtime_mode="simulation",
        requester_id="operator",
        scopes=frozenset({"state.read"}),
    )
    memory_targets = facade.list_grounded_standoff_targets(access)
    snapshot = {"robots": [], "memory_grounded_targets": memory_targets}
    coord_free_cmd = "让 gazebo_turtlebot3 前往刚才记住的红色灭火器周围查看，确认目前状态。"

    # 1) Valid entity_id + standoff pose + standoff yaw passes with zero numbers in command.
    good_plan = MissionPlan(
        intent="recon",
        command=coord_free_cmd,
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="前往红色灭火器安全观测停靠点",
                target={
                    "frame_id": "map",
                    "entity_id": active_eid,
                    "pose": {"x": -1.65, "y": -0.72, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(good_plan, snapshot) == []

    # 2) Also valid by alias match even when entity_id is omitted and yaw defaults to 0.0.
    non_zero_standoff_target = {
        **memory_targets[0],
        "standoff_pose": {**memory_targets[0]["standoff_pose"], "x": -1.70, "y": 1.10, "yaw": 0.45},
    }
    alias_snapshot = {"robots": [], "memory_grounded_targets": [non_zero_standoff_target]}
    alias_default_yaw_plan = MissionPlan(
        intent="recon",
        command="去红色灭火器附近核对状态",
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="前往红色灭火器周围查看",
                target={
                    "frame_id": "map",
                    "pose": {"x": -1.70, "y": 1.10, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(alias_default_yaw_plan, alias_snapshot) == []
    # Exact non-zero facing yaw from standoff_pose also passes.
    alias_facing_yaw_plan = MissionPlan(
        intent="recon",
        command="去红色灭火器附近核对状态",
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="前往红色灭火器周围查看",
                target={
                    "frame_id": "map",
                    "pose": {"x": -1.70, "y": 1.10, "yaw": 0.45},
                },
            )
        ],
    )
    assert validate_plan_target_binding(alias_facing_yaw_plan, alias_snapshot) == []

    # 3) Negative control: arbitrary ungrounded heading yaw=1.23 rejected.
    bad_yaw_plan = MissionPlan(
        intent="recon",
        command="去红色灭火器附近核对状态",
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="前往红色灭火器周围查看",
                target={
                    "frame_id": "map",
                    "entity_id": active_eid,
                    "pose": {"x": -1.70, "y": 1.10, "yaw": 1.23},
                },
            )
        ],
    )
    assert any("memory standoff yaw" in err for err in validate_plan_target_binding(bad_yaw_plan, alias_snapshot))

    # 4) Negative control: raw entity center (-0.75, -0.72) instead of standoff (-1.65, -0.72) rejected.
    center_collision_plan = MissionPlan(
        intent="recon",
        command=coord_free_cmd,
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="直接压向物体中心",
                target={
                    "frame_id": "map",
                    "entity_id": active_eid,
                    "pose": {"x": -0.75, "y": -0.72, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(center_collision_plan, snapshot)

    # 5) Negative control: LLM-invented unrelated coordinates (3.0, 4.0) rejected.
    invented_plan = MissionPlan(
        intent="recon",
        command=coord_free_cmd,
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="胡乱编造坐标",
                target={
                    "frame_id": "map",
                    "entity_id": active_eid,
                    "pose": {"x": 3.0, "y": 4.0, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(invented_plan, snapshot)

    # 6) Negative control: vague command like "随便找个地方停下" rejected even with matching pose.
    vague_plan = MissionPlan(
        intent="recon",
        command="随便去红色灭火器旁边找个位置",
        subtasks=good_plan.subtasks,
    )
    assert validate_plan_target_binding(vague_plan, snapshot)

    # 7) Negative control: stale entity removed from active standoff targets cannot be dispatched.
    stale_plan = MissionPlan(
        intent="recon",
        command="去旧危化桶附近核实",
        subtasks=[
            _navigation_subtask(
                robot_id="gazebo_turtlebot3",
                command="前往旧危化桶",
                target={
                    "frame_id": "map",
                    "entity_id": stale_eid,
                    "pose": {"x": 0.45, "y": 1.35, "yaw": 0.0},
                },
            )
        ],
    )
    assert validate_plan_target_binding(stale_plan, snapshot)
    assert validate_plan_target_binding(good_plan, {"robots": []})


def test_mission_agent_deliberate_preview_memory_standoff_end_to_end_and_stale_abstain(tmp_path: Path) -> None:
    store, service, _, tools = _memory_stack(tmp_path, with_world=True)
    _, ext_eid = _record_grounded_observation(
        store,
        service,
        mission_id="prior-recon",
        robot_id="gazebo_turtlebot3",
        event_id="obs-e2e-1",
        name="红色灭火器",
        description="fire_extinguisher_red",
        entity_pose=(-0.75, -0.72, 0.22),
        camera_pose=(-1.65, -0.72, 0.0),
    )

    registry = _registry(("gazebo_turtlebot3",))
    provider_ok = _make_standoff_llm_provider(query_name="红色灭火器", target_robot="gazebo_turtlebot3")
    planner_ok = _make_standoff_planner(provider_ok, tmp_path)
    client = _FakeSubagentClient()
    presence = {"gazebo_turtlebot3": client.check_presence(registry.enabled_entries()[0])}
    agent = MissionAgent(
        registry=registry,
        planner=planner_ok,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(str(tmp_path / "missions.jsonl")),
        mission_memory=MissionMemoryStore(tmp_path / "mission_memory.jsonl"),
        mission_memory_tools=tools,
        embodied_memory_producer=EmbodiedMemoryProducer(
            store,
            producer_type="mission_agent",
            producer_id="mission-agent-1",
        ),
        embodied_runtime_mode="simulation",
        operator=_operator(),
    )

    res_ok = agent.deliberate_preview(
        "让 gazebo_turtlebot3 前往刚才记住的红色灭火器周围查看，确认目前状态。",
        mission_id="mission-standoff-ok",
        presence=presence,
        available_robot_ids={"gazebo_turtlebot3"},
        operator_context=_operator(),
    )
    assert LOCATE_ENTITY_TOOL in provider_ok.tool_names_seen
    assert res_ok.status == "proposed"
    assert res_ok.planning_result is not None
    assert res_ok.planning_result.plan is not None
    subtask = res_ok.planning_result.plan.subtasks[0]
    assert subtask.target["entity_id"] == ext_eid
    assert subtask.target["pose"]["x"] == pytest.approx(-1.65, abs=1e-4)
    assert subtask.target["pose"]["y"] == pytest.approx(-0.72, abs=1e-4)

    # Mark stale -> deliberate_preview locates stale memory -> planner abstains with zero nav plan.
    service.mark_entity_stale(
        mission_id="prior-recon",
        entity_id=ext_eid,
        reason="visibility_clear_view_miss",
        observed_at=NOW_TS,
    )
    provider_stale = _make_standoff_llm_provider(query_name="红色灭火器", target_robot="gazebo_turtlebot3")
    agent_stale = MissionAgent(
        registry=registry,
        planner=_make_standoff_planner(provider_stale, tmp_path),
        subagent_client=_FakeSubagentClient(),
        mission_registry=JsonlMissionRegistry(str(tmp_path / "missions2.jsonl")),
        mission_memory=MissionMemoryStore(tmp_path / "mission_memory2.jsonl"),
        mission_memory_tools=tools,
        embodied_memory_producer=EmbodiedMemoryProducer(
            store,
            producer_type="mission_agent",
            producer_id="mission-agent-2",
        ),
        embodied_runtime_mode="simulation",
        operator=_operator(),
    )
    res_stale = agent_stale.deliberate_preview(
        "让 gazebo_turtlebot3 前往刚才记住的红色灭火器周围查看。",
        mission_id="mission-standoff-stale",
        presence=presence,
        available_robot_ids={"gazebo_turtlebot3"},
        operator_context=_operator(),
    )
    assert res_stale.status == "answered"
    assert res_stale.planning_result is not None
    assert res_stale.planning_result.status == "answered"
    assert res_stale.planning_result.plan is None
    assert "stale" in res_stale.message.lower()


def test_mission_gateway_preview_syncs_world_memory_and_confirms_cross_robot_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, service, _, tools = _memory_stack(tmp_path, with_world=True)
    robot_ids = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")
    registry = _registry(robot_ids)
    subagent_client = _FakeSubagentClient()

    profile = tmp_path / "active-profile.toml"
    profile.write_text("[robot]\nrobot_id = 'gazebo_turtlebot3'\n", encoding="utf-8")
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    identity = GatewayRuntimeIdentity.create(
        runtime_mode="simulation",
        active_profile_path=profile,
        profile_sha256=digest,
        robot_id="gazebo_turtlebot3",
    )

    provider = _make_standoff_llm_provider(
        query_name="红色伤员标记",
        target_robot="gazebo_turtlebot3_2",
    )
    agent = MissionAgent(
        registry=registry,
        planner=_make_standoff_planner(provider, tmp_path),
        subagent_client=subagent_client,
        mission_registry=JsonlMissionRegistry(str(tmp_path / "gw_missions.jsonl")),
        mission_memory=MissionMemoryStore(tmp_path / "gw_mission_memory.jsonl"),
        mission_memory_tools=tools,
        embodied_memory_producer=EmbodiedMemoryProducer(
            store,
            producer_type="mission_agent",
            producer_id="gw-mission-agent",
        ),
        embodied_runtime_mode="simulation",
    )
    reconciler = EmbodiedMemoryReconciler(
        destination=store,
        state_path=tmp_path / "reconcile.jsonl",
        runtime_mode="simulation",
    )
    gateway = MissionGateway(
        MissionGatewayConfig(host="127.0.0.1", port=0),
        mission_agent=agent,
        registry=registry,
        subagent_client=subagent_client,
        memory_reconciler=reconciler,
        runtime_identity=identity,
        plan_readiness_provider=lambda: _readiness(robot_ids),
    )

    # Simulate R1's observation arriving into [world_memory] right when preview runs its pre-plan sync.
    synced_robots: list[str] = []

    def _fake_sync_robot_memory(mission_id: str, robot_id: str, **kwargs: Any) -> dict[str, Any]:
        del mission_id, kwargs
        synced_robots.append(robot_id)
        if robot_id == "gazebo_turtlebot3" and not service.list_entities(mission_id="r1-room-a"):
            _record_grounded_observation(
                store,
                service,
                mission_id="r1-room-a",
                robot_id="gazebo_turtlebot3",
                event_id="obs-r1-casualty",
                name="红色伤员标记",
                description="casualty_marker_red inside room A",
                entity_pose=(2.25, -1.35, 0.21),
                camera_pose=(0.45, -1.35, 0.0),
            )
        return {"status": "synced", "robot_id": robot_id}

    monkeypatch.setattr(gateway, "sync_robot_memory", _fake_sync_robot_memory)
    gateway.start()
    try:
        client = MissionGatewayClient(
            gateway.base_url,
            allow_plaintext_loopback=True,
        )
        preview = client.preview_mission(
            "让 gazebo_turtlebot3_2 去刚才 gazebo_turtlebot3 发现的红色伤员标记周围复核，不用给定坐标。",
        )
        assert preview["status"] == "preview_ready"
        assert set(synced_robots) == set(robot_ids)
        step = preview["steps"][0]
        assert step["robot_id"] == "gazebo_turtlebot3_2"
        # Camera at (0.45, -1.35) looking at (2.25, -1.35) (1.80 m > 1.25 m) -> standoff ~0.85 m back at x=1.40.
        pose = step["target"]["pose"]
        assert pose["x"] == pytest.approx(1.40, abs=1e-2)
        assert pose["y"] == pytest.approx(-1.35, abs=1e-2)
        assert math.isclose(float(pose["yaw"]), 0.0, abs_tol=1e-3)

        confirmed = client.confirm_plan(preview, operator_confirmed=True)
        assert confirmed["status"] in {"accepted", "completed", "dispatched", "succeeded", "queued"}
        deadline = time.monotonic() + 2.0
        while not subagent_client.calls and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(subagent_client.calls) >= 1
        dispatched_entry, dispatched_kwargs = subagent_client.calls[-1]
        assert dispatched_entry.robot_id == "gazebo_turtlebot3_2"
        stask = dispatched_kwargs["structured_task"]
        target_dict = stask["target"] if isinstance(stask, dict) else stask.target
        dispatched_pose = target_dict["pose"]
        assert dispatched_pose["x"] == pytest.approx(1.40, abs=1e-2)
        assert dispatched_pose["y"] == pytest.approx(-1.35, abs=1e-2)
    finally:
        gateway.stop()
