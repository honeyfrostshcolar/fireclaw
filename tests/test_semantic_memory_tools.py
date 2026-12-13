from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
    SpatialMemoryContext,
)
from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    QUERY_SEMANTIC_ZONES_TOOL,
    RESOLVE_SEMANTIC_TARGET_TOOL,
    MissionMemoryTools,
    mission_deliberation_memory_tool_schemas,
    mission_memory_tool_schemas,
)
from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlannerContext,
    MissionSubtask,
)
from fireclaw_core.mission.mission_state import MissionStateSnapshot
from fireclaw_core.mission.plan_artifact import validate_plan_target_binding
from fireclaw_core.planner.llm_planner import LLMMissionPlanner, build_mission_deliberation_tools
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from tests.test_semantic_zone_graph import SCOPE, _sample_spec


OBS_TS = "2026-12-10T08:00:00+00:00"
NOW_TS = "2026-12-10T08:05:00+00:00"


def _access(
    mission_id: str = "m-zone-1",
    *,
    scopes: frozenset[str] = frozenset({"state.read"}),
) -> MemoryAccessContext:
    return MemoryAccessContext(
        mission_id=mission_id,
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=scopes,
    )


def _record_entity(
    store: EmbodiedMemoryStore,
    pipeline: EntityExtractionPipeline,
    *,
    mission_id: str,
    event_id: str,
    name: str,
    entity_kind: str,
    pose: tuple[float, float, float],
    camera_pose: tuple[float, float, float] | None = None,
    description: str = "",
    observed_at: str = OBS_TS,
    sensitivity: str = "standard",
    properties: dict[str, Any] | None = None,
) -> tuple[str, str]:
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="rgb_cam")
    ent_payload: dict[str, Any] = {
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
        "attributes": {
            "description": description or name,
            "position_status": "grounded",
            **({"blocked": properties["blocked"]} if properties and "blocked" in properties else {}),
        },
    }
    payload: dict[str, Any] = {
        "observation_kind": "rgb_vlm_scene",
        "authority": "advisory",
        "position_status": "grounded",
        "entities": [ent_payload],
    }
    if camera_pose is not None:
        payload["camera_pose"] = {
            "frame_id": "map",
            "x": camera_pose[0],
            "y": camera_pose[1],
            "z": camera_pose[2],
        }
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
        sensitivity=sensitivity,
        pose=SpatialMemoryContext(
            frame_id="map",
            x=camera_pose[0] if camera_pose is not None else pose[0],
            y=camera_pose[1] if camera_pose is not None else pose[1],
            z=camera_pose[2] if camera_pose is not None else pose[2],
            uncertainty_radius_m=0.05,
        ),
        payload=payload,
    )
    report = pipeline.process_observation(event)
    assert not report.issues
    assert len(report.entity_ids) == 1
    return event.event_id, report.entity_ids[0]


def _build_stack(
    tmp_path: Path,
    *,
    with_world: bool = True,
    with_graph: bool = True,
) -> tuple[
    EmbodiedMemoryStore,
    EntityMemoryService,
    EntityExtractionPipeline,
    MissionMemoryFacade,
    MissionMemoryTools,
]:
    scope = SCOPE if with_world else None
    store = EmbodiedMemoryStore(
        tmp_path / "memory.jsonl",
        index_path=tmp_path / "index.sqlite",
        world_scope=scope,
    )
    resolver = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="resolver")
    svc = EntityMemoryService(store=store, resolver_producer=resolver, runtime_mode="simulation")
    pipeline = EntityExtractionPipeline(store=store, entity_memory=svc, runtime_mode="simulation")
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE) if with_graph else None
    facade = MissionMemoryFacade(
        store=store,
        runtime_mode="simulation",
        entity_memory=svc,
        zone_graph=graph,
    )
    return store, svc, pipeline, facade, MissionMemoryTools(facade)


