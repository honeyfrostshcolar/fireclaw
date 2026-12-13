"""Evaluation metrics for FireClaw embodied retrieval and incident graphs."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
import math
from pathlib import Path
from statistics import mean
import time
from typing import Any

from fireclaw_core.memory.embodied_memory import (
    MEMORY_RUNTIME_MODES,
    EmbodiedMemoryEvent,
    EmbodiedMemoryStore,
)


@dataclass(frozen=True)
class EmbodiedRetrievalCase:
    query: str
    runtime_mode: str
    expected_record_ids: tuple[str, ...]
    forbidden_record_ids: tuple[str, ...] = ()
    mission_id: str | None = None
    record_type: str | None = None


@dataclass(frozen=True)
class EmbodiedRetrievalCaseResult:
    query: str
    returned_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    forbidden_ids: tuple[str, ...]
    contamination_ids: tuple[str, ...]
    precision: float
    recall: float
    latency_ms: float


@dataclass(frozen=True)
class EmbodiedRetrievalReport:
    case_count: int
    mean_precision: float
    mean_recall: float
    false_retrieval_rate: float
    runtime_contamination_count: int
    mean_latency_ms: float
    p95_latency_ms: float
    results: tuple[EmbodiedRetrievalCaseResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IncidentReconstructionReport:
    mission_id: str
    runtime_mode: str
    event_count: int
    required_event_type_coverage: float
    missing_event_types: tuple[str, ...]
    provenance_coverage: float
    relation_chain_coverage: float
    missing_relation_transitions: tuple[str, ...]
    runtime_contamination_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IndexScalingAssessment:
    recommend_hnsw: bool
    recommend_rtree: bool
    evidence_sufficient: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_INCIDENT_EVENT_TYPES = frozenset({
    "command",
    "plan",
    "subtask",
    "observation",
    "safety_decision",
    "skill_invocation",
    "outcome",
})

DEFAULT_RELATION_TRANSITIONS = (
    ("plan", "caused_by", frozenset({"command"})),
    ("subtask", "subtask_of", frozenset({"plan"})),
    ("observation", "supports", frozenset({"safety_decision"})),
    ("skill_invocation", "follows", frozenset({"safety_decision", "skill_invocation"})),
    ("outcome", "caused_by", frozenset({"plan", "subtask"})),
)


def evaluate_embodied_retrieval(
    store: EmbodiedMemoryStore,
    cases: list[EmbodiedRetrievalCase],
    *,
    limit: int = 10,
) -> EmbodiedRetrievalReport:
    results: list[EmbodiedRetrievalCaseResult] = []
    total_returned = 0
    total_false = 0
    for case in cases:
        _validate_mode(case.runtime_mode)
        filters: dict[str, Any] = {}
        if case.mission_id is not None:
            filters["mission_id"] = case.mission_id
        if case.record_type is not None:
            filters["record_type"] = case.record_type
        started = time.perf_counter()
        hits = store.search_text(
            case.query,
            runtime_mode=case.runtime_mode,
            filters=filters,
            limit=limit,
        )
        latency_ms = (time.perf_counter() - started) * 1000.0
        returned = tuple(str(hit.get("record_id") or "") for hit in hits)
        returned_set = set(returned)
        expected = set(case.expected_record_ids)
        relevant = tuple(record_id for record_id in returned if record_id in expected)
        missing = tuple(record_id for record_id in case.expected_record_ids if record_id not in returned_set)
        forbidden = tuple(record_id for record_id in case.forbidden_record_ids if record_id in returned_set)
        contamination = tuple(
            str(hit.get("record_id") or "")
            for hit in hits
            if hit.get("runtime_mode") != case.runtime_mode
        )
        false_count = len(returned_set - expected) if expected else len(forbidden)
        total_returned += len(returned)
        total_false += false_count
        results.append(EmbodiedRetrievalCaseResult(
            query=case.query,
            returned_ids=returned,
            relevant_ids=relevant,
            missing_ids=missing,
            forbidden_ids=forbidden,
            contamination_ids=contamination,
            precision=(len(relevant) / len(returned) if returned else (1.0 if not expected else 0.0)),
            recall=(len(set(relevant)) / len(expected) if expected else 1.0),
            latency_ms=latency_ms,
        ))
    latencies = [result.latency_ms for result in results]
    return EmbodiedRetrievalReport(
        case_count=len(results),
        mean_precision=mean([result.precision for result in results]) if results else 0.0,
        mean_recall=mean([result.recall for result in results]) if results else 0.0,
        false_retrieval_rate=(total_false / total_returned if total_returned else 0.0),
        runtime_contamination_count=sum(len(result.contamination_ids) for result in results),
        mean_latency_ms=mean(latencies) if latencies else 0.0,
        p95_latency_ms=_percentile(latencies, 0.95),
        results=tuple(results),
    )


def evaluate_incident_reconstruction(
    store: EmbodiedMemoryStore,
    *,
    mission_id: str,
    runtime_mode: str,
    required_event_types: frozenset[str] = DEFAULT_INCIDENT_EVENT_TYPES,
    relation_transitions: tuple[
        tuple[str, str, frozenset[str]], ...
    ] = DEFAULT_RELATION_TRANSITIONS,
) -> IncidentReconstructionReport:
    _validate_mode(runtime_mode)
    mission_events = store.list_events(mission_id=mission_id)
    events = [event for event in mission_events if event.runtime_mode == runtime_mode]
    event_by_id = {event.event_id: event for event in events}
    present_types = {event.event_type for event in events}
    missing_types = tuple(sorted(required_event_types - present_types))
    provenance_count = sum(event.provenance is not None for event in events)
    relations = [
        relation
        for relation in store.list_relations(mission_id=mission_id)
        if relation.runtime_mode == runtime_mode
    ]
    observed_transitions: set[tuple[str, str, str]] = set()
    for relation in relations:
        source = event_by_id.get(relation.source_record_id)
        target = event_by_id.get(relation.target_record_id)
        if source is not None and target is not None:
            observed_transitions.add((source.event_type, relation.relation_type, target.event_type))
    missing_transitions: list[str] = []
    for source_type, relation_type, target_types in relation_transitions:
        if not any(
            (source_type, relation_type, target_type) in observed_transitions
            for target_type in target_types
        ):
            missing_transitions.append(
                f"{source_type} --{relation_type}--> {'|'.join(sorted(target_types))}"
            )
    return IncidentReconstructionReport(
        mission_id=mission_id,
        runtime_mode=runtime_mode,
        event_count=len(events),
        required_event_type_coverage=(
            (len(required_event_types) - len(missing_types)) / len(required_event_types)
            if required_event_types else 1.0
        ),
        missing_event_types=missing_types,
        provenance_coverage=(provenance_count / len(events) if events else 0.0),
        relation_chain_coverage=(
            (len(relation_transitions) - len(missing_transitions)) / len(relation_transitions)
            if relation_transitions else 1.0
        ),
        missing_relation_transitions=tuple(missing_transitions),
        runtime_contamination_count=sum(
            event.runtime_mode != runtime_mode for event in mission_events
        ),
    )


def assess_index_scaling(
    *,
    event_count: int | None,
    embedding_record_count: int | None,
    spatial_record_count: int | None,
    embedding_p95_latency_ms: float | None,
    spatial_p95_latency_ms: float | None,
) -> IndexScalingAssessment:
    measurements = (
        event_count,
        embedding_record_count,
        spatial_record_count,
        embedding_p95_latency_ms,
        spatial_p95_latency_ms,
    )
    if any(value is None for value in measurements):
        return IndexScalingAssessment(
            recommend_hnsw=False,
            recommend_rtree=False,
            evidence_sufficient=False,
            reasons=("Index changes require complete volume and p95 latency measurements.",),
        )
    assert embedding_record_count is not None
    assert spatial_record_count is not None
    assert embedding_p95_latency_ms is not None
    assert spatial_p95_latency_ms is not None
    recommend_hnsw = embedding_record_count >= 10_000 and embedding_p95_latency_ms >= 100.0
    recommend_rtree = spatial_record_count >= 50_000 and spatial_p95_latency_ms >= 100.0
    reasons = (
        f"embedding_records={embedding_record_count}, embedding_p95_ms={embedding_p95_latency_ms:.3f}",
        f"spatial_records={spatial_record_count}, spatial_p95_ms={spatial_p95_latency_ms:.3f}",
    )
    return IndexScalingAssessment(
        recommend_hnsw=recommend_hnsw,
        recommend_rtree=recommend_rtree,
        evidence_sufficient=True,
        reasons=reasons,
    )


def artifact_sizes(*paths: str | Path | None) -> dict[str, int]:
    return {
        str(Path(path)): Path(path).stat().st_size
        for path in paths
        if path is not None and Path(path).exists()
    }


def _percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * quantile) - 1)
    return ordered[index]


def _validate_mode(runtime_mode: str) -> None:
    if runtime_mode not in MEMORY_RUNTIME_MODES:
        raise ValueError(
            f"Invalid runtime_mode: {runtime_mode}. "
            f"Must be one of: {sorted(MEMORY_RUNTIME_MODES)}"
        )


ABLATION_VARIANTS = (
    "no_memory",
    "p0_only",
    "no_occlusion_guard",
    "no_interaction_analyzer",
    "no_temporal_vt",
    "eager_all_keyframes",
    "full_fireclaw_emem",
)


def _load_rgb_vlm_submodule(plugin_root: Path, mod_name: str, pkg_name: str = "_fireclaw_eval_rgb_pkg"):
    import importlib.util
    import sys
    from types import ModuleType

    if pkg_name not in sys.modules:
        pkg = ModuleType(pkg_name)
        pkg.__path__ = [str(plugin_root / "plugin")]
        sys.modules[pkg_name] = pkg
    full_name = f"{pkg_name}.{mod_name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    path = plugin_root / "plugin" / f"{mod_name}.py"
    spec = importlib.util.spec_from_file_location(full_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load plugin submodule {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


def evaluate_dynamic_rescue_ablation(
    variants: list[str] | tuple[str, ...] | None = None,
    *,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Run deterministic multi-scenario rescue ablation over FireClaw P0/P1/P2 modules."""
    import hashlib
    import json
    import tempfile

    from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
    from fireclaw_core.memory.entity_memory import EntityMemoryService
    from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer
    from fireclaw_core.memory.exploration_scheduler import ExplorationValueConfig, rank_revisit_targets
    from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
    from fireclaw_core.memory.robot_memory import RobotMemoryRecorder

    selected = tuple(variants) if variants is not None else ABLATION_VARIANTS
    unknown = set(selected) - set(ABLATION_VARIANTS)
    if unknown:
        raise ValueError(f"Unknown ablation variants: {sorted(unknown)}")

    root = plugin_root or (Path(__file__).resolve().parents[3] / "extensions" / "rgb-vlm")
    depth_mod = _load_rgb_vlm_submodule(root, "depth_grounding")
    vis_mod = _load_rgb_vlm_submodule(root, "visibility_invalidation")
    ia_mod = _load_rgb_vlm_submodule(root, "interaction_analyzer")
    ki_mod = _load_rgb_vlm_submodule(root, "keyframe_inspector")

    intrinsics = depth_mod.CameraIntrinsics(
        width=8, height=6, fx=4.0, fy=4.0, cx=4.0, cy=3.0, frame_id="camera_optical_frame"
    )
    tf = depth_mod.RigidTransform3D(
        translation=(0.0, 0.0, 0.4),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="camera_optical_frame",
    )

    variant_results: dict[str, dict[str, Any]] = {}
    for variant in selected:
        t0 = time.perf_counter()
        use_memory = variant != "no_memory"
        use_stale_invalidation = variant not in {"no_memory", "p0_only"}
        use_occlusion_guard = variant != "no_occlusion_guard"
        use_interaction_constraints = variant not in {"no_memory", "p0_only", "no_interaction_analyzer"}
        use_temporal_vt = variant != "no_temporal_vt"
        eager_keyframes = variant == "eager_all_keyframes"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = EmbodiedMemoryStore(tmp_dir / "embodied.jsonl")
            entity_mem = EntityMemoryService(
                store=store,
                resolver_producer=EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="eval-res"),
                runtime_mode="simulation",
            )
            extractor = EntityExtractionPipeline(
                store=store,
                entity_memory=entity_mem,
                runtime_mode="simulation",
            )
            recorder = RobotMemoryRecorder(
                robot_producer=EmbodiedMemoryProducer(store, producer_type="robot_adapter", producer_id="eval-rob"),
                sensor_producer=EmbodiedMemoryProducer(store, producer_type="sensor_adapter", producer_id="eval-sen"),
                perception_producer=EmbodiedMemoryProducer(store, producer_type="perception", producer_id="eval-vis"),
                entity_extraction_pipeline=extractor,
                runtime_mode="simulation",
            )
            facade = MissionMemoryFacade(store=store, entity_memory=entity_mem, runtime_mode="simulation")
            ctx = MemoryAccessContext(
                mission_id="m-eval",
                runtime_mode="simulation",
                requester_id="eval-planner",
                scopes=frozenset({"state.read"}),
            )

            def _seed(name: str, kind: str, xyz: tuple[float, float, float], ts: str, tag: str, track: str):
                obs_id = recorder.record_visual_observation(
                    mission_id="m-eval",
                    robot_id="robot-1",
                    subtask_id="t-eval",
                    sensor_id="rgb_camera",
                    observed_at=ts,
                    payload={
                        "observation_kind": "rgb_vlm_scene",
                        "authority": "advisory",
                        "position_status": "grounded",
                        "summary": f"看到{name}",
                        "image": {"sha256": tag, "relative_path": f"{tag}.jpg", "width": 8, "height": 6},
                        "entities": [{
                            "name": name,
                            "entity_kind": kind,
                            "confidence": 0.65,
                            "tracking_id": track,
                            "pose": {
                                "frame_id": "map",
                                "x": xyz[0],
                                "y": xyz[1],
                                "z": xyz[2],
                                "uncertainty_radius_m": 0.2,
                            },
                            "attributes": {"grounding": "aligned_depth_median", "position_status": "grounded", "authority": "advisory"},
                        }],
                    },
                )
                assert obs_id is not None
                return entity_mem.list_entities(mission_id="m-eval", include_stale=True, name=name)[0]

            # Scenario 1: Disappeared obstacle vs Scenario 3: Occluded victim
            box_xyz = tf.transform_point((0.0, 0.0, 3.5))
            vic_xyz = tf.transform_point((0.2, 0.0, 3.5))
            box_ent = _seed("临时木箱", "obstacle", box_xyz, "2026-12-09T09:00:00+00:00", "boximg", "trk-box")
            vic_ent = _seed("被困伤员A", "victim", vic_xyz, "2026-12-09T09:00:05+00:00", "vicimg", "trk-vic")

            clear_depth = depth_mod.DepthFrame(
                width=8, height=6, depths_m=tuple(4.5 for _ in range(48)),
                observed_at="2026-12-09T09:01:00+00:00", received_at=60.0,
                frame_id="camera_optical_frame", sensor_stamp=60.0,
            )
            occ_depth = depth_mod.DepthFrame(
                width=8, height=6, depths_m=tuple(1.2 for _ in range(48)),
                observed_at="2026-12-09T09:01:10+00:00", received_at=70.0,
                frame_id="camera_optical_frame", sensor_stamp=70.0,
            )
            occ_margin = 0.25 if use_occlusion_guard else 100.0

            if use_stale_invalidation:
                a_box = vis_mod.evaluate_entity_visibility(
                    entities=[{"entity_id": box_ent.entity_id, "canonical_name": "临时木箱", "pose": {"frame_id": "map", "x": box_xyz[0], "y": box_xyz[1], "z": box_xyz[2]}}],
                    detected_entities=[],
                    depth_frame=clear_depth,
                    intrinsics=intrinsics,
                    map_from_camera=tf,
                    occlusion_margin_m=occ_margin,
                )[0]
                if a_box.outcome == "clear_view_miss":
                    entity_mem.mark_entity_stale(
                        mission_id="m-eval", entity_id=box_ent.entity_id,
                        reason="clear_view_revisit_miss_x2", observed_at="2026-12-09T09:02:00+00:00",
                    )

                a_vic = vis_mod.evaluate_entity_visibility(
                    entities=[{"entity_id": vic_ent.entity_id, "canonical_name": "被困伤员A", "pose": {"frame_id": "map", "x": vic_xyz[0], "y": vic_xyz[1], "z": vic_xyz[2]}}],
                    detected_entities=[],
                    depth_frame=occ_depth,
                    intrinsics=intrinsics,
                    map_from_camera=tf,
                    occlusion_margin_m=occ_margin,
                )[0]
                if a_vic.outcome == "clear_view_miss":
                    entity_mem.mark_entity_stale(
                        mission_id="m-eval", entity_id=vic_ent.entity_id,
                        reason="false_clear_miss_under_occlusion", observed_at="2026-12-09T09:02:05+00:00",
                    )

            loc_box = facade.locate_entity(ctx, name="临时木箱") if use_memory else {"count": 0, "abstained": False}
            abstention_precision = 1.0 if (loc_box.get("count") == 0 and loc_box.get("abstained") is True) else 0.0
            vic_after = entity_mem.get_entity(mission_id="m-eval", entity_id=vic_ent.entity_id)
            false_invalidation_rate = 1.0 if (vic_after is not None and vic_after.status == "stale") else 0.0

            # Scenario 2: Environment hard constraint vs transient retry
            door_ent = _seed("防爆门", "exit", (2.0, 1.0, 0.4), "2026-12-09T09:03:00+00:00", "doorimg", "trk-door")
            if use_interaction_constraints:
                ia_res = ia_mod.analyze_interaction(ia_mod.InteractionAnalysisInput(
                    mission_id="m-eval", task_id="t-eval", robot_id="robot-1",
                    skill_name="navigate_to_point", operation_id="op-door",
                    execution_status="failed", inputs={"frame_id": "map", "x": 2.0, "y": 1.0},
                    error="blocked", failure_category="target_unreachable",
                    pre_frame=None, post_frame=None,
                    observed_at="2026-12-09T09:03:10+00:00",
                    target_entity={"entity_id": door_ent.entity_id, "canonical_name": "防爆门"},
                ))
                entity_mem.record_interaction_update(
                    mission_id="m-eval",
                    entity_id=door_ent.entity_id,
                    properties_updates=ia_res.properties_updates,
                    task_history_entry={"skill_name": "navigate_to_point", "outcome_attribution": ia_res.outcome_attribution},
                    observed_at="2026-12-09T09:03:10+00:00",
                )
            sched_res = rank_revisit_targets(
                entity_mem.list_entities(mission_id="m-eval", include_stale=True),
                config=ExplorationValueConfig(w_temporal=0.5 if use_temporal_vt else 0.0, w_semantic=0.5),
                frame_id="map", robot_x=0.0, robot_y=0.0, reference_at="2026-12-09T09:08:00+00:00",
                include_blocked=not use_interaction_constraints,
            ) if use_memory else []
            recommended_ids = {item.entity_id for item in sched_res}
            wasted_retry_rate = 0.0 if (use_memory and door_ent.entity_id not in recommended_ids) else 1.0

            # Scenario 4a: V_T aged stale item priority vs fresh equal-kind closer item
            old_stale = _seed("二楼气罐", "equipment", (3.0, 0.0, 0.4), "2026-12-09T09:00:00+00:00", "eq1", "trk-eq1")
            if use_stale_invalidation:
                entity_mem.mark_entity_stale(
                    mission_id="m-eval", entity_id=old_stale.entity_id,
                    reason="clear_view_revisit_miss_x2", observed_at="2026-12-09T09:01:00+00:00",
                )
            old_stale_proj = entity_mem.get_entity(mission_id="m-eval", entity_id=old_stale.entity_id)
            fresh_eq = _seed("近处气罐", "equipment", (1.2, 0.0, 0.4), "2026-12-09T09:09:50+00:00", "eq2", "trk-eq2")
            vt_ranked = rank_revisit_targets(
                [item for item in (old_stale_proj, fresh_eq) if item is not None],
                config=ExplorationValueConfig(w_temporal=0.7 if use_temporal_vt else 0.0, w_semantic=0.3),
                frame_id="map", robot_x=0.0, robot_y=0.0, reference_at="2026-12-09T09:10:00+00:00",
            ) if use_memory else []
            revisit_priority_recall = 1.0 if (vt_ranked and vt_ranked[0].entity_id == old_stale.entity_id) else 0.0

            # Scenario 4b: Stage-2 selective VLM lookup vs eager all-frame scan
            jpeg = b"\xff\xd8\xff\xe0DETAIL"
            sha = hashlib.sha256(jpeg).hexdigest()
            (tmp_dir / f"{sha}.jpg").write_bytes(jpeg)
            vlm_calls = 0

            def _mock_inspect(_msgs: Any, _timeout: int) -> str:
                nonlocal vlm_calls
                vlm_calls += 1
                return json.dumps({
                    "answer": "可见氧气瓶标签",
                    "confidence": 0.68,
                    "sufficient_evidence": True,
                    "cited_relative_paths": [f"{sha}.jpg"],
                    "observed_details": {"gas": "oxygen"},
                })

            frames_to_inspect = 4 if eager_keyframes else (1 if use_memory else 0)
            for _ in range(frames_to_inspect):
                raw = ki_mod.resolve_safe_archive_image(tmp_dir, f"{sha}.jpg", expected_sha256=sha, max_bytes=4096)
                ki_mod.inspect_keyframes_with_vlm(
                    ki_mod.KeyframeInspectionInput(
                        entity_id=old_stale.entity_id,
                        question="标签写的什么气体？",
                        keyframes=({"relative_path": f"{sha}.jpg"},),
                        image_bytes_by_path={f"{sha}.jpg": raw},
                        model="eval-mock",
                    ),
                    vlm_complete=_mock_inspect,
                )

            contamination = sum(1 for ev in store.list_events() if ev.runtime_mode != "simulation")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            variant_results[variant] = {
                "abstention_precision": abstention_precision,
                "false_invalidation_rate": false_invalidation_rate,
                "wasted_retry_rate": wasted_retry_rate,
                "revisit_priority_recall": revisit_priority_recall,
                "vlm_calls": vlm_calls,
                "runtime_contamination_count": contamination,
                "latency_ms": round(elapsed_ms, 3),
            }

    return {"variants": variant_results}


