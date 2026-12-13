from __future__ import annotations

from types import SimpleNamespace

import pytest

from fireclaw_core.memory.embodied_memory import SpatialMemoryContext
from fireclaw_core.memory.entity_memory import FireClawEntity
from fireclaw_core.memory.semantic_zone_graph import (
    SemanticPortalSpec,
    SemanticZoneGraph,
    SemanticZoneMap,
    SemanticZoneSpec,
    point_in_polygon,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.world_state_belief import WorldStateBeliefBuilder


SCOPE = WorldMemoryScope("fireclaw-eval", "loop-fire-rescue-v1", "v1", "map", "team")


def _sample_spec() -> dict:
    return {
        "world_scope": SCOPE.to_dict(),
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


def _ent(
    entity_id: str,
    name: str,
    kind: str,
    x: float,
    y: float,
    *,
    status: str = "active",
    ts: str = "2026-12-10T08:00:00+00:00",
    desc: str = "",
    uncertainty_radius_m: float = 0.15,
    frame_id: str = "map",
    properties: dict | None = None,
):
    merged_props = {"model_id": name}
    if properties:
        merged_props.update(properties)
    return SimpleNamespace(
        entity_id=entity_id,
        canonical_name=name,
        aliases=(),
        entity_kind=kind,
        status=status,
        current_pose=SimpleNamespace(
            frame_id=frame_id,
            x=x,
            y=y,
            z=0.2,
            uncertainty_radius_m=uncertainty_radius_m,
        ),
        last_seen_at=ts,
        properties=merged_props,
        attributes=({"description": desc},) if desc else (),
        observation_event_ids=("obs-1",),
        mention_event_ids=("men-1",),
    )


def test_failed_target_lookup_lists_observed_names_in_the_requested_zone() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    graph.sync_entities([
        _ent("seated-person", "坐在地上的人", "unknown", 2.4, -0.6, status="candidate"),
        _ent("other-person", "站立的人", "unknown", -2.0, 0.2),
        _ent("old-person", "坐着的人", "unknown", 2.6, -0.6, status="stale"),
    ])

    result = graph.resolve_spatial_target(target_description="伤员", include_zone="东屋")
    assert result["abstained"] is True
    assert result["abstention_reason"] == "target_not_found"
    assert "standoff_pose" not in result and "entity_id" not in result
    assert result["observed_entities_in_zone"] == [
        {"canonical_name": "坐在地上的人", "entity_kind": "unknown", "zone_id": "room_east_storage"}
    ]

    fallback = graph.resolve_spatial_target(target_description="伤员", zone_query="东屋")
    assert fallback["resolution_fallback"] == "zone_entry_standoff"
    assert fallback["observed_entities_in_zone"] == result["observed_entities_in_zone"]
    resolved = graph.resolve_spatial_target(target_description="坐在地上的人", include_zone="东屋")
    assert resolved["entity_id"] == "seated-person"
    assert resolved["entity_kind"] == "unknown"
    assert resolved["standoff_pose"]["frame_id"] == "map"


def test_zone_containment_portal_blocking_and_alternate_bypass() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    portal_res = graph.resolve_spatial_target(portal_query="东屋北门口", relative_relation="outside_entry")
    assert portal_res["abstained"] is False
    assert portal_res["portal_id"] == "portal_east_north"
    assert portal_res["standoff_pose"]["x"] == -0.85
    assert portal_res["advisory_only"] is True
    assert portal_res["requires_current_state_revalidation"] is True
    assert portal_res["frame_id"] == "map"

    blocker = _ent("ent-blk", "collapse_debris_block", "obstacle", 0.05, 1.15)
    graph.sync_entities([blocker])
    blocked_res = graph.resolve_spatial_target(portal_query="东屋北门", relative_relation="outside_entry")
    assert blocked_res["portal_status"] == "blocked"
    assert blocked_res["abstained"] is True
    assert blocked_res["alternate_entry"]["portal_id"] == "portal_east_south"
    assert blocked_res["alternate_entry"]["standoff_pose"]["x"] == -0.85
    assert blocked_res["advisory_only"] is True
    assert blocked_res["requires_current_state_revalidation"] is True

    beliefs = {obs.subject_id: obs for obs in graph.to_belief_observations()}
    assert beliefs["portal_east_north"].value is False
    assert beliefs["portal_east_south"].value is True


def test_relative_behind_anchor_and_lateral_standoff_safety() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    blue = _ent("ent-blue", "blue_supply_barrel", "equipment", -2.2, 0.0, desc="蓝色物资桶")
    crate_behind = _ent("ent-crate", "rescue_crate_orange", "equipment", -1.4, 0.0, desc="蓝桶后面的橙色箱子")
    graph.sync_entities([blue, crate_behind])

    rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert rel["abstained"] is False
    assert rel["entity_id"] == "ent-crate"
    assert rel["advisory_only"] is True
    assert rel["requires_current_state_revalidation"] is True
    pose = rel["standoff_pose"]
    assert pose["frame_id"] == "map"
    assert graph.find_zone_for_pose(pose["x"], pose["y"]) is not None
    # Lateral pose maintains safe >= 0.55 m clearance from crate center (-1.4, 0.0)
    dx = pose["x"] - (-1.4)
    dy = pose["y"] - 0.0
    assert (dx * dx + dy * dy) ** 0.5 >= 0.55


def test_ambiguity_triggers_abstention_and_zone_filter_resolves() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    c1 = _ent("ent-r1", "hidden_red_crate", "equipment", -2.0, -1.0, desc="红色储物箱")
    c2 = _ent("ent-r2", "hidden_red_crate", "equipment", 2.0, 0.5, desc="红色储物箱")
    graph.sync_entities([c1, c2])

    amb = graph.resolve_spatial_target(target_description="红箱子")
    assert amb["ambiguous"] is True
    assert amb["abstained"] is True
    assert len(amb["candidates_summary"]) == 2
    assert amb["advisory_only"] is True
    assert amb["requires_current_state_revalidation"] is True

    filtered = graph.resolve_spatial_target(target_description="红箱子", include_zone="东屋", exclude_zone="西走廊")
    assert filtered["ambiguous"] is False
    assert filtered["abstained"] is False
    assert filtered["entity_id"] == "ent-r2"
    assert filtered["zone_id"] == "room_east_storage"
    assert filtered["advisory_only"] is True
    assert filtered["requires_current_state_revalidation"] is True


def test_from_mapping_validates_world_scope_polygons_and_map_frame() -> None:
    spec_no_scope = _sample_spec()
    spec_no_scope.pop("world_scope")
    with pytest.raises(ValueError, match="world_scope"):
        SemanticZoneGraph.from_mapping(spec_no_scope, world_scope=None)  # type: ignore[arg-type]

    mismatched_scope = WorldMemoryScope("other", "loop-fire-rescue-v1", "v1", "map", "team")
    with pytest.raises(ValueError, match="world_scope"):
        SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=mismatched_scope)

    bad_frame_scope = WorldMemoryScope("fireclaw-eval", "loop-fire-rescue-v1", "v1", "odom", "team")
    with pytest.raises(ValueError, match="map"):
        SemanticZoneGraph.from_mapping(spec_no_scope, world_scope=bad_frame_scope)

    for bad_poly in (
        [],
        [[0.0, 0.0], [1.0, 0.0]],
        [[0.0, 0.0], [1.0, 0.0], [2.0, 0.0]],
        [[0.0, 0.0], ["bad", 1.0], [1.0, 1.0]],
        [[0.0, 0.0], [float("nan"), 1.0], [1.0, 1.0]],
    ):
        bad_spec = _sample_spec()
        bad_spec["zones"][0]["polygon_xy"] = bad_poly
        with pytest.raises(ValueError):
            SemanticZoneGraph.from_mapping(bad_spec, world_scope=SCOPE)

    # Constructor validation error paths: self-loop portal, duplicate zone/portal IDs, unknown zone
    with pytest.raises(ValueError, match="distinct"):
        SemanticPortalSpec(portal_id="p-loop", zone_a="z1", zone_b="z1")
    z1 = SemanticZoneSpec(
        zone_id="z1",
        canonical_name="Zone 1",
        polygon_xy=[[0.0, 0.0], [2.0, 0.0], [2.0, 2.0], [0.0, 2.0]],
    )
    with pytest.raises(ValueError, match="Duplicate zone_id"):
        SemanticZoneMap(world_scope=SCOPE, zones=(z1, z1), portals=())
    p1 = SemanticPortalSpec(portal_id="p1", zone_a="z1", zone_b="z2")
    z2 = SemanticZoneSpec(
        zone_id="z2",
        canonical_name="Zone 2",
        polygon_xy=[[3.0, 0.0], [5.0, 0.0], [5.0, 2.0], [3.0, 2.0]],
    )
    with pytest.raises(ValueError, match="Duplicate portal_id"):
        SemanticZoneMap(world_scope=SCOPE, zones=(z1, z2), portals=(p1, p1))
    with pytest.raises(ValueError, match="unknown zone"):
        SemanticZoneMap(
            world_scope=SCOPE,
            zones=(z1,),
            portals=(SemanticPortalSpec(portal_id="p-bad", zone_a="z1", zone_b="z-missing"),),
        )


def test_point_in_polygon_handles_empty_malformed_and_boundary() -> None:
    square = [[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]
    assert point_in_polygon(0.0, 0.0, square) is True
    assert point_in_polygon(1.0, 0.0, square) is True
    assert point_in_polygon(-1.0, -1.0, square) is True
    assert point_in_polygon(1.5, 0.0, square) is False
    assert point_in_polygon(0.0, 0.0, []) is False
    assert point_in_polygon(0.0, 0.0, [[0.0, 0.0], [1.0, 1.0]]) is False
    assert point_in_polygon(float("nan"), 0.0, square) is False


def test_sync_entities_handles_mapping_attributes_dicts_and_resync_reset() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    # Single Mapping for attributes AND plain dict entity payload
    barrel_single_map = SimpleNamespace(
        entity_id="ent-barrel-map",
        canonical_name="blue_supply_barrel",
        aliases=(),
        entity_kind="equipment",
        status="confirmed",
        current_pose=SimpleNamespace(frame_id="map", x=-2.2, y=0.0, z=0.2, uncertainty_radius_m=0.1),
        last_seen_at="2026-12-10T08:01:00+00:00",
        properties={"model_id": "blue_supply_barrel"},
        attributes={"description": "蓝色物资桶"},
        observation_event_ids=("obs-1",),
        mention_event_ids=("men-1",),
    )
    crate_dict = {
        "entity_id": "ent-crate-dict",
        "canonical_name": "rescue_crate_orange",
        "aliases": ["橙色箱子"],
        "entity_kind": "equipment",
        "status": "candidate",
        "current_pose": {"frame_id": "map", "x": -1.4, "y": 0.0, "uncertainty_radius_m": 0.1},
        "last_seen_at": "2026-12-10T08:01:05+00:00",
        "properties": {"blocked": False},
        "attributes": [{"description": "蓝桶后面的橙色箱子"}],
    }
    fire_dict = {
        "entity_id": "ent-fire",
        "canonical_name": "storage_fire",
        "entity_kind": "fire_source",
        "status": "confirmed",
        "current_pose": {"frame_id": "map", "x": 2.0, "y": 0.0, "uncertainty_radius_m": 0.2},
        "last_seen_at": "2026-12-10T08:01:10+00:00",
    }

    bindings = graph.sync_entities([barrel_single_map, crate_dict, fire_dict])
    assert len(bindings) == 3
    assert graph.zone("room_east_storage").hazard_level == "fire"
    assert graph.zone("corridor_west").hazard_level == "none"

    rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert rel["abstained"] is False
    assert rel["entity_id"] == "ent-crate-dict"

    # Full resync clears previous fire & blocked states cleanly
    graph.sync_entities([])
    assert graph.zone("room_east_storage").hazard_level == "none"
    assert graph.portal("portal_east_north").status == "open"


def test_stale_and_contradicted_entities_excluded_from_topology_and_resolution() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    stale_blocker = _ent("ent-stale-blk", "collapse_debris_block", "obstacle", 0.0, 1.2, status="stale")
    contradicted_fire = _ent("ent-bad-fire", "false_fire", "fire_source", 2.0, 0.0, status="contradicted")
    stale_crate = _ent("ent-stale-crate", "hidden_red_crate", "equipment", 2.0, 0.5, status="stale", desc="红色储物箱")

    graph.sync_entities([stale_blocker, contradicted_fire, stale_crate])
    assert graph.portal("portal_east_north").status == "open"
    assert graph.zone("room_east_storage").hazard_level == "none"

    res = graph.resolve_spatial_target(target_description="红箱子")
    assert res["abstained"] is True
    assert res["abstention_reason"] == "only_stale_entity_matches"

    # Non-map frame poses must not bind inside 2D map zones
    odom_crate = _ent("ent-odom", "hidden_red_crate", "equipment", 2.0, 0.5, frame_id="odom", desc="红色储物箱")
    graph.sync_entities([odom_crate])
    assert graph.resolve_spatial_target(target_description="红箱子")["abstained"] is True


def test_blocked_all_portals_fallback_and_fire_avoidance_shortest_path() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    assert graph.find_shortest_safe_path("corridor_west", "corridor_west") == []
    assert len(graph.find_shortest_safe_path("corridor_west", "room_east_storage")) == 1

    # Block north portal -> path switches to south portal
    blk_north = _ent("blk-n", "debris_north", "obstacle", 0.0, 1.2)
    graph.sync_entities([blk_north])
    assert graph.find_shortest_safe_path("corridor_west", "room_east_storage") == ["portal_east_south"]

    # Block south portal too -> no path, blocked portal query returns alternate_entry=None
    blk_south = _ent("blk-s", "debris_south", "obstacle", 0.0, -1.2)
    graph.sync_entities([blk_north, blk_south])
    assert graph.find_shortest_safe_path("corridor_west", "room_east_storage") == []
    blocked_all = graph.resolve_spatial_target(portal_query="东屋北门", relative_relation="outside_entry")
    assert blocked_all["abstained"] is True
    assert blocked_all["portal_status"] == "blocked"
    assert blocked_all["alternate_entry"] is None

    # Open portals, put fire in room_east_storage -> avoid_fire=True blocks path, avoid_fire=False allows
    fire_east = _ent("fire-e", "fire_spot", "fire_source", 2.0, 0.0)
    smoke_west = _ent("smoke-w", "smoke_plume", "smoke_source", -2.0, 0.0)
    graph.sync_entities([fire_east, smoke_west])
    assert graph.zone("room_east_storage").hazard_level == "fire"
    assert graph.zone("corridor_west").hazard_level == "smoke"
    assert graph.find_shortest_safe_path("corridor_west", "room_east_storage", avoid_fire=True) == []
    assert len(graph.find_shortest_safe_path("corridor_west", "room_east_storage", avoid_fire=False)) == 1


def test_lateral_standoff_obstacle_avoidance_and_safe_abstention() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    blue = _ent("ent-blue", "blue_supply_barrel", "equipment", -2.2, 0.0, desc="蓝色物资桶")
    crate = _ent("ent-crate", "rescue_crate_orange", "equipment", -1.4, 0.0, desc="蓝桶后面的橙色箱子")
    # Block the +y lateral candidate (-1.4, +0.75) with an obstacle
    obs_top = _ent("ent-obs-top", "fallen_beam", "obstacle", -1.4, 0.8)
    graph.sync_entities([blue, crate, obs_top])

    rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert rel["abstained"] is False
    pose = rel["standoff_pose"]
    # Must choose the -y lateral side around (-1.4, -0.75), well clear of (-1.4, 0.8)
    assert pose["y"] < -0.5
    assert ((pose["x"] - (-1.4)) ** 2 + (pose["y"] - 0.8) ** 2) ** 0.5 >= 0.55

    # Now block the -y lateral side as well -> must fail safely (abstained=True)
    obs_bot = _ent("ent-obs-bot", "fallen_beam_2", "obstacle", -1.4, -0.8)
    graph.sync_entities([blue, crate, obs_top, obs_bot])
    abstained = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert abstained["abstained"] is True
    assert abstained["standoff_pose"] is None


def test_relative_in_front_of_beside_and_default_robot_vector() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    anchor = _ent("ent-anc", "blue_supply_barrel", "equipment", -2.0, 0.0, desc="蓝色物资桶")
    front = _ent("ent-front", "first_aid_kit", "equipment", -2.8, 0.0, desc="急救包")
    side = _ent("ent-side", "oxygen_tank", "equipment", -2.0, 0.9, desc="氧气瓶")
    graph.sync_entities([anchor, front, side])

    # Without robot_pose, default vector is (1.0, 0.0)
    res_front = graph.resolve_spatial_target(anchor_name="蓝桶", relative_relation="in_front_of")
    assert res_front["abstained"] is False
    assert res_front["entity_id"] == "ent-front"

    res_beside = graph.resolve_spatial_target(anchor_name="蓝桶", relative_relation="beside")
    assert res_beside["abstained"] is False
    assert res_beside["entity_id"] == "ent-side"


def test_belief_observations_integrate_with_builder_and_standoff_targets_filter_blocked() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    blk = _ent("ent-blk", "collapse_debris_block", "obstacle", 0.0, 1.2, ts="2026-12-10T08:05:00+00:00")
    fire = _ent("ent-fire", "fire_spot", "fire_source", 2.0, 0.0, ts="2026-12-10T08:05:00+00:00")
    crate = _ent("ent-crate", "hidden_red_crate", "equipment", -2.0, -1.0, desc="红色储物箱", ts="2026-12-10T08:05:00+00:00")
    graph.sync_entities([blk, fire, crate])

    observations = tuple(graph.to_belief_observations())
    beliefs = WorldStateBeliefBuilder(default_max_age_seconds=60.0).build(
        observations,
        captured_at="2026-12-10T08:05:10+00:00",
    )
    by_subject = {(b.subject_id, b.kind): b for b in beliefs}
    assert by_subject[("portal_east_north", "passage_open")].value is False
    assert by_subject[("portal_east_south", "passage_open")].value is True
    assert by_subject[("room_east_storage", "hazard_level")].value == "fire"
    assert by_subject[("corridor_west", "hazard_level")].value == "none"

    targets = graph.list_standoff_targets()
    target_ids = {t["entity_id"] for t in targets}
    # Blocked portal and active-fire zone are excluded from active standoff targets
    assert "portal_east_north" not in target_ids
    assert "room_east_storage" not in target_ids
    assert "portal_east_south" in target_ids
    assert "corridor_west" in target_ids
    assert "ent-crate" in target_ids
    for item in targets:
        assert item["entity_status"] == "active"
        assert item["source"] == "semantic_zone_graph"
        assert item["standoff_pose"]["frame_id"] == "map"
        assert item["standoff_pose"]["advisory_only"] is True
        assert item["standoff_pose"]["requires_current_state_revalidation"] is True


def test_real_fireclaw_entity_world_scope_filter_concave_polygon_and_interaction_block() -> None:
    concave_spec = _sample_spec()
    concave_spec["zones"].append(
        {
            "zone_id": "hall_l_shape",
            "canonical_name": "L形大厅",
            "aliases": ["L-hall"],
            "zone_kind": "hall",
            "polygon_xy": [
                [4.0, -2.0],
                [7.0, -2.0],
                [7.0, 2.0],
                [6.0, 2.0],
                [6.0, -1.0],
                [4.0, -1.0],
            ],
        }
    )
    graph = SemanticZoneGraph.from_mapping(concave_spec, world_scope=SCOPE)
    # Inside lower arm of L-shape vs outside concave cutout
    assert graph.find_zone_for_pose(5.0, -1.5).zone_id == "hall_l_shape"
    assert graph.find_zone_for_pose(6.5, 1.0).zone_id == "hall_l_shape"
    assert graph.find_zone_for_pose(4.5, 1.0) is None

    real_ent = FireClawEntity(
        entity_id="ent-real-crate",
        mission_id="mission-1",
        runtime_mode="simulation",
        entity_kind="equipment",
        canonical_name="orange_rescue_crate",
        aliases=("橙色救援箱",),
        status="confirmed",
        first_seen_at="2026-12-10T08:00:00+00:00",
        last_seen_at="2026-12-10T08:02:00+00:00",
        observation_count=1,
        mention_event_ids=("men-1",),
        observation_event_ids=("obs-1",),
        tracking_keys=(),
        evidence_source_ids=("src-1",),
        confidence_min=0.9,
        confidence_max=0.9,
        latest_confidence=0.9,
        current_pose=SpatialMemoryContext(frame_id="map", x=2.0, y=0.5, z=0.2, uncertainty_radius_m=0.1),
        location_history=(),
        attributes=({"description": "蓝桶后面的橙色箱子"},),
        world_scope=SCOPE,
        properties={"model_id": "orange_rescue_crate"},
    )
    foreign_ent = FireClawEntity(
        entity_id="ent-foreign",
        mission_id="mission-2",
        runtime_mode="simulation",
        entity_kind="equipment",
        canonical_name="foreign_crate",
        aliases=("外国箱子",),
        status="confirmed",
        first_seen_at="2026-12-10T08:00:00+00:00",
        last_seen_at="2026-12-10T08:02:00+00:00",
        observation_count=1,
        mention_event_ids=("men-2",),
        observation_event_ids=("obs-2",),
        tracking_keys=(),
        evidence_source_ids=("src-2",),
        confidence_min=0.9,
        confidence_max=0.9,
        latest_confidence=0.9,
        current_pose=SpatialMemoryContext(frame_id="map", x=2.0, y=-0.5, z=0.2, uncertainty_radius_m=0.1),
        location_history=(),
        attributes=(),
        world_scope=WorldMemoryScope("other-env", "loop-fire-rescue-v1", "v1", "map", "team"),
        properties={},
    )
    door_prop_blocker = _ent(
        "ent-door-prop",
        "portal_door_jammed",
        "exit",
        2.5,
        0.0,
        properties={"blocked": True, "portal_id": "portal_east_north"},
    )

    bindings = graph.sync_entities([real_ent, foreign_ent, door_prop_blocker])
    assert [b["entity_id"] for b in bindings] == ["ent-real-crate", "ent-door-prop"]
    assert graph.portal("portal_east_north").status == "blocked"

    # Without blue barrel present, anchor_name="蓝桶" must NOT falsely match crate_behind's modifier clause
    no_anchor = graph.resolve_spatial_target(anchor_name="蓝桶", relative_relation="behind")
    assert no_anchor["abstained"] is True
    assert no_anchor["abstention_reason"] == "anchor_not_found"

    # Explicit spatial description query still matches full description
    full_phrase = graph.resolve_spatial_target(target_description="蓝桶后面的橙色箱子")
    assert full_phrase["abstained"] is False
    assert full_phrase["entity_id"] == "ent-real-crate"


def test_multihop_inside_entry_bypass_and_fire_blocked_alternate() -> None:
    spec = {
        "world_scope": SCOPE.to_dict(),
        "zones": [
            {
                "zone_id": "corridor_west",
                "canonical_name": "西走廊",
                "zone_kind": "corridor",
                "polygon_xy": [[-4.0, -2.0], [-1.0, -2.0], [-1.0, 2.0], [-4.0, 2.0]],
            },
            {
                "zone_id": "hall_south",
                "canonical_name": "南大厅",
                "zone_kind": "hall",
                "polygon_xy": [[-1.0, -4.0], [2.0, -4.0], [2.0, -2.2], [-1.0, -2.2]],
            },
            {
                "zone_id": "room_east",
                "canonical_name": "东屋",
                "zone_kind": "room",
                "polygon_xy": [[0.5, -2.0], [3.5, -2.0], [3.5, 2.0], [0.5, 2.0]],
            },
        ],
        "portals": [
            {
                "portal_id": "p_direct",
                "zone_a": "corridor_west",
                "zone_b": "room_east",
                "aliases": ["直通门"],
                "center_xy": [-0.25, 0.5],
                "outside_standoff_poses": {
                    "corridor_west": {"frame_id": "map", "x": -1.5, "y": 0.5, "yaw": 0.0},
                },
                "inside_standoff_poses": {
                    "room_east": {"frame_id": "map", "x": 1.0, "y": 0.5, "yaw": 0.0},
                },
            },
            {
                "portal_id": "p_west_south",
                "zone_a": "corridor_west",
                "zone_b": "hall_south",
                "aliases": ["西南门"],
                "center_xy": [-1.2, -2.1],
                "outside_standoff_poses": {
                    "corridor_west": {"frame_id": "map", "x": -1.5, "y": -1.5, "yaw": 0.0},
                },
                "inside_standoff_poses": {
                    "hall_south": {"frame_id": "map", "x": -0.5, "y": -2.6, "yaw": 0.0},
                },
            },
            {
                "portal_id": "p_south_east",
                "zone_a": "hall_south",
                "zone_b": "room_east",
                "aliases": ["东南门"],
                "center_xy": [1.0, -2.1],
                "outside_standoff_poses": {
                    "hall_south": {"frame_id": "map", "x": 1.0, "y": -2.6, "yaw": 1.57},
                },
                "inside_standoff_poses": {
                    "room_east": {"frame_id": "map", "x": 1.0, "y": -1.5, "yaw": 1.57},
                },
            },
        ],
    }
    graph = SemanticZoneGraph.from_mapping(spec, world_scope=SCOPE)
    blk = _ent("blk-direct", "debris", "obstacle", -0.25, 0.5)
    graph.sync_entities([blk])

    inside_res = graph.resolve_spatial_target(portal_query="直通门", relative_relation="inside_entry")
    assert inside_res["abstained"] is True
    assert inside_res["portal_status"] == "blocked"
    alt = inside_res["alternate_entry"]
    assert alt is not None
    # Multi-hop inside_entry bypass searches corridor_west -> room_east and picks p_south_east entering room_east
    assert alt["path_portal_ids"] == ["p_west_south", "p_south_east"]
    assert alt["portal_id"] == "p_south_east"
    assert alt["zone_id"] == "room_east"
    assert alt["standoff_pose"]["y"] == -1.5

    # Fire in start zone blocks shortest path when avoid_fire=True, and fire in bypass blocks alternate_entry
    fire_west = _ent("fire-w", "fire_west", "fire_source", -2.0, 0.0)
    graph.sync_entities([blk, fire_west])
    assert graph.find_shortest_safe_path("corridor_west", "room_east", avoid_fire=True) == []
    assert graph.find_shortest_safe_path("corridor_west", "room_east", avoid_fire=False) == [
        "p_west_south",
        "p_south_east",
    ]
    fire_blocked_res = graph.resolve_spatial_target(portal_query="直通门", relative_relation="outside_entry")
    assert fire_blocked_res["alternate_entry"] is None
    assert fire_blocked_res["abstention_reason"] == "zone_has_active_fire"


def test_anchor_tie_abstention_and_fire_zone_gating() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    blue = _ent("ent-blue", "blue_supply_barrel", "equipment", -2.2, 0.0, desc="蓝色物资桶")
    crate_a = _ent("ent-ca", "rescue_crate_a", "equipment", -1.4, 0.6, desc="红色箱子")
    crate_b = _ent("ent-cb", "rescue_crate_b", "equipment", -1.4, -0.6, desc="红色箱子")
    graph.sync_entities([blue, crate_a, crate_b])

    tied = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
    )
    assert tied["abstained"] is True
    assert tied["ambiguous"] is True
    assert len(tied["candidates_summary"]) == 2

    # Active fire inside target's zone must cause abstention even when anchor is outside fire
    fire_east = _ent("ent-fire", "east_fire", "fire_source", 2.0, 0.0)
    crate_east = _ent("ent-ce", "east_crate", "equipment", 1.2, 0.0, desc="东侧箱子")
    graph.sync_entities([blue, crate_east, fire_east])
    fire_res = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
    )
    assert fire_res["abstained"] is True
    assert fire_res["abstention_reason"] == "zone_has_active_fire"