def test_semantic_zone_tools_schema_and_facade_execution(tmp_path: Path) -> None:
    _, _, _, facade, tools = _build_stack(tmp_path)

    all_schemas = {s["function"]["name"]: s for s in mission_memory_tool_schemas()}
    delib_schemas = {s["function"]["name"]: s for s in mission_deliberation_memory_tool_schemas()}
    tool_schemas = {s["function"]["name"]: s for s in tools.tool_schemas()}

    for name in (QUERY_SEMANTIC_ZONES_TOOL, RESOLVE_SEMANTIC_TARGET_TOOL):
        assert name in all_schemas
        assert name in delib_schemas
        assert name in tool_schemas
        schema = delib_schemas[name]
        assert schema["function"]["parameters"]["additionalProperties"] is False
        assert schema["x-fireclaw"]["read_only"] is True
        assert schema["x-fireclaw"]["advisory_only"] is True
        assert schema["x-fireclaw"]["can_trigger_robot_action"] is False

    ctx = _access("m-zone-1")
    zres = tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"zone_query": "东屋"}, access=ctx)
    assert zres["advisory_only"] is True
    assert zres["requires_current_state_revalidation"] is True
    assert zres["safety"]["can_authorize_action"] is False
    assert zres["abstained"] is False
    assert zres["frame_id"] == "map"
    assert zres["zones"][0]["zone_id"] == "room_east_storage"
    assert {p["portal_id"] for p in zres["portals"]} == {"portal_east_north", "portal_east_south"}

    all_zres = tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {}, access=ctx)
    assert {z["zone_id"] for z in all_zres["zones"]} == {"corridor_west", "room_east_storage"}
    assert {p["portal_id"] for p in all_zres["portals"]} == {"portal_east_north", "portal_east_south"}

    tres = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {"portal_query": "东屋北门口", "relative_relation": "outside_entry"},
        access=ctx,
    )
    assert tres["abstained"] is False
    assert tres["advisory_only"] is True
    assert tres["requires_current_state_revalidation"] is True
    assert tres["safety"]["can_authorize_action"] is False
    assert tres["standoff_pose"]["frame_id"] == "map"
    assert tres["standoff_pose"]["x"] == -0.85

    standoffs = facade.list_grounded_standoff_targets(ctx)
    assert any(item.get("portal_id") == "portal_east_north" for item in standoffs)
    assert any(item.get("zone_id") == "room_east_storage" for item in standoffs)


def test_missing_spatial_target_prompts_a_scoped_observed_name_lookup(tmp_path: Path) -> None:
    store, _, pipeline, _, tools = _build_stack(tmp_path)
    ctx = _access()
    name = "坐在地上的人"
    _, entity_id = _record_entity(
        store, pipeline, mission_id=ctx.mission_id, event_id="observed-person",
        name=name, entity_kind="unknown", pose=(2.0, 0.5, 0.2),
    )

    args = {"target_description": "伤员"}
    broad = tools.execute(RESOLVE_SEMANTIC_TARGET_TOOL, args, access=ctx)
    assert broad["abstention_reason"] == "target_not_found"
    assert not broad.get("standoff_pose")
    assert "include_zone" in broad["hint"]

    args["include_zone"] = "东屋"
    scoped = tools.execute(RESOLVE_SEMANTIC_TARGET_TOOL, args, access=ctx)
    assert scoped["abstention_reason"] == "target_not_found"
    assert scoped["observed_entities_in_zone"][0]["canonical_name"] == name
    assert "observed_entities_in_zone" in scoped["hint"]

    args["target_description"] = name
    resolved = tools.execute(RESOLVE_SEMANTIC_TARGET_TOOL, args, access=ctx)
    assert resolved["entity_id"] == entity_id