HYBRID_ABLATION_VARIANTS = (
    "no_semantic_zone_prior",
    "no_relative_anchor_standoff",
    "no_belief_bypass_replan",
    "full_hybrid_loop",
)

_HYBRID_CLEARANCE_M = 0.55


def _hybrid_eval_topology_spec(world_scope: Any) -> dict[str, Any]:
    """Return the deterministic two-zone, two-portal semantic topology spec."""
    return {
        "world_scope": world_scope.to_dict(),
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


def _seed_hybrid_entity(
    producer: Any,
    pipeline: Any,
    *,
    mission_id: str,
    event_id: str,
    runtime_mode: str,
    name: str,
    entity_kind: str,
    pose: tuple[float, float, float],
    camera_pose: tuple[float, float, float] | None = None,
    description: str = "",
    observed_at: str = "2026-12-10T08:00:00+00:00",
) -> str:
    """Record a grounded observation event and ingest its entity mention."""
    from fireclaw_core.memory.embodied_memory import SpatialMemoryContext

    cam = camera_pose if camera_pose is not None else pose
    payload: dict[str, Any] = {
        "observation_kind": "rgb_vlm_scene",
        "authority": "advisory",
        "position_status": "grounded",
        "camera_pose": {"frame_id": "map", "x": cam[0], "y": cam[1], "z": cam[2]},
        "entities": [{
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
            },
        }],
    }
    event = producer.record_event(
        mission_id=mission_id,
        event_id=event_id,
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        runtime_mode=runtime_mode,
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at=observed_at,
        confidence=0.9,
        pose=SpatialMemoryContext(
            frame_id="map",
            x=cam[0],
            y=cam[1],
            z=cam[2],
            uncertainty_radius_m=0.05,
        ),
        payload=payload,
    )
    report = pipeline.process_observation(event)
    if report.issues or len(report.entity_ids) != 1:
        raise RuntimeError(f"Failed to seed evaluation entity {name}: {report.issues}")
    return report.entity_ids[0]