def test_english_spatial_clause_stripping_filter_symmetry_and_cjk_guards() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    en_crate = _ent(
        "ent-en-crate",
        "orange_crate_item",
        "equipment",
        2.0,
        0.5,
        desc="orange crate behind blue barrel",
    )
    barrel = _ent(
        "ent-barrel",
        "blue_supply_barrel",
        "equipment",
        -2.2,
        0.0,
        desc="蓝色物资桶",
    )
    graph.sync_entities([en_crate])

    # "orange crate behind blue barrel" must keep "orange crate" in self_labels, NOT "blue barrel"
    no_en_anchor = graph.resolve_spatial_target(anchor_name="blue barrel")
    assert no_en_anchor["abstained"] is True
    assert no_en_anchor["abstention_reason"] == "anchor_not_found"
    found_en = graph.resolve_spatial_target(target_description="orange crate")
    assert found_en["abstained"] is False
    assert found_en["entity_id"] == "ent-en-crate"

    # Single-char CJK query must NOT falsely match arbitrary multi-char noun suffixes
    red_crate = _ent("ent-red-c", "hidden_red_crate", "equipment", 2.0, 0.5, desc="红色储物箱")
    graph.sync_entities([barrel, red_crate])
    assert graph.resolve_spatial_target(target_description="桶")["abstained"] is True
    assert graph.resolve_spatial_target(target_description="物")["abstained"] is True
    assert graph.resolve_spatial_target(target_description="物资")["entity_id"] == "ent-barrel"
    assert graph.resolve_spatial_target(target_description="储物")["entity_id"] == "ent-red-c"
    # Filter symmetry: exclude_zone applies to portals and zones too
    assert graph.resolve_spatial_target(portal_query="东屋北门", exclude_zone="西走廊")["abstained"] is True
    assert graph.resolve_spatial_target(zone_query="东屋", exclude_zone="东屋")["abstained"] is True
    assert graph.resolve_spatial_target(zone_query="东屋", include_zone="西走廊")["abstained"] is True