def test_facade_syncs_local_and_world_entities_into_zone_graph_and_respects_stale(tmp_path: Path) -> None:
    store, svc, pipeline, _, tools = _build_stack(tmp_path)

    # Prior mission left a shared-world debris obstacle blocking portal_east_north.
    blk_ev, blk_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-prior",
        event_id="obs-blk-prior",
        name="collapse_debris_block",
        entity_kind="obstacle",
        pose=(0.05, 1.15, 0.1),
        camera_pose=(-0.9, 1.15, 0.2),
        description="北门坍塌障碍",
    )
    # Current mission observed blue barrel + orange crate behind it in corridor_west.
    blue_ev, _ = _record_entity(
        store,
        pipeline,
        mission_id="m-cur",
        event_id="obs-blue",
        name="blue_supply_barrel",
        entity_kind="equipment",
        pose=(-2.2, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝色物资桶",
    )
    crate_ev, crate_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-cur",
        event_id="obs-crate",
        name="rescue_crate_orange",
        entity_kind="equipment",
        pose=(-1.4, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝桶后面的橙色箱子",
    )
    # Restricted fire entity in room_east_storage must stay hidden without restricted scope.
    fire_ev, _ = _record_entity(
        store,
        pipeline,
        mission_id="m-cur",
        event_id="obs-fire-res",
        name="east_fire_spot",
        entity_kind="fire_source",
        pose=(2.0, 0.0, 0.2),
        sensitivity="restricted",
    )

    ctx_standard = _access("m-cur", scopes=frozenset({"state.read"}))
    z_std = tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"zone_query": "东屋"}, access=ctx_standard)
    by_portal = {p["portal_id"]: p for p in z_std["portals"]}
    assert by_portal["portal_east_north"]["status"] == "blocked"
    assert z_std["zones"][0]["hazard_level"] == "none"
    assert fire_ev not in z_std["evidence_event_ids"]
    assert blk_ev in z_std["evidence_event_ids"]
    assert blue_ev in z_std["evidence_event_ids"]
    assert crate_ev in z_std["evidence_event_ids"]

    blocked_portal = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {"portal_query": "东屋北门", "relative_relation": "outside_entry"},
        access=ctx_standard,
    )
    assert blocked_portal["abstained"] is True
    assert blocked_portal["portal_status"] == "blocked"
    assert blocked_portal["alternate_entry"]["portal_id"] == "portal_east_south"

    rel_target = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {
            "anchor_name": "蓝桶",
            "relative_relation": "behind",
            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.0, "yaw": 0.0},
            "require_lateral_view": True,
        },
        access=ctx_standard,
    )
    assert rel_target["abstained"] is False
    assert rel_target["entity_id"] == crate_eid
    assert rel_target["standoff_pose"]["frame_id"] == "map"

    # Privileged caller sees restricted fire_source -> room_east_storage reflects active fire.
    ctx_priv = _access("m-cur", scopes=frozenset({"state.read", "memory.restricted.read"}))
    z_priv = tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"zone_query": "东屋"}, access=ctx_priv)
    assert z_priv["zones"][0]["hazard_level"] == "fire"
    assert fire_ev in z_priv["evidence_event_ids"]

    # Marking the prior obstacle stale reopens portal_east_north automatically on next read.
    svc.mark_entity_stale(
        mission_id="m-prior",
        entity_id=blk_eid,
        reason="clear_view_revisit_miss_x2",
        observed_at=NOW_TS,
    )
    reopened = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {"portal_query": "东屋北门", "relative_relation": "outside_entry"},
        access=ctx_standard,
    )
    assert reopened["abstained"] is False
    assert reopened["portal_id"] == "portal_east_north"
    assert reopened["standoff_pose"]["x"] == -0.85