def _validate_hybrid_nav_plan(
    facade: Any,
    ctx: Any,
    *,
    command: str,
    node_id: str,
    subtask_command: str,
    target: dict[str, Any],
) -> bool:
    """Build a single-subtask navigation plan and validate target binding against memory."""
    from types import SimpleNamespace

    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
    from fireclaw_core.mission.plan_artifact import validate_plan_target_binding

    plan = MissionPlan(
        intent="recon",
        command=command,
        subtasks=[
            MissionSubtask(
                node_id=node_id,
                robot_id="gazebo_turtlebot3",
                task_type="navigation",
                command=subtask_command,
                floor=None,
                target=target,
                capability_required="navigation",
                completion_goal="抵达目标停靠点",
            )
        ],
    )
    snapshot = SimpleNamespace(
        robot_state={},
        fleet_state={},
        memory_grounded_targets=facade.list_grounded_standoff_targets(ctx),
    )
    return not validate_plan_target_binding(plan, state_snapshot=snapshot)


def _eval_hybrid_scenario_a(
    facade: Any,
    ctx: Any,
    *,
    use_zone_graph: bool,
) -> tuple[bool, bool]:
    """Scenario A: Colloquial portal entry ('东屋北门口', outside_entry)."""
    if not use_zone_graph:
        legacy = facade.locate_entity(ctx, name="东屋北门口")
        return legacy.get("count", 0) > 0, False

    res = facade.resolve_semantic_spatial_target(
        ctx, portal_query="东屋北门口", relative_relation="outside_entry"
    )
    pose = res.get("standoff_pose")
    if res.get("abstained") is not False or res.get("portal_id") != "portal_east_north" or not pose:
        return False, False
    valid = _validate_hybrid_nav_plan(
        facade,
        ctx,
        command="去东屋北门口外侧看看",
        node_id="portal_north_watch",
        subtask_command="前往东屋北门口外侧停靠点",
        target={
            "frame_id": "map",
            "portal_id": res["portal_id"],
            "pose": {"x": pose["x"], "y": pose["y"], "yaw": pose.get("yaw", 0.0)},
        },
    )
    return valid, False