def test_sightline_lateral_view_zone_clearance_and_deterministic_timestamps() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    # Deterministic timestamp before any sync_entities()
    obs_initial_1 = graph.to_belief_observations()
    obs_initial_2 = graph.to_belief_observations()
    assert [o.observed_at for o in obs_initial_1] == [o.observed_at for o in obs_initial_2]
    assert obs_initial_1[0].observed_at == "1970-01-01T00:00:00+00:00"

    # Robot south of target looking north (+y) -> lateral standoffs must shift along x (±0.75, 0)
    crate = _ent("ent-c", "hidden_red_crate", "equipment", 2.0, 0.5, desc="红色储物箱")
    blue = _ent("ent-blue", "blue_supply_barrel", "equipment", -2.2, 0.0, desc="蓝色物资桶")
    crate_near_blue = _ent("ent-cb", "rescue_crate_orange", "equipment", -1.4, 0.0, desc="橙色箱子")
    # Put an obstacle at corridor_west entry_standoff_pose (-1.5, 0.0) and test timestamp ordering (+08:00 vs +00:00)
    obs_entry = _ent(
        "ent-obs-entry",
        "corridor_rubble",
        "obstacle",
        -1.5,
        0.0,
        ts="2026-12-10T10:00:00+08:00",  # 02:00 UTC
    )
    later_utc_fire = _ent(
        "ent-fire-late",
        "west_fire",
        "fire_source",
        -3.0,
        2.0,
        ts="2026-12-10T08:00:00+00:00",  # 08:00 UTC (later than 10:00+08:00)
    )
    graph.sync_entities([crate, obs_entry])
    assert graph.resolve_spatial_target(zone_query="西走廊")["abstained"] is True
    assert "corridor_west" not in {t["entity_id"] for t in graph.list_standoff_targets()}

    res = graph.resolve_spatial_target(
        target_description="红箱子",
        robot_pose=(2.0, -1.5, 1.57),
        require_lateral_view=True,
    )
    assert res["abstained"] is False
    pose = res["standoff_pose"]
    # Sightline is (0, 1), so lateral offset shifts X by ±0.75 around 2.0, keeping Y=0.5
    assert abs(abs(pose["x"] - 2.0) - 0.75) < 1e-3
    assert abs(pose["y"] - 0.5) < 1e-3

    # Sibling clearance in list_standoff_targets(): crate_near_blue standoff must clear blue (-2.2, 0.0) by >= 0.55 m
    graph.sync_entities([blue, crate_near_blue])
    by_id = {t["entity_id"]: t for t in graph.list_standoff_targets()}
    cb_pose = by_id["ent-cb"]["standoff_pose"]
    assert ((cb_pose["x"] - (-2.2)) ** 2 + (cb_pose["y"] - 0.0) ** 2) ** 0.5 >= 0.55

    # Max UTC timestamp comparison across +08:00 and +00:00
    graph.sync_entities([later_utc_fire, obs_entry])
    beliefs = {obs.subject_id: obs for obs in graph.to_belief_observations()}
    assert beliefs["corridor_west"].observed_at == "2026-12-10T08:00:00+00:00"