def test_facade_zone_graph_lifecycle_abstention_and_strict_validation(tmp_path: Path) -> None:
    store, svc, _, facade, tools = _build_stack(tmp_path, with_graph=False)
    ctx = _access("m-unconfigured")

    # Unconfigured zone_graph returns safe advisory abstention envelopes.
    z_unconf = tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"zone_query": "东屋"}, access=ctx)
    assert z_unconf["abstained"] is True
    assert z_unconf["abstention_reason"] == "semantic_zone_graph_not_configured"
    assert z_unconf["advisory_only"] is True
    assert z_unconf["requires_current_state_revalidation"] is True
    assert z_unconf["safety"]["can_authorize_action"] is False

    r_unconf = tools.execute(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        {"portal_query": "东屋北门", "relative_relation": "outside_entry"},
        access=ctx,
    )
    assert r_unconf["abstained"] is True
    assert r_unconf["abstention_reason"] == "semantic_zone_graph_not_configured"
    assert r_unconf["advisory_only"] is True
    assert r_unconf["requires_current_state_revalidation"] is True

    # Empty entity_memory + no zone_graph preserves exact [] result.
    assert facade.list_grounded_standoff_targets(ctx) == []

    # When BOTH entity_memory and zone_graph are None -> RuntimeError.
    facade_bare = MissionMemoryFacade(store=store, runtime_mode="simulation", entity_memory=None, zone_graph=None)
    with pytest.raises(RuntimeError, match="Entity Memory"):
        facade_bare.list_grounded_standoff_targets(ctx)

    # Validation checks on set_zone_graph.
    with pytest.raises(ValueError, match="SemanticZoneGraph"):
        facade_bare.set_zone_graph("not-a-graph")  # type: ignore[arg-type]

    other_spec = _sample_spec()
    other_spec.pop("world_scope")
    wrong_scope = SemanticZoneGraph.from_mapping(
        other_spec,
        world_scope=SCOPE.__class__("other-env", "loop-fire-rescue-v1", "v1", "map", "team"),
    )
    with pytest.raises(ValueError, match="world_scope"):
        facade_bare.set_zone_graph(wrong_scope)

    # With zone_graph set and entity_memory=None, list_grounded_standoff_targets succeeds without RuntimeError.
    valid_graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    facade_bare.set_zone_graph(valid_graph)
    assert facade_bare.zone_graph is valid_graph
    bare_standoffs = facade_bare.list_grounded_standoff_targets(ctx)
    assert any(item.get("portal_id") == "portal_east_north" for item in bare_standoffs)

    facade_bare.set_zone_graph(None)
    assert facade_bare.zone_graph is None

    # Strict schema / argument validation errors on MissionMemoryTools.execute.
    facade.set_zone_graph(valid_graph)
    with pytest.raises(ValueError, match="Unknown"):
        tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"unknown_arg": "x"}, access=ctx)
    with pytest.raises(ValueError, match="Unknown"):
        tools.execute(RESOLVE_SEMANTIC_TARGET_TOOL, {"bad_field": 1}, access=ctx)
    with pytest.raises(ValueError, match="map"):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "robot_pose": {"frame_id": "odom", "x": 0.0, "y": 0.0}},
            access=ctx,
        )
    with pytest.raises(ValueError):
        tools.execute(QUERY_SEMANTIC_ZONES_TOOL, {"zone_query": ""}, access=ctx)
    with pytest.raises(ValueError, match="Unknown"):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "robot_pose": {"x": 0.0, "y": 0.0, "extra": 1}},
            access=ctx,
        )
    with pytest.raises(ValueError):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "include_zone": []},
            access=ctx,
        )
    with pytest.raises(ValueError):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "include_zone": [None]},
            access=ctx,
        )
    with pytest.raises(ValueError):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "exclude_zone": ["东屋", None]},
            access=ctx,
        )
    with pytest.raises(ValueError):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "entity_kind": "not_a_kind"},
            access=ctx,
        )

    # Facade without world_scope still syncs mission-local entities into attached zone_graph.
    local_store, _, local_pipeline, _, local_tools = _build_stack(tmp_path / "local", with_world=False)
    _record_entity(
        local_store,
        local_pipeline,
        mission_id="m-local-only",
        event_id="obs-local-fire",
        name="local_fire",
        entity_kind="fire_source",
        pose=(2.0, 0.0, 0.1),
    )
    local_res = local_tools.execute(
        QUERY_SEMANTIC_ZONES_TOOL,
        {"zone_query": "东屋"},
        access=_access("m-local-only"),
    )
    assert local_res["zones"][0]["hazard_level"] == "fire"