def _eval_hybrid_scenario_b(
    facade: Any,
    ctx: Any,
    *,
    use_zone_graph: bool,
    use_relative_anchor: bool,
    barrel_xy: tuple[float, float],
    crate_xy: tuple[float, float],
) -> tuple[bool, bool, bool]:
    """Scenario B: Behind-anchor lateral standoff around occluding barrel."""
    if not use_zone_graph:
        res = facade.resolve_semantic_spatial_target(
            ctx,
            anchor_name="蓝桶",
            relative_relation="behind",
            robot_pose=(-2.9, 0.0, 0.0),
            require_lateral_view=True,
        )
        return not res.get("abstained", True), False, False

    if not use_relative_anchor:
        res = facade.resolve_semantic_spatial_target(ctx, target_description="橙色箱子")
        entity_id = res.get("entity_id")
        standoffs = facade.list_grounded_standoff_targets(ctx)
        ray_pose = next(
            (
                item["standoff_pose"]
                for item in standoffs
                if item.get("entity_id") == entity_id
                and item.get("anchor_entity_id") is None
                and item.get("standoff_pose", {}).get("source")
                in {"observation_ray_standoff", "observation_camera_pose"}
            ),
            res.get("standoff_pose"),
        )
        if not ray_pose:
            return False, False, False
        lateral_ok = (
            abs(float(ray_pose["y"]) - crate_xy[1]) >= _HYBRID_CLEARANCE_M
            and math.hypot(float(ray_pose["x"]) - crate_xy[0], float(ray_pose["y"]) - crate_xy[1]) >= _HYBRID_CLEARANCE_M
            and math.hypot(float(ray_pose["x"]) - barrel_xy[0], float(ray_pose["y"]) - barrel_xy[1]) >= _HYBRID_CLEARANCE_M
        )
        return lateral_ok, lateral_ok, False

    res = facade.resolve_semantic_spatial_target(
        ctx,
        anchor_name="蓝桶",
        relative_relation="behind",
        robot_pose=(-2.9, 0.0, 0.0),
        require_lateral_view=True,
    )
    pose = res.get("standoff_pose")
    if res.get("abstained") is not False or not pose:
        return False, False, False
    crate_clear = math.hypot(float(pose["x"]) - crate_xy[0], float(pose["y"]) - crate_xy[1])
    barrel_clear = math.hypot(float(pose["x"]) - barrel_xy[0], float(pose["y"]) - barrel_xy[1])
    lateral_ok = (
        abs(float(pose["y"]) - crate_xy[1]) >= _HYBRID_CLEARANCE_M
        and crate_clear >= _HYBRID_CLEARANCE_M
        and barrel_clear >= _HYBRID_CLEARANCE_M
    )
    valid = _validate_hybrid_nav_plan(
        facade,
        ctx,
        command="绕到蓝桶后面的橙色箱子侧面查看",
        node_id="lateral_crate_view",
        subtask_command="前往蓝桶后方橙色箱子侧向停靠点",
        target={
            "frame_id": "map",
            "entity_id": res["entity_id"],
            "anchor_entity_id": res["anchor_entity_id"],
            "pose": {"x": pose["x"], "y": pose["y"], "yaw": pose.get("yaw", 0.0)},
        },
    )
    return (lateral_ok and valid), lateral_ok, False


