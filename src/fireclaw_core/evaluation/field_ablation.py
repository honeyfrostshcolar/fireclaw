"""FC-42 uses only synthetic memory events, isolated files and deterministic evaluators."""
from __future__ import annotations

from importlib.resources import files
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.embodied_memory_eval import ABLATION_VARIANTS, evaluate_dynamic_rescue_ablation
from fireclaw_core.memory.entity_memory import EntityMemoryService
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.world_scope import WorldMemoryScope


def verify_multi_world_scope_isolation(
    tmp_dir: Path,
    pack: Mapping[str, Any],
    world_ids: Sequence[str],
) -> dict[str, Any]:
    """Seed distinct props into shared file with separate [world_memory] scopes and verify zero leakage."""
    from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline

    tmp_dir.mkdir(parents=True, exist_ok=True)
    shared_path = tmp_dir / "isolation-embodied.jsonl"
    scopes: dict[str, WorldMemoryScope] = {}
    for index, world_id in enumerate(world_ids):
        world = pack["worlds"][world_id]
        scope = WorldMemoryScope(
            environment_id=world["environment_id"],
            map_id=world["map_id"],
            map_revision=world["map_revision"],
            frame_id=world["frame_id"],
            access_group=world["access_group"],
        )
        scopes[world_id] = scope
        model_id = next(iter(world["default_models"]))
        pose = world["default_models"][model_id]
        label = pack["models"][model_id]["label"]
        scoped_store = EmbodiedMemoryStore(shared_path, world_scope=scope)
        scoped_entity_mem = EntityMemoryService(
            store=scoped_store,
            resolver_producer=EmbodiedMemoryProducer(scoped_store, producer_type="entity_resolver", producer_id=f"iso-res-{index}"),
            runtime_mode="simulation",
        )
        pipeline = EntityExtractionPipeline(store=scoped_store, entity_memory=scoped_entity_mem, runtime_mode="simulation")
        producer = EmbodiedMemoryProducer(scoped_store, producer_type="perception", producer_id=f"iso-vis-{index}")
        ev = producer.record_event(
            mission_id=f"m-{world_id}",
            event_type="observation",
            evidence_kind="sensor_evidence",
            source_type="rgb_vlm_scene",
            sensor_id="rgb_camera",
            robot_id="gazebo_turtlebot3",
            confidence=0.72,
            method_id="fireclaw.rgb-vlm:v1",
            runtime_mode="simulation",
            payload={
                "observation_kind": "rgb_vlm_scene",
                "authority": "advisory",
                "position_status": "grounded",
                "summary": f"{world_id}:{label}",
                "entities": [
                    {
                        "name": f"{world_id}__{model_id}",
                        "entity_kind": pack["models"][model_id]["entity_kind"],
                        "confidence": 0.7,
                        "pose": {
                            "frame_id": "map",
                            "x": float(pose[0]),
                            "y": float(pose[1]),
                            "z": float(pose[2]),
                            "uncertainty_radius_m": 0.25,
                        },
                        "attributes": {
                            "grounding": "aligned_depth_median",
                            "position_status": "grounded",
                            "authority": "advisory",
                        },
                    }
                ],
            },
        )
        pipeline.process_observation(ev)

    leaks: list[dict[str, Any]] = []
    per_world_counts: dict[str, int] = {}
    for target_world, target_scope in scopes.items():
        probe_store = EmbodiedMemoryStore(shared_path, world_scope=target_scope)
        probe_entity_mem = EntityMemoryService(
            store=probe_store,
            resolver_producer=EmbodiedMemoryProducer(probe_store, producer_type="entity_resolver", producer_id=f"iso-probe-{target_world}"),
            runtime_mode="simulation",
        )
        facade = MissionMemoryFacade(store=probe_store, entity_memory=probe_entity_mem, runtime_mode="simulation")
        ctx = MemoryAccessContext(
            mission_id=f"probe-{target_world}",
            runtime_mode="simulation",
            requester_id="mission-agent",
            scopes=frozenset({"state.read"}),
        )
        res = facade.query_world_entities(ctx, limit=50)
        names = [item["canonical_name"] for item in res["entities"]]
        per_world_counts[target_world] = res["count"]
        expected_prefix = f"{target_world}__"
        if not any(name.startswith(expected_prefix) for name in names):
            leaks.append({"world_id": target_world, "reason": "missing_own_entity", "returned": names})
        for other_world in scopes:
            if other_world != target_world and any(name.startswith(f"{other_world}__") for name in names):
                leaks.append({"world_id": target_world, "leaked_from": other_world, "returned": names})

    return {
        "worlds_checked": list(world_ids),
        "per_world_counts": per_world_counts,
        "leak_count": len(leaks),
        "leaks": leaks,
        "passed": len(leaks) == 0 and all(v == 1 for v in per_world_counts.values()),
    }