def test_grounded_standoff_targets_dedup_precedence_and_blocked_filtering(tmp_path: Path) -> None:
    store, _, pipeline, facade, _ = _build_stack(tmp_path)

    # 1) Entity outside zones at (10.0, 0.0) with camera pose at (9.25, 0.0) so
    # entity_memory observation-camera standoff and zone_graph geometric standoff
    # land on the exact same 5-tuple (eid, None, None, 9.25, 0.0): observation_camera_pose wins.
    _, out_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-dedup",
        event_id="obs-out",
        name="outer_supply_crate",
        entity_kind="equipment",
        pose=(10.0, 0.0, 0.2),
        camera_pose=(9.25, 0.0, 0.2),
        description="外围物资箱",
    )
    # 2) Obstacle blocking portal_east_north + fire inside room_east_storage.
    _record_entity(
        store,
        pipeline,
        mission_id="m-dedup",
        event_id="obs-blk",
        name="debris_block",
        entity_kind="obstacle",
        pose=(0.0, 1.2, 0.1),
    )
    _record_entity(
        store,
        pipeline,
        mission_id="m-dedup",
        event_id="obs-fire",
        name="east_fire",
        entity_kind="fire_source",
        pose=(2.0, 0.0, 0.1),
    )

    targets = facade.list_grounded_standoff_targets(_access("m-dedup"))
    out_matches = [t for t in targets if t.get("entity_id") == out_eid]
    assert len(out_matches) == 1
    assert out_matches[0]["standoff_pose"]["source"] == "observation_camera_pose"

    all_ids = {t.get("entity_id") for t in targets}
    assert "portal_east_north" not in all_ids
    assert "room_east_storage" not in all_ids
    assert "portal_east_south" in all_ids
    assert "corridor_west" in all_ids