def test_colocated_candidate_mentions_collapse_while_distinct_and_active_preserve_ambiguity() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec())

    # 1. Multiple co-located un-consolidated "candidate" detections of one casualty in the same zone collapse cleanly.
    cas_1 = _ent(
        "ent-cas-1", "casualty_marker_red", "victim", 2.60, -1.00,
        status="candidate", ts="2026-12-10T10:00:01+00:00", desc="伤员",
    )
    cas_2 = _ent(
        "ent-cas-2", "casualty_marker_red", "victim", 2.63, -0.98,
        status="candidate", ts="2026-12-10T10:00:05+00:00", desc="伤员",
    )
    cas_3 = _ent(
        "ent-cas-3", "casualty_marker_red", "victim", 2.62, -1.01,
        status="candidate", ts="2026-12-10T10:00:09+00:00", desc="伤员",
    )
    # 2. Multiple co-located "candidate" anchor sightings also collapse before relative resolution.
    barrel_1 = _ent(
        "ent-b-1", "blue_supply_barrel", "equipment", -2.20, 0.00,
        status="candidate", ts="2026-12-10T10:00:01+00:00", desc="蓝桶",
    )
    barrel_2 = _ent(
        "ent-b-2", "blue_supply_barrel", "equipment", -2.24, 0.03,
        status="candidate", ts="2026-12-10T10:00:04+00:00", desc="蓝桶",
    )
    crate = _ent(
        "ent-crate", "rescue_crate_orange", "equipment", -1.40, 0.00,
        status="candidate", ts="2026-12-10T10:00:04+00:00", desc="橙色箱子",
    )
    graph.sync_entities([cas_1, cas_2, cas_3, barrel_1, barrel_2, crate])

    res_cas = graph.resolve_spatial_target(target_description="伤员", robot_pose=(-0.8, 0.0, 0.0))
    assert res_cas["abstained"] is False
    assert res_cas["entity_id"] == "ent-cas-3"

    res_rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert res_rel["abstained"] is False
    assert res_rel["anchor_entity_id"] == "ent-b-2"
    assert res_rel["entity_id"] == "ent-crate"

    # 3. Negative controls: explicit active entities, cross-zone candidates, or distant candidates stay ambiguous.
    act_1 = _ent("ent-act-1", "casualty_marker_red", "victim", 2.60, -1.00, status="active", desc="伤员")
    act_2 = _ent("ent-act-2", "casualty_marker_red", "victim", 2.62, -1.00, status="active", desc="伤员")
    graph.sync_entities([act_1, act_2])
    assert graph.resolve_spatial_target(target_description="伤员")["abstention_reason"] == "ambiguous_spatial_target"

    west_crate = _ent("ent-rc-1", "red_crate_w", "equipment", -2.0, 0.5, status="candidate", desc="红色箱子")
    east_crate = _ent("ent-rc-2", "red_crate_e", "equipment", 2.2, 0.5, status="candidate", desc="红色箱子")
    graph.sync_entities([west_crate, east_crate])
    assert graph.resolve_spatial_target(target_description="红箱子")["abstention_reason"] == "ambiguous_spatial_target"

    far_c1 = _ent("ent-far-1", "rescue_crate_orange", "equipment", -2.5, -0.5, status="candidate", desc="橙箱子")
    far_c2 = _ent("ent-far-2", "rescue_crate_orange", "equipment", -1.2, 0.5, status="candidate", desc="橙箱子")
    graph.sync_entities([far_c1, far_c2])
    assert graph.resolve_spatial_target(target_description="橙箱子")["abstention_reason"] == "ambiguous_spatial_target"

    # 4. Oblique robot approach resolves to a cardinal safe standoff included in list_standoff_targets().
    nw_crate = _ent("ent-nw-single", "hidden_red_crate", "equipment", 2.0, 0.5, desc="红箱子")
    graph.sync_entities([nw_crate])
    oblique_res = graph.resolve_spatial_target(
        target_description="红箱子",
        robot_pose=(0.6, -1.8, 0.4),
    )
    assert oblique_res["abstained"] is False
    op_pose = oblique_res["standoff_pose"]
    standoff_coords = [
        (t["standoff_pose"]["x"], t["standoff_pose"]["y"])
        for t in graph.list_standoff_targets()
        if t.get("entity_id") == "ent-nw-single" and t.get("anchor_entity_id") is None
    ]
    assert any(
        abs(sx - op_pose["x"]) < 1e-4 and abs(sy - op_pose["y"]) < 1e-4
        for sx, sy in standoff_coords
    )
    assert op_pose["y"] < 0.5  # Approaching from south picks the south standoff (2.0, -0.25)

    # 5. Blurry turn-desync candidate (high uncertainty_radius_m) collapses onto sharp sighting of the same prop,
    # while sharp sighting wins as representative even if the blurry detection arrived slightly later.
    sharp_barrel = _ent(
        "ent-b-sharp", "blue_supply_barrel", "equipment", -3.00, 0.00,
        status="candidate", ts="2026-12-10T10:00:05+00:00", desc="蓝桶", uncertainty_radius_m=0.15,
    )
    blurry_barrel = _ent(
        "ent-b-blurry", "blue_supply_barrel", "equipment", -2.21, 0.02,
        status="candidate", ts="2026-12-10T10:00:08+00:00", desc="蓝桶", uncertainty_radius_m=1.35,
    )
    true_crate = _ent(
        "ent-c-true", "rescue_crate_orange", "equipment", -2.10, 0.00,
        status="candidate", ts="2026-12-10T10:00:06+00:00", desc="橙色箱子", uncertainty_radius_m=0.15,
    )
    graph.sync_entities([sharp_barrel, blurry_barrel, true_crate])
    res_blur = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-3.65, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert res_blur["abstained"] is False
    assert res_blur["anchor_entity_id"] == "ent-b-sharp"
    assert res_blur["entity_id"] == "ent-c-true"
    assert abs(float(res_blur["standoff_pose"]["x"]) - (-2.10)) < 0.05

    # 6. Severely smeared depth-bleed candidate (unc >= 0.60, same zone) collapses onto sharp sighting (<= 0.30)
    # even beyond 1.8m, while moderate-uncertainty distinct candidates stay ambiguous.
    graph_smear = SemanticZoneGraph.from_mapping(_sample_spec())
    sharp_b = _ent(
        "ent-bs", "blue_supply_barrel", "equipment", -3.14, 0.00,
        status="candidate", ts="2026-12-10T10:00:05+00:00", desc="蓝桶", uncertainty_radius_m=0.15,
    )
    bleed_b = _ent(
        "ent-bb", "blue_supply_barrel", "equipment", -0.76, -0.02,
        status="candidate", ts="2026-12-10T10:00:03+00:00", desc="蓝桶", uncertainty_radius_m=0.88,
    )
    crate_s = _ent(
        "ent-cs", "rescue_crate_orange", "equipment", -2.25, -0.13,
        status="candidate", ts="2026-12-10T10:00:02+00:00", desc="橙色箱子", uncertainty_radius_m=0.15,
    )
    mod_1 = _ent("ent-m1", "hazmat_drum_yellow", "hazardous_material", -3.0, 0.8, status="candidate", desc="危化桶", uncertainty_radius_m=0.40)
    mod_2 = _ent("ent-m2", "hazmat_drum_yellow", "hazardous_material", -1.2, 0.8, status="candidate", desc="危化桶", uncertainty_radius_m=0.40)
    graph_smear.sync_entities([sharp_b, bleed_b, crate_s, mod_1, mod_2])
    res_smear = graph_smear.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-3.65, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert res_smear["abstained"] is False
    assert res_smear["anchor_entity_id"] == "ent-bs"
    assert res_smear["entity_id"] == "ent-cs"
    assert graph_smear.resolve_spatial_target(target_description="危化桶")["abstention_reason"] == "ambiguous_spatial_target"