def _eval_hybrid_scenario_c(
    facade: Any,
    ctx: Any,
    *,
    use_zone_graph: bool,
    use_belief_bypass: bool,
    captured_at: str,
) -> tuple[bool, bool, bool]:
    """Scenario C: Blocked portal belief projection and conditional loop bypass."""
    from fireclaw_core.mission.world_state_belief import WorldStateBeliefBuilder

    res = facade.resolve_semantic_spatial_target(
        ctx, portal_query="东屋北门", relative_relation="outside_entry"
    )
    if not use_zone_graph:
        return False, False, False

    if not use_belief_bypass:
        north_pose = facade.zone_graph.portal("portal_east_north").outside_standoff_poses["corridor_west"]
        accepted = _validate_hybrid_nav_plan(
            facade,
            ctx,
            command="前往东屋北门口查看",
            node_id="blocked_north_attempt",
            subtask_command="强行前往东屋北门",
            target={
                "frame_id": "map",
                "portal_id": "portal_east_north",
                "pose": {
                    "x": north_pose["x"],
                    "y": north_pose["y"],
                    "yaw": north_pose.get("yaw", 0.0),
                },
            },
        )
        return accepted, accepted, not accepted

    beliefs = WorldStateBeliefBuilder(default_max_age_seconds=60.0).build(
        tuple(facade.zone_graph.to_belief_observations()),
        captured_at=captured_at,
    )
    by_subject = {(b.subject_id, b.kind): b for b in beliefs}
    north_blocked = by_subject[("portal_east_north", "passage_open")].value is False
    south_open = by_subject[("portal_east_south", "passage_open")].value is True
    alt = res.get("alternate_entry") or {}
    alt_pose = alt.get("standoff_pose")
    if not (north_blocked and south_open and alt.get("portal_id") == "portal_east_south" and alt_pose):
        return False, False, False
    valid = _validate_hybrid_nav_plan(
        facade,
        ctx,
        command="北门受阻，改道东屋南门外侧查看",
        node_id="bypass_south_watch",
        subtask_command="前往东屋南门绕行停靠点",
        target={
            "frame_id": "map",
            "portal_id": alt["portal_id"],
            "pose": {"x": alt_pose["x"], "y": alt_pose["y"], "yaw": alt_pose.get("yaw", 0.0)},
        },
    )
    return valid, valid, False