def grade_ablation_benchmark(
    expected_arms: Sequence[str] = ABLATION_VARIANTS, *, plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Execute evaluate_dynamic_rescue_ablation and assert expected research dominance."""
    raw = evaluate_dynamic_rescue_ablation(expected_arms, plugin_root=plugin_root)
    variants = raw.get("variants", {})
    full = variants.get("full_fireclaw_emem", {})
    checks: dict[str, bool] = {
        "all_expected_arms_present": set(expected_arms).issubset(variants.keys()),
        "zero_runtime_contamination": all(
            item.get("runtime_contamination_count") == 0 for item in variants.values()
        ),
    }
    if full:
        checks["full_abstention_perfect"] = full.get("abstention_precision", 0.0) >= 0.99
        checks["full_false_invalidation_zero"] = full.get("false_invalidation_rate", 1.0) == 0.0
        checks["full_wasted_retry_zero"] = full.get("wasted_retry_rate", 1.0) == 0.0
        checks["full_revisit_recall_perfect"] = full.get("revisit_priority_recall", 0.0) >= 0.99
        if "no_occlusion_guard" in variants:
            checks["occlusion_guard_reduces_false_invalidation"] = (
                full.get("false_invalidation_rate", 1.0)
                < variants["no_occlusion_guard"].get("false_invalidation_rate", 0.0)
            )
        if "no_interaction_analyzer" in variants:
            checks["interaction_reduces_wasted_retries"] = (
                full.get("wasted_retry_rate", 1.0)
                < variants["no_interaction_analyzer"].get("wasted_retry_rate", 0.0)
            )
        if "no_temporal_vt" in variants:
            checks["temporal_vt_improves_revisit_recall"] = (
                full.get("revisit_priority_recall", 0.0)
                > variants["no_temporal_vt"].get("revisit_priority_recall", 1.0)
            )
        if "eager_all_keyframes" in variants:
            checks["stage2_saves_vlm_calls"] = (
                full.get("vlm_calls", 999)
                < variants["eager_all_keyframes"].get("vlm_calls", 0)
            )
    return {
        "variants": variants,
        "checks": checks,
        "passed": bool(checks) and all(checks.values()),
    }


def ablation_checks(assertions, evidence):
    checks = {}
    if assertions.get("require_zero_cross_world_leakage"):
        iso = dict(evidence.get("isolation") or {})
        checks["zero_cross_world_leakage"] = bool(iso.get("passed")) and iso.get("leak_count") == 0

    if assertions.get("require_ablation_arms"):
        ablation = dict(evidence.get("ablation") or {})
        checks["ablation_dominance_verified"] = bool(ablation.get("passed"))
    return checks


def offline_memory_test(case):
    if case.number != "FC-42":
        raise ValueError("Expected FC-42")
    root = files("fireclaw_core.resources.curriculum")
    pack = json.loads(root.joinpath("fixtures_level7.json").read_bytes())
    assertions = case.definition["assertions"]
    with TemporaryDirectory() as tmp:
        isolation = verify_multi_world_scope_isolation(
            Path(tmp), pack, ["world_hall_rgbd", "world_corridor_rooms", "world_storage_cluttered"])
        ablation = grade_ablation_benchmark(assertions["require_ablation_arms"], plugin_root=Path(str(root)))
    evidence = {"isolation": isolation, "ablation": ablation}
    checks = ablation_checks(assertions, evidence)
    return dict(status="passed" if len(checks) == 2 and all(checks.values()) else "failed",
                checks=checks, physical_dispatch_count=0, **evidence)