def test_standoff_prefers_target_zone_over_cross_zone_spillover() -> None:
    adjacent_spec = {
        "world_scope": SCOPE.to_dict(),
        "zones": [
            {
                "zone_id": "corridor_west",
                "canonical_name": "西走廊",
                "aliases": ["west corridor"],
                "zone_kind": "corridor",
                "polygon_xy": [[-4.72, -0.85], [-0.75, -0.85], [-0.75, 1.17], [-4.72, 1.17]],
                "entry_standoff_pose": {"frame_id": "map", "x": -3.7, "y": 0.0, "yaw": 0.0},
            },
            {
                "zone_id": "staging_sw",
                "canonical_name": "西南待命区",
                "aliases": ["sw staging"],
                "zone_kind": "staging",
                "polygon_xy": [[-4.72, -3.42], [-2.22, -3.42], [-2.22, -0.85], [-4.72, -0.85]],
                "entry_standoff_pose": {"frame_id": "map", "x": -3.4, "y": -2.15, "yaw": 0.0},
            },
        ],
        "portals": [],
    }
    graph = SemanticZoneGraph.from_mapping(adjacent_spec)
    barrel = _ent("ent-b", "blue_supply_barrel", "equipment", -3.15, 0.00, status="candidate", desc="蓝桶")
    crate = _ent("ent-c", "rescue_crate_orange", "equipment", -2.26, -0.13, status="candidate", desc="橙色箱子")
    graph.sync_entities([barrel, crate])

    res = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-3.62, 0.0, -0.10),
        require_lateral_view=True,
    )
    assert res["abstained"] is False
    standoff = res["standoff_pose"]
    standoff_zone = graph.find_zone_for_pose(standoff["x"], standoff["y"])
    assert standoff_zone is not None
    assert standoff_zone.zone_id == "corridor_west"
    assert standoff["y"] > 0.0