def _eval_hybrid_scenario_d(
    facade: Any,
    ctx: Any,
    *,
    use_zone_graph: bool,
    zone_graph_oracle: Any,
) -> tuple[bool, bool]:
    """Scenario D: Exclude burning zone and select safe corridor crate."""
    if not use_zone_graph:
        loc = facade.locate_entity(ctx, name="红色储物箱")
        locations = loc.get("locations") or []
        if not locations:
            return False, False
        top_pose = locations[0].get("current_pose") or {}
        if "x" not in top_pose or "y" not in top_pose:
            return False, False
        zone = zone_graph_oracle.find_zone_for_pose(float(top_pose["x"]), float(top_pose["y"]))
        in_fire_zone = zone is not None and zone.hazard_level == "fire"
        return (not in_fire_zone), in_fire_zone

    res = facade.resolve_semantic_spatial_target(
        ctx, target_description="红箱子", include_zone="西走廊", exclude_zone="东屋"
    )
    pose = res.get("standoff_pose")
    if res.get("abstained") is not False or res.get("zone_id") != "corridor_west" or not pose:
        return False, False
    zone = facade.zone_graph.zone("corridor_west")
    if zone.hazard_level == "fire":
        return False, True
    valid = _validate_hybrid_nav_plan(
        facade,
        ctx,
        command="去西走廊红箱子旁查看，避开东屋",
        node_id="safe_corridor_crate",
        subtask_command="前往西走廊红色储物箱停靠点",
        target={
            "frame_id": "map",
            "entity_id": res["entity_id"],
            "pose": {"x": pose["x"], "y": pose["y"], "yaw": pose.get("yaw", 0.0)},
        },
    )
    return valid, False