def test_grounded_standoff_targets_respects_include_world_memory_false_with_zone_graph(tmp_path: Path) -> None:
    store, _, pipeline, facade, _ = _build_stack(tmp_path)
    _, world_crate_id = _record_entity(
        store,
        pipeline,
        mission_id="m-prior-world",
        event_id="obs-world-crate",
        name="world_supply_crate",
        entity_kind="equipment",
        pose=(6.0, 0.0, 0.2),
        camera_pose=(5.25, 0.0, 0.2),
        description="跨任务物资箱",
    )
    _record_entity(
        store,
        pipeline,
        mission_id="m-prior-world",
        event_id="obs-world-blk",
        name="world_debris_block",
        entity_kind="obstacle",
        pose=(0.0, 1.2, 0.1),
    )
    _record_entity(
        store,
        pipeline,
        mission_id="m-prior-world",
        event_id="obs-world-fire",
        name="world_east_fire",
        entity_kind="fire_source",
        pose=(2.0, 0.0, 0.1),
    )
    _, local_crate_id = _record_entity(
        store,
        pipeline,
        mission_id="m-cur-local",
        event_id="obs-local-crate",
        name="local_supply_crate",
        entity_kind="equipment",
        pose=(-2.2, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="本任务物资箱",
    )

    local_only = facade.list_grounded_standoff_targets(
        _access("m-cur-local"),
        include_world_memory=False,
    )
    local_only_ids = {t.get("entity_id") for t in local_only}
    assert local_crate_id in local_only_ids
    assert world_crate_id not in local_only_ids
    # Shared-world obstacle/fire from m-prior-world must not leak into zone_graph when include_world_memory=False.
    assert "portal_east_north" in local_only_ids
    assert "room_east_storage" in local_only_ids

    with_world = facade.list_grounded_standoff_targets(
        _access("m-cur-local"),
        include_world_memory=True,
    )
    with_world_ids = {t.get("entity_id") for t in with_world}
    assert world_crate_id in with_world_ids
    assert "portal_east_north" not in with_world_ids
    assert "room_east_storage" not in with_world_ids

    with pytest.raises(ValueError, match="include_world_memory"):
        facade.list_grounded_standoff_targets(
            _access("m-cur-local"),
            include_world_memory="false",  # type: ignore[arg-type]
        )


def test_deliberation_rejects_malformed_zone_filter_element_without_crashing(tmp_path: Path) -> None:
    store, _, _, _, tools = _build_stack(tmp_path)

    class BadFilterThenAnswerProvider:
        def __init__(self) -> None:
            self.step = 0

        def chat_completion(self, messages, model, *, tools=None, **_) -> ChatCompletion:
            self.step += 1
            if self.step == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(
                        id="call-bad-filter",
                        name=RESOLVE_SEMANTIC_TARGET_TOOL,
                        arguments={"target_description": "箱子", "include_zone": [None]},
                    )],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            return ChatCompletion(
                content="",
                tool_calls=[ToolCall(
                    id="call-ans",
                    name="answer_operator",
                    arguments={"message": "过滤参数无效，需要进一步确认目标区域。"},
                )],
                usage=TokenUsage(10, 10, 20),
                model=model,
                finish_reason="tool_calls",
            )

    agent = MissionAgent(
        registry=RobotRegistry([]),
        planner=LLMMissionPlanner(provider=BadFilterThenAnswerProvider(), model_id="test-model"),
        embodied_memory_producer=EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="ma-bad-filter"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=tools,
        mission_deliberation_limits=MissionDeliberationLimits(max_iterations=4),
    )
    reader = agent._mission_memory_reader("m-bad-filter")
    snapshot = MissionStateSnapshot(
        snapshot_id="snap-bad-filter",
        mission_id="m-bad-filter",
        version=1,
        captured_at=NOW_TS,
        robots=(),
    )
    assert agent.mission_deliberation_runtime is not None
    result = agent.mission_deliberation_runtime.deliberate(
        mission_id="m-bad-filter",
        command="去箱子那边看看",
        state_snapshot=snapshot,
        planner_context=MissionPlannerContext(
            state_snapshot=snapshot.to_dict(),
            mission_memory_reader=reader,
        ),
    )
    assert result.status == "answered"
    assert result.attempts[0].outcome == "rejected"
    assert result.attempts[0].reason_code == "mission_memory_read_denied"