def test_candidate_collapse_bounds_non_transitivity_and_standoff_whitelist_alignment() -> None:
    # 1. Blurry detection inside same zone MUST NOT transitively chain two distinct sharp detections together.
    wide_spec = {
        "world_scope": SCOPE.to_dict(),
        "zones": [
            {
                "zone_id": "wide_hall",
                "canonical_name": "大厅",
                "aliases": ["hall"],
                "zone_kind": "corridor",
                "polygon_xy": [[-5.0, -2.0], [5.0, -2.0], [5.0, 2.0], [-5.0, 2.0]],
                "entry_standoff_pose": {"frame_id": "map", "x": 0.0, "y": 0.0, "yaw": 0.0},
            }
        ],
        "portals": [],
    }
    g = SemanticZoneGraph.from_mapping(wide_spec)
    sharp_a = _ent("ent-sa", "rescue_crate_orange", "equipment", -3.0, 0.0, status="candidate", desc="橙色箱子", uncertainty_radius_m=0.15)
    blur_mid = _ent("ent-bm", "rescue_crate_orange", "equipment", -1.8, 0.0, status="candidate", desc="橙色箱子", uncertainty_radius_m=0.88)
    sharp_b = _ent("ent-sb", "rescue_crate_orange", "equipment", -0.6, 0.0, status="candidate", desc="橙色箱子", uncertainty_radius_m=0.15)
    g.sync_entities([sharp_a, blur_mid, sharp_b])
    res_chain = g.resolve_spatial_target(target_description="橙色箱子")
    assert res_chain["abstained"] is True
    assert res_chain["abstention_reason"] == "ambiguous_spatial_target"

    # 2. Unzoned exterior (zone_id=None) keeps blurry detection ambiguous beyond tight radius_m.
    g_ext = SemanticZoneGraph.from_mapping(_sample_spec())
    ext_sharp = _ent("ent-es", "blue_supply_barrel", "equipment", 0.0, 4.0, status="candidate", desc="蓝桶", uncertainty_radius_m=0.15)
    ext_blur = _ent("ent-eb", "blue_supply_barrel", "equipment", 1.2, 4.0, status="candidate", desc="蓝桶", uncertainty_radius_m=0.88)
    g_ext.sync_entities([ext_sharp, ext_blur])
    assert g_ext.resolve_spatial_target(target_description="蓝桶")["abstention_reason"] == "ambiguous_spatial_target"

    # 3. Same-zone sharp + blurry (> 3.0m apart) does NOT collapse beyond finite ceiling.
    g_far = SemanticZoneGraph.from_mapping(wide_spec)
    far_sharp = _ent("ent-fs", "hazmat_drum_yellow", "hazardous_material", -4.2, 0.0, status="candidate", desc="黄桶", uncertainty_radius_m=0.15)
    far_blur = _ent("ent-fb", "hazmat_drum_yellow", "hazardous_material", -0.8, 0.0, status="candidate", desc="黄桶", uncertainty_radius_m=0.88)
    g_far.sync_entities([far_sharp, far_blur])
    assert g_far.resolve_spatial_target(target_description="黄桶")["abstention_reason"] == "ambiguous_spatial_target"

    # 4. Non-anchor oblique lateral standoff aligns with cardinal list_standoff_targets() whitelist;
    # relative anchor search respects the same max distance cap as list_standoff_targets().
    g_wl = SemanticZoneGraph.from_mapping(wide_spec)
    anchor_bar = _ent("ent-anc", "blue_supply_barrel", "equipment", -2.5, 0.0, status="candidate", desc="蓝桶")
    close_crate = _ent("ent-cc", "rescue_crate_orange", "equipment", -1.5, 0.0, status="candidate", desc="橙箱")
    far_victim = _ent("ent-fv", "casualty_marker_red", "victim", 3.2, 0.0, status="candidate", desc="远伤员")  # 5.7m > 5.0m
    g_wl.sync_entities([anchor_bar, close_crate, far_victim])

    oblique_lat = g_wl.resolve_spatial_target(
        target_description="橙箱",
        robot_pose=(-3.2, -1.6, 0.5),
        require_lateral_view=True,
    )
    assert oblique_lat["abstained"] is False
    lat_pose = oblique_lat["standoff_pose"]
    wl_coords = [
        (t["standoff_pose"]["x"], t["standoff_pose"]["y"])
        for t in g_wl.list_standoff_targets()
        if t["entity_id"] == "ent-cc" and t["anchor_entity_id"] is None
    ]
    assert any(abs(x - lat_pose["x"]) < 1e-3 and abs(y - lat_pose["y"]) < 1e-3 for x, y in wl_coords)

    # Distance > 5.0m between anchor (-2.5, 0) and far_victim (3.2, 0) fails consistently instead of emitting unwhitelisted target.
    rel_far = g_wl.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        target_description="远伤员",
        robot_pose=(-3.5, 0.0, 0.0),
    )
    assert rel_far["abstained"] is True
    assert rel_far["abstention_reason"] == "no_relative_target_found"