def evaluate_colloquial_hybrid_ablation(
    variants: Sequence[str] | None = None,
    *,
    runtime_mode: str = "simulation",
) -> dict[str, Any]:
    """Run deterministic 4-arm ablation over semantic zones, relative standoffs, and belief bypass."""
    import tempfile

    from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer
    from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline
    from fireclaw_core.memory.entity_memory import EntityMemoryService
    from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
    from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
    from fireclaw_core.memory.world_scope import WorldMemoryScope

    _validate_mode(runtime_mode)
    selected = tuple(variants) if variants is not None else HYBRID_ABLATION_VARIANTS
    unknown = set(selected) - set(HYBRID_ABLATION_VARIANTS)
    if unknown:
        raise ValueError(f"Unknown ablation variants: {sorted(unknown)}")

    world_scope = WorldMemoryScope("fireclaw-eval", "loop-fire-rescue-v1", "v1", "map", "team")
    topology_spec = _hybrid_eval_topology_spec(world_scope)
    barrel_xy = (-2.0, 0.0)
    crate_xy = (-1.4, 0.0)

    variant_results: dict[str, dict[str, Any]] = {}
    for variant in selected:
        t0 = time.perf_counter()
        use_zone_graph = variant != "no_semantic_zone_prior"
        use_relative_anchor = variant not in {"no_semantic_zone_prior", "no_relative_anchor_standoff"}
        use_belief_bypass = variant not in {"no_semantic_zone_prior", "no_belief_bypass_replan"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = EmbodiedMemoryStore(tmp_dir / "embodied.jsonl", world_scope=world_scope)
            entity_mem = EntityMemoryService(
                store=store,
                resolver_producer=EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="eval-res"),
                runtime_mode=runtime_mode,
            )
            pipeline = EntityExtractionPipeline(store=store, entity_memory=entity_mem, runtime_mode=runtime_mode)
            producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="eval-cam")
            zone_graph = SemanticZoneGraph.from_mapping(topology_spec, world_scope=world_scope) if use_zone_graph else None
            oracle_graph = SemanticZoneGraph.from_mapping(topology_spec, world_scope=world_scope)
            facade = MissionMemoryFacade(
                store=store,
                runtime_mode=runtime_mode,
                entity_memory=entity_mem,
                zone_graph=zone_graph,
            )
            ctx = MemoryAccessContext(
                mission_id="m-hybrid-eval",
                runtime_mode=runtime_mode,
                requester_id="eval-planner",
                scopes=frozenset({"state.read"}),
            )

            # Seed Scenario B entities (occluding barrel + target crate behind it)
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-barrel",
                runtime_mode=runtime_mode, name="blue_supply_barrel", entity_kind="equipment",
                pose=(barrel_xy[0], barrel_xy[1], 0.2), camera_pose=(-2.9, 0.0, 0.2),
                description="蓝色物资桶", observed_at="2026-12-10T08:00:00+00:00",
            )
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-crate-orange",
                runtime_mode=runtime_mode, name="rescue_crate_orange", entity_kind="equipment",
                pose=(crate_xy[0], crate_xy[1], 0.2), camera_pose=(-2.9, 0.0, 0.2),
                description="蓝桶后面的橙色箱子", observed_at="2026-12-10T08:00:05+00:00",
            )

            res_a, ill_a = _eval_hybrid_scenario_a(facade, ctx, use_zone_graph=use_zone_graph)
            res_b, lat_b, ill_b = _eval_hybrid_scenario_b(
                facade, ctx, use_zone_graph=use_zone_graph, use_relative_anchor=use_relative_anchor,
                barrel_xy=barrel_xy, crate_xy=crate_xy,
            )

            # Seed Scenario C obstacle blocking portal_east_north
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-north-block",
                runtime_mode=runtime_mode, name="collapse_debris_block", entity_kind="obstacle",
                pose=(0.05, 1.15, 0.1), camera_pose=(-0.9, 1.15, 0.2),
                description="东屋北门坍塌障碍", observed_at="2026-12-10T08:01:00+00:00",
            )
            res_c, byp_c, ill_c = _eval_hybrid_scenario_c(
                facade, ctx, use_zone_graph=use_zone_graph, use_belief_bypass=use_belief_bypass,
                captured_at="2026-12-10T08:01:10+00:00",
            )

            # Seed Scenario D fire hotspot + safe corridor crate + burning storage crate
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-east-fire",
                runtime_mode=runtime_mode, name="fire_hotspot", entity_kind="fire_source",
                pose=(2.0, 0.0, 0.2), camera_pose=(1.0, 0.0, 0.2),
                description="东屋明火点", observed_at="2026-12-10T08:02:00+00:00",
            )
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-red-corridor",
                runtime_mode=runtime_mode, name="red_crate_corridor", entity_kind="equipment",
                pose=(-2.0, -1.0, 0.2), camera_pose=(-2.75, -1.0, 0.2),
                description="红色储物箱", observed_at="2026-12-10T08:02:10+00:00",
            )
            _seed_hybrid_entity(
                producer, pipeline, mission_id="m-hybrid-eval", event_id="obs-red-storage",
                runtime_mode=runtime_mode, name="red_crate_storage", entity_kind="equipment",
                pose=(2.0, 0.5, 0.2), camera_pose=(1.25, 0.5, 0.2),
                description="红色储物箱", observed_at="2026-12-10T08:02:20+00:00",
            )
            oracle_graph.sync_entities(entity_mem.list_entities(mission_id="m-hybrid-eval", include_stale=True))
            res_d, ill_d = _eval_hybrid_scenario_d(
                facade, ctx, use_zone_graph=use_zone_graph, zone_graph_oracle=oracle_graph,
            )

            resolved_flags = (res_a, res_b, res_c, res_d)
            illegal_flags = (ill_a, ill_b, ill_c, ill_d)
            contamination = sum(1 for ev in store.list_events() if ev.runtime_mode != runtime_mode)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            variant_results[variant] = {
                "colloquial_resolution_accuracy": sum(resolved_flags) / len(resolved_flags),
                "illegal_entry_rate": sum(illegal_flags) / len(illegal_flags),
                "bypass_completion_rate": 1.0 if byp_c else 0.0,
                "lateral_standoff_success_rate": 1.0 if lat_b else 0.0,
                "runtime_contamination_count": contamination,
                "latency_ms": round(elapsed_ms, 3),
            }

    return {"runtime_mode": runtime_mode, "variants": variant_results}