def test_mission_agent_and_deliberation_dispatch_semantic_zone_tools(tmp_path: Path) -> None:
    store, _, pipeline, facade, tools = _build_stack(tmp_path)
    _record_entity(
        store,
        pipeline,
        mission_id="m-sem-delib",
        event_id="obs-b",
        name="blue_supply_barrel",
        entity_kind="equipment",
        pose=(-2.2, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝色物资桶",
    )
    _, crate_eid = _record_entity(
        store,
        pipeline,
        mission_id="m-sem-delib",
        event_id="obs-c",
        name="rescue_crate_orange",
        entity_kind="equipment",
        pose=(-1.4, 0.0, 0.2),
        camera_pose=(-2.9, 0.0, 0.2),
        description="蓝桶后面的橙色箱子",
    )

    provider_tool_names: list[set[str]] = []
    final_user_messages: list[str] = []

    class FakeProvider:
        def __init__(self) -> None:
            self.step = 0

        def chat_completion(
            self,
            messages: list[dict[str, Any]],
            model: str,
            *,
            tools: list[dict[str, Any]] | None = None,
            **_: Any,
        ) -> ChatCompletion:
            self.step += 1
            if tools:
                provider_tool_names.append({t["function"]["name"] for t in tools})
            if self.step == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(
                        id="call-zone",
                        name=QUERY_SEMANTIC_ZONES_TOOL,
                        arguments={"zone_query": "西走廊"},
                    )],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            if self.step == 2:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(
                        id="call-resolve",
                        name=RESOLVE_SEMANTIC_TARGET_TOOL,
                        arguments={
                            "anchor_name": "蓝桶",
                            "relative_relation": "behind",
                            "robot_pose": {"frame_id": "map", "x": -2.9, "y": 0.0, "yaw": 0.0},
                            "require_lateral_view": True,
                        },
                    )],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            final_user_messages.extend(
                str(m.get("content", "")) for m in messages if m.get("role") == "user"
            )
            return ChatCompletion(
                content="",
                tool_calls=[ToolCall(
                    id="call-ans",
                    name="answer_operator",
                    arguments={"message": "已定位蓝桶后面的橙色箱子及侧向观测点（需现势传感器复核）。"},
                )],
                usage=TokenUsage(10, 10, 20),
                model=model,
                finish_reason="tool_calls",
            )

    agent = MissionAgent(
        registry=RobotRegistry([]),
        planner=LLMMissionPlanner(provider=FakeProvider(), model_id="test-model"),
        embodied_memory_producer=EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="ma-sem"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=tools,
        mission_deliberation_limits=MissionDeliberationLimits(max_iterations=5),
    )

    reader = agent._mission_memory_reader("m-sem-delib")
    assert reader is not None
    default_names = {t["function"]["name"] for t in build_mission_deliberation_tools(MissionPlannerContext())}
    assert QUERY_SEMANTIC_ZONES_TOOL not in default_names
    assert RESOLVE_SEMANTIC_TARGET_TOOL not in default_names

    exposed_names = {
        t["function"]["name"]
        for t in build_mission_deliberation_tools(MissionPlannerContext(mission_memory_reader=reader))
    }
    assert {QUERY_SEMANTIC_ZONES_TOOL, RESOLVE_SEMANTIC_TARGET_TOOL}.issubset(exposed_names)

    grounded = agent._memory_grounded_targets("m-sem-delib")
    assert any(item.get("portal_id") == "portal_east_north" for item in grounded)
    bound_plan = MissionPlan(
        intent="recon",
        command="去东屋北门口看看",
        subtasks=[
            MissionSubtask(
                robot_id="gazebo_turtlebot3",
                command="前往东屋北门口外侧安全停靠点",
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
    assert validate_plan_target_binding(bound_plan, {"robots": [], "memory_grounded_targets": grounded}) == []

    snapshot = MissionStateSnapshot(
        snapshot_id="snap-sem-1",
        mission_id="m-sem-delib",
        version=1,
        captured_at=NOW_TS,
        robots=(),
    )
    assert agent.mission_deliberation_runtime is not None
    result = agent.mission_deliberation_runtime.deliberate(
        mission_id="m-sem-delib",
        command="去蓝桶后面的箱子看看",
        state_snapshot=snapshot,
        planner_context=MissionPlannerContext(
            state_snapshot=snapshot.to_dict(),
            mission_memory_reader=reader,
        ),
    )
    assert result.status == "answered"
    assert [obs.kind for obs in result.observations] == ["mission_memory_query", "mission_memory_query"]
    assert result.observations[0].data["zones"][0]["zone_id"] == "corridor_west"
    assert result.observations[1].data["abstained"] is False
    assert result.observations[1].data["entity_id"] == crate_eid
    assert result.observations[1].data["advisory_only"] is True
    assert provider_tool_names
    assert {QUERY_SEMANTIC_ZONES_TOOL, RESOLVE_SEMANTIC_TARGET_TOOL}.issubset(provider_tool_names[0])
    assert any(crate_eid in content for content in final_user_messages)

    resolve_schema = next(
        t["function"]
        for t in mission_deliberation_memory_tool_schemas()
        if t["function"]["name"] == RESOLVE_SEMANTIC_TARGET_TOOL
    )
    assert "[]" in resolve_schema["parameters"]["properties"]["include_zone"]["description"]
    with pytest.raises(ValueError, match="omit"):
        tools.execute(
            RESOLVE_SEMANTIC_TARGET_TOOL,
            {"target_description": "箱子", "include_zone": []},
            access=_access("m-sem-delib"),
        )