def test_bilingual_visual_aliases_zone_scoped_fallback_and_obstacle_standoff_whitelist() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    vlm_barrel = _ent("ent-vlm-barrel", "深蓝色圆柱体", "obstacle", -2.5, 0.0, desc="蓝色柱状物体")
    vlm_crate = _ent("ent-vlm-crate", "棕色立方体", "obstacle", -1.6, 0.0, desc="方形箱体")
    vlm_red_east = _ent("ent-red-east", "red_crate_east", "obstacle", 2.0, -0.5)
    vlm_stale_west = _ent("ent-stale-drum", "黄色圆柱体", "obstacle", -2.2, 0.3, status="stale")
    vlm_blocked = _ent("ent-blocker", "collapse_debris_block", "obstacle", 0.0, 1.2, properties={"blocked": True})
    vlm_fire = _ent("ent-fire-east", "fire_spot", "fire_source", 2.1, 0.2)
    graph.sync_entities([vlm_barrel, vlm_crate, vlm_red_east, vlm_stale_west, vlm_blocked, vlm_fire])

    # 1. Cross-lingual + visual geometry concept matching ("蓝桶" -> "深蓝色圆柱体", "那箱东西" -> "棕色立方体").
    rel = graph.resolve_spatial_target(
        anchor_name="蓝桶",
        relative_relation="behind",
        target_description="那箱东西",
        robot_pose=(-3.5, 0.0, 0.0),
        require_lateral_view=True,
    )
    assert rel["abstained"] is False
    assert rel["anchor_entity_id"] == "ent-vlm-barrel"
    assert rel["entity_id"] == "ent-vlm-crate"

    # Cross-lingual concept match never confuses conflicting colors ("蓝桶" must not match "黄色圆柱体").
    wrong_color = graph.resolve_spatial_target(target_description="蓝桶", include_zone="corridor_west")
    assert wrong_color["entity_id"] == "ent-vlm-barrel"
    no_green = graph.resolve_spatial_target(target_description="绿桶", include_zone="corridor_west")
    assert no_green["abstained"] is True

    # Cross-lingual Chinese -> English slug ("红箱子" -> "red_crate_east") respects fire zone exclusion too.
    red_match = graph.resolve_spatial_target(target_description="红箱子")
    assert red_match["abstained"] is True
    assert red_match["abstention_reason"] == "zone_has_active_fire"

    # 2. Combined zone_query + target_description scopes to zone_query, safely falls back to non-fire zone entry
    #    on target_not_found, and preserves only_stale / fire-zone abstention gates.
    graph_safe = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    nw_red = _ent("ent-nw-red", "红色矩形物体", "obstacle", -2.2, 0.4)  # corridor_west
    east_cas = _ent("ent-east-cas", "casualty_marker_red", "victim", 2.0, -0.5)
    stale_drum = _ent("ent-stale-drum2", "黄色圆柱体", "obstacle", -2.3, -0.4, status="stale")
    graph_safe.sync_entities([nw_red, east_cas, stale_drum])

    # Scopes "红箱子" inside corridor_west, finding ent-nw-red and not matching unrelated east entity.
    scoped_hit = graph_safe.resolve_spatial_target(zone_query="西走廊", target_description="红箱子")
    assert scoped_hit["abstained"] is False
    assert scoped_hit["entity_id"] == "ent-nw-red"

    # Unobserved target inside safe zone falls back to zone entry standoff rather than target_not_found.
    zone_fallback = graph_safe.resolve_spatial_target(
        zone_query="东屋",
        target_description="新冒烟起火的地方",
        entity_kind="fire_source",
    )
    assert zone_fallback["abstained"] is False
    assert zone_fallback["zone_id"] == "room_east_storage"
    assert zone_fallback["standoff_pose"]["x"] == pytest.approx(1.2)

    # Stale target inside zone_query MUST still abstain with only_stale_entity_matches (never bypasses stale gate).
    stale_stop = graph_safe.resolve_spatial_target(zone_query="西走廊", target_description="黄桶")
    assert stale_stop["abstained"] is True
    assert stale_stop["abstention_reason"] == "only_stale_entity_matches"

    # Fire-hazard zone MUST still abstain with zone_has_active_fire even when combined with target_description.
    fire_res = graph.resolve_spatial_target(zone_query="东屋", target_description="不存在的物资")
    assert fire_res["abstained"] is True
    assert fire_res["abstention_reason"] == "zone_has_active_fire"

    # 3. list_standoff_targets() whitelists unblocked visual obstacle standoffs while excluding blocked & fire sources.
    standoff_ids = {t["entity_id"] for t in graph.list_standoff_targets()}
    assert "ent-vlm-barrel" in standoff_ids
    assert "ent-vlm-crate" in standoff_ids
    assert "ent-blocker" not in standoff_ids
    assert "ent-fire-east" not in standoff_ids


def test_intrazone_colocated_vlm_caption_variants_collapse_while_distinct_colors_remain_ambiguous() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    red_a = _ent(
        "ent-red-a", "红色矩形平面", "obstacle", -2.20, 0.40,
        status="candidate", ts="2026-12-10T10:00:01+00:00",
    )
    red_b = _ent(
        "ent-red-b", "红色竖直矩形物体", "obstacle", -2.21, 0.41,
        status="candidate", ts="2026-12-10T10:00:05+00:00",
    )
    graph.sync_entities([red_a, red_b])
    res_red = graph.resolve_spatial_target(zone_query="西走廊", target_description="红箱子")
    assert res_red["abstained"] is False
    assert res_red["entity_id"] == "ent-red-b"

    # Negative control: closely positioned distinct-color candidates MUST stay distinct / ambiguous when equally matching.
    g_colors = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    blue_obj = _ent("ent-blue-x", "蓝色物资桶", "obstacle", -2.20, 0.40, status="candidate", desc="物资")
    yellow_obj = _ent("ent-yellow-x", "黄色危化桶", "obstacle", -2.35, 0.40, status="candidate", desc="物资")
    g_colors.sync_entities([blue_obj, yellow_obj])
    res_amb = g_colors.resolve_spatial_target(target_description="物资")
    assert res_amb["abstained"] is True
    assert res_amb["abstention_reason"] == "ambiguous_spatial_target"


def test_relative_anchor_query_strips_anchor_spatial_prefix_and_deprioritizes_shadows() -> None:
    spec = _sample_spec()
    graph = SemanticZoneGraph.from_mapping(spec, world_scope=SCOPE)
    # Place blue barrel on west side of corridor_west, a shadow closer to it, and the brown box behind it.
    graph.sync_entities(
        [
            _ent("anchor-blue", "深蓝色圆柱体", "obstacle", -3.16, -0.03),
            _ent(
                "shadow-entity",
                "地面阴影",
                "unknown",
                -2.38,
                -0.09,
                desc="棕色长方体块向左侧投射的深灰色阴影，仅表示光照方向。",
            ),
            _ent(
                "distal-rect",
                "红色矩形物体",
                "unknown",
                0.27,
                2.64,
                desc="远处红色竖直矩形",
            ),
            _ent(
                "box-target",
                "棕橙色长方体块",
                "obstacle",
                -2.25,
                -0.16,
                desc="画面中央的棕橙色立方体状物体，左侧有阴影；具体材质不明。",
            ),
        ]
    )

    res = graph.resolve_spatial_target(
        target_description="蓝桶背后那箱东西的侧面",
        anchor_name="蓝桶",
        relative_relation="behind",
        require_lateral_view=True,
        robot_pose={"frame_id": "map", "x": -3.91, "y": -0.03, "yaw": 0.0},
    )
    assert res["abstained"] is False
    assert res["entity_id"] == "box-target"
    assert res["standoff_pose"] is not None

    # Even when description contains shadow + target words with spatial clause, physical entity must outrank shadow.
    res_box_phrase = graph.resolve_spatial_target(
        target_description="棕色长方体块后面的箱子",
        anchor_name="蓝桶",
        relative_relation="behind",
    )
    assert res_box_phrase["abstained"] is False
    assert res_box_phrase["entity_id"] == "box-target"

    # Negative control: nonexistent target behind anchor still abstains.
    res_missing = graph.resolve_spatial_target(
        target_description="红球",
        anchor_name="蓝桶",
        relative_relation="behind",
    )
    assert res_missing["abstained"] is True
    assert res_missing["abstention_reason"] == "no_relative_target_found"


def test_relative_target_requires_resolvable_separation_from_anchor() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    barrel = _ent("anchor-blue", "深蓝色圆柱体", "obstacle", -3.20, 0.00, status="candidate")
    background = _ent(
        "background", "灰色块状结构", "unknown", -3.196, 0.006, status="candidate",
        desc="背景中左右两侧的灰色矩形块状结构，具体用途不明。",
    )
    box = _ent("box", "棕色长方体块", "obstacle", -2.26, -0.12, status="candidate")
    query = {
        "target_description": "蓝桶背后的箱子",
        "anchor_name": "蓝桶",
        "relative_relation": "behind",
        "require_lateral_view": True,
    }
    graph.sync_entities([barrel, background])
    assert graph.resolve_spatial_target(**query)["abstention_reason"] == "no_relative_target_found"

    graph.sync_entities([barrel, background, box])
    resolved = graph.resolve_spatial_target(**query)
    assert resolved["entity_id"] == "box"
    assert resolved["anchor_entity_id"] == "anchor-blue"
    assert resolved["standoff_pose"]["source"] == "semantic_zone_lateral_standoff"


def test_relative_target_names_take_precedence_over_objects_mentioned_in_descriptions() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    barrel = _ent("barrel", "深蓝色圆柱体", "obstacle", -3.21, -0.03, status="candidate")
    floor = _ent(
        "floor", "浅灰色地面", "room_or_zone", -2.44, -0.24, status="candidate",
        desc="浅灰色平面，长方体块置于其上。",
    )
    obstacle = _ent(
        "obstacle", "深灰色障碍物", "obstacle", -2.50, -0.19, status="candidate",
        desc="箱子旁边的深灰色障碍物。",
    )
    box = _ent("box", "棕红色长方体块", "obstacle", -2.28, -0.13, status="candidate")
    query = {
        "anchor_name": "蓝桶",
        "relative_relation": "behind",
        "target_description": "箱子",
        "require_lateral_view": True,
    }
    graph.sync_entities([barrel, floor, obstacle, box])
    assert graph.resolve_spatial_target(**query)["entity_id"] == "box"

    graph.sync_entities([barrel, floor])
    assert graph.resolve_spatial_target(**query)["abstention_reason"] == "no_relative_target_found"


def test_relative_anchor_zone_label_fallback_resolves_target_in_zone_and_preserves_unknown_anchor() -> None:
    spec = {
        "world_scope": SCOPE.to_dict(),
        "zones": [
            *_sample_spec()["zones"],
            {
                "zone_id": "corridor_north",
                "canonical_name": "北走廊",
                "aliases": ["corridor_north", "北侧走廊"],
                "zone_kind": "corridor",
                "polygon_xy": [[-4.0, 2.0], [3.5, 2.0], [3.5, 3.8], [-4.0, 3.8]],
                "entry_standoff_pose": {"frame_id": "map", "x": -1.0, "y": 2.8, "yaw": 0.0},
            },
            {
                "zone_id": "room_nw_electrical",
                "canonical_name": "西北角设备间",
                "aliases": ["西北间"],
                "zone_kind": "room",
                "polygon_xy": [[-5.0, 1.5], [-3.0, 1.5], [-3.0, 3.8], [-5.0, 3.8]],
                "entry_standoff_pose": {"frame_id": "map", "x": -3.5, "y": 2.4, "yaw": 0.0},
            },
        ],
        "portals": _sample_spec()["portals"],
    }
    graph = SemanticZoneGraph.from_mapping(spec, world_scope=SCOPE)
    graph.sync_entities(
        [
            _ent("barrel-old", "黄色圆柱体", "obstacle", -3.47, 2.74, status="stale"),
            _ent("barrel-new", "黄色圆柱体", "unknown", -1.55, 2.70, status="candidate"),
            _ent("barrel-new-obs", "黄色圆柱体", "obstacle", -1.552, 2.701, status="candidate"),
        ]
    )

    res = graph.resolve_spatial_target(
        target_description="黄色危化桶",
        anchor_name="北走廊拐角",
        relative_relation="beside",
    )
    assert res["abstained"] is False
    assert res["entity_id"] == "barrel-new-obs"
    assert res["zone_id"] == "corridor_north"
    assert res["matched_zone_anchor"] is True
    assert "resolution_fallback" not in res

    # Negative control: unknown non-zone anchor still reports anchor_not_found.
    unknown_anchor = graph.resolve_spatial_target(
        target_description="黄色危化桶",
        anchor_name="神秘装置",
        relative_relation="beside",
    )
    assert unknown_anchor["abstained"] is True
    assert unknown_anchor["abstention_reason"] == "anchor_not_found"


def test_viewpoint_prefixed_unknown_and_typed_colocated_candidates_collapse() -> None:
    graph = SemanticZoneGraph.from_mapping(_sample_spec(), world_scope=SCOPE)
    b1 = _ent(
        "ent-b1", "深蓝色圆柱体", "obstacle", -3.2008, -0.0244,
        status="candidate", ts="2026-12-11T08:44:40+00:00",
    )
    b2 = _ent(
        "ent-b2", "右侧深蓝色圆柱体", "unknown", -3.1780, 0.0262,
        status="candidate", ts="2026-12-11T08:44:35+00:00",
    )
    graph.sync_entities([b1, b2])
    res = graph.resolve_spatial_target(target_description="蓝桶")
    assert res["abstained"] is False
    assert res["entity_id"] == "ent-b1"

    # Negative control: distinct nearby 'unknown' object with different shape/color is never collapsed into blue barrel.
    r_near = _ent(
        "ent-r-near", "右侧红色方块", "unknown", -3.15, 0.02,
        status="candidate", ts="2026-12-11T08:44:45+00:00",
    )
    graph.sync_entities([b1, b2, r_near])
    res_red = graph.resolve_spatial_target(target_description="红箱子")
    assert res_red["abstained"] is False
    assert res_red["entity_id"] == "ent-r-near"


def test_parenthetical_and_zone_descriptive_queries_match_appearance_entities() -> None:
    spec = {
        "world_scope": SCOPE.to_dict(),
        "zones": [
            *_sample_spec()["zones"],
            {
                "zone_id": "corridor_north",
                "canonical_name": "北走廊",
                "aliases": ["corridor_north", "北侧走廊"],
                "zone_kind": "corridor",
                "polygon_xy": [[-4.0, 2.0], [3.5, 2.0], [3.5, 3.8], [-4.0, 3.8]],
                "entry_standoff_pose": {"frame_id": "map", "x": -0.2, "y": 2.15, "yaw": 0.0},
            },
            {
                "zone_id": "room_nw_electrical",
                "canonical_name": "西北角设备间",
                "aliases": ["西北间"],
                "zone_kind": "room",
                "polygon_xy": [[-5.0, 1.5], [-3.0, 1.5], [-3.0, 3.8], [-5.0, 3.8]],
                "entry_standoff_pose": {"frame_id": "map", "x": -3.5, "y": 2.4, "yaw": 0.0},
            },
        ],
        "portals": _sample_spec()["portals"],
    }
    graph = SemanticZoneGraph.from_mapping(spec, world_scope=SCOPE)
    graph.sync_entities(
        [
            _ent("drum-old", "黄色圆柱体", "obstacle", -3.477, 2.750, status="stale"),
            _ent("drum-new-1", "黄色圆柱体", "obstacle", -1.568, 2.742, status="candidate", ts="2026-12-11T08:59:10+00:00"),
            _ent("drum-new-2", "黄色圆柱体", "obstacle", -1.444, 2.841, status="candidate", ts="2026-12-11T08:59:05+00:00"),
        ]
    )

    res_parens = graph.resolve_spatial_target(
        target_description="黄色危化桶（从西北间搬出，放在北走廊拐角）",
        zone_query="北走廊",
    )
    assert res_parens["abstained"] is False
    assert res_parens.get("resolution_fallback") is None
    assert res_parens["entity_id"] in {"drum-new-1", "drum-new-2"}
    assert ((res_parens["standoff_pose"]["x"] - (-1.568)) ** 2 + (res_parens["standoff_pose"]["y"] - 2.742) ** 2) ** 0.5 <= 1.1

    res_filtered = graph.resolve_spatial_target(
        target_description="北走廊拐角那个黄色危化桶",
        include_zone="北走廊",
        exclude_zone="西北间",
    )
    assert res_filtered["abstained"] is False
    assert res_filtered.get("resolution_fallback") is None
    assert res_filtered["entity_id"] in {"drum-new-1", "drum-new-2"}

    # Negative controls: directional zone/portal mismatches stay rejected.
    assert graph.resolve_spatial_target(zone_query="南走廊")["abstained"] is True
    assert graph.resolve_spatial_target(portal_query="西门")["abstained"] is True
