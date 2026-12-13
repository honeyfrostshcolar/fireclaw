"""Tests for P2.3 periodic consolidation, nearby context aggregation, and ablation eval."""

from __future__ import annotations

from pathlib import Path

import pytest

from fireclaw_core.agent.robot import RobotState
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.consolidation import ConsolidationConfig, FireClawConsolidationEngine
from fireclaw_core.memory.consolidation_coordinator import MemoryConsolidationCoordinator
from fireclaw_core.memory.consolidation_state import ConsolidationStateStore
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer
from fireclaw_core.memory.embodied_memory_eval import evaluate_dynamic_rescue_ablation
from fireclaw_core.memory.mission_memory_facade import (
    MEMORY_RESTRICTED_READ_SCOPE,
    MemoryAccessContext,
    MissionMemoryFacade,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope


def test_periodic_consolidation_triggers_on_stride_and_preserves_terminal_boundary(tmp_path: Path) -> None:
    gateway = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(),
        plugin_configs={},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
    ))
    producer = gateway._skill_memory_producer
    for idx in range(5):
        producer.record_event(
            mission_id="m-per",
            event_type="skill_invocation",
            evidence_kind="runtime_evidence",
            payload={"step": idx},
            runtime_mode="simulation",
            source_type="skill_runtime",
            robot_id="robot-1",
            subtask_id="sub-1",
            observed_at=f"2026-12-09T10:00:0{idx}+00:00",
        )
    events = gateway.embodied_memory.list_events(mission_id="m-per")
    state_store = ConsolidationStateStore(tmp_path / "consolidation_state.jsonl")
    coordinator = MemoryConsolidationCoordinator(
        engine=FireClawConsolidationEngine(
            store=gateway.embodied_memory,
            producer=EmbodiedMemoryProducer(
                gateway.embodied_memory,
                producer_type="memory_consolidator",
                producer_id="test-consolidator",
            ),
            config=ConsolidationConfig(min_events_per_episode=2),
        ),
        state_store=state_store,
        store=gateway.embodied_memory,
        lock_path=tmp_path / "consolidation.lock",
    )

    # Below elapsed threshold -> skipped
    assert coordinator.request_periodic_boundary(
        mission_id="m-per",
        runtime_mode="simulation",
        scope_kind="subtask",
        robot_id="robot-1",
        subtask_id="sub-1",
        latest_event_id=events[-1].event_id,
        through_sequence=len(events),
        elapsed_seconds=15.0,
        min_interval_seconds=60.0,
        min_new_events=4,
    ) is None

    # Meets elapsed & stride thresholds -> reserves and consolidates without ending subtask
    boundary = coordinator.request_periodic_boundary(
        mission_id="m-per",
        runtime_mode="simulation",
        scope_kind="subtask",
        robot_id="robot-1",
        subtask_id="sub-1",
        latest_event_id=events[-1].event_id,
        through_sequence=len(events),
        elapsed_seconds=65.0,
        min_interval_seconds=60.0,
        min_new_events=4,
    )
    assert boundary is not None and boundary.trigger_reason == "periodic_runtime"
    run1 = coordinator.run_pending_once()
    assert run1.processed == 1

    # Add trailing events & close subtask -> consolidates ONLY remaining range cleanly
    for idx in range(2):
        producer.record_event(
            mission_id="m-per",
            event_type="outcome",
            evidence_kind="runtime_evidence",
            payload={"status": "succeeded", "tail": idx},
            runtime_mode="simulation",
            source_type="skill_runtime",
            robot_id="robot-1",
            subtask_id="sub-1",
            observed_at=f"2026-12-09T10:01:3{idx}+00:00",
        )
    all_events = gateway.embodied_memory.list_events(mission_id="m-per")
    coordinator.request_terminal_boundary(
        mission_id="m-per",
        runtime_mode="simulation",
        scope_kind="subtask",
        robot_id="robot-1",
        subtask_id="sub-1",
        terminal_event_id=all_events[-1].event_id,
        terminal_status="succeeded",
        through_sequence=len(all_events),
    )
    run2 = coordinator.run_pending_once()
    assert run2.processed == 1


def test_get_current_context_includes_nearby_active_entities_only_when_requested(tmp_path: Path) -> None:
    gw = FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(),
        plugin_configs={},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WorldMemoryScope("w", "map", "v1", "map", "team"),
    ))
    gw.robot_memory_recorder.record_snapshot(
        mission_id="m-ctx",
        robot_state=RobotState(
            robot_id="robot-1",
            mode="simulation",
            dry_run=False,
            online=True,
            battery_percent=95.0,
            current_floor=1,
            available_sensors=["rgb_camera"],
            supports_real_execution=True,
            pose={"frame_id": "map", "x": 1.0, "y": 1.0, "yaw": 0.0},
        ),
        environment_state=None,
        subtask_id="t-1",
        observed_at="2026-12-09T10:00:00+00:00",
    )
    gw.robot_memory_recorder.record_visual_observation(
        mission_id="m-ctx",
        robot_id="robot-1",
        subtask_id="t-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T10:00:01+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": "近处安全出口",
            "image": {"sha256": "c1", "relative_path": "c1.jpg", "width": 8, "height": 6},
            "entities": [{"name": "北门", "entity_kind": "exit", "confidence": 0.65,
                          "pose": {"frame_id": "map", "x": 2.5, "y": 1.0, "z": 0.5, "uncertainty_radius_m": 0.2}}],
        },
    )
    facade = MissionMemoryFacade(store=gw.embodied_memory, entity_memory=gw.entity_memory, runtime_mode="simulation")
    ctx = MemoryAccessContext(
        mission_id="m-ctx",
        runtime_mode="simulation",
        requester_id="op",
        scopes=frozenset({"state.read", MEMORY_RESTRICTED_READ_SCOPE}),
    )

    default_ctx = facade.get_current_context(ctx, reference_at="2026-12-09T10:01:00+00:00")
    assert "nearby_entities" not in default_ctx

    enriched = facade.get_current_context(ctx, reference_at="2026-12-09T10:01:00+00:00", include_nearby_context=True)
    assert len(enriched["nearby_entities"]) == 1
    assert enriched["nearby_entities"][0]["canonical_name"] == "北门"


def test_dynamic_rescue_ablation_harness_separates_full_system_from_ablations() -> None:
    report = evaluate_dynamic_rescue_ablation()
    by_variant = report["variants"]
    full = by_variant["full_fireclaw_emem"]
    assert full["false_invalidation_rate"] == 0.0
    assert full["wasted_retry_rate"] == 0.0
    assert full["abstention_precision"] == 1.0
    assert full["runtime_contamination_count"] == 0
    assert by_variant["no_occlusion_guard"]["false_invalidation_rate"] > full["false_invalidation_rate"]
    assert by_variant["no_interaction_analyzer"]["wasted_retry_rate"] > full["wasted_retry_rate"]
    assert by_variant["p0_only"]["abstention_precision"] < full["abstention_precision"]
    assert by_variant["no_temporal_vt"]["revisit_priority_recall"] < full["revisit_priority_recall"]
    assert full["vlm_calls"] < by_variant["eager_all_keyframes"]["vlm_calls"]


def test_evaluate_colloquial_hybrid_ablation_verifies_full_loop_dominance() -> None:
    from fireclaw_core.memory.embodied_memory_eval import (
        HYBRID_ABLATION_VARIANTS,
        evaluate_colloquial_hybrid_ablation,
    )

    report = evaluate_colloquial_hybrid_ablation(runtime_mode="simulation")
    assert report["runtime_mode"] == "simulation"
    variants = report["variants"]
    assert set(variants) == set(HYBRID_ABLATION_VARIANTS) == {
        "no_semantic_zone_prior",
        "no_relative_anchor_standoff",
        "no_belief_bypass_replan",
        "full_hybrid_loop",
    }
    full = variants["full_hybrid_loop"]
    assert full["colloquial_resolution_accuracy"] == 1.0
    assert full["illegal_entry_rate"] == 0.0
    assert full["bypass_completion_rate"] == 1.0
    assert full["lateral_standoff_success_rate"] == 1.0
    assert full["runtime_contamination_count"] == 0
    assert full["latency_ms"] >= 0.0

    for ablated in ("no_semantic_zone_prior", "no_relative_anchor_standoff", "no_belief_bypass_replan"):
        assert variants[ablated]["colloquial_resolution_accuracy"] < full["colloquial_resolution_accuracy"]
        assert variants[ablated]["runtime_contamination_count"] == 0
        assert variants[ablated]["latency_ms"] >= 0.0

    assert variants["no_semantic_zone_prior"]["bypass_completion_rate"] == 0.0
    assert variants["no_semantic_zone_prior"]["lateral_standoff_success_rate"] == 0.0
    assert variants["no_semantic_zone_prior"]["illegal_entry_rate"] > full["illegal_entry_rate"]
    assert variants["no_relative_anchor_standoff"]["lateral_standoff_success_rate"] == 0.0
    assert variants["no_belief_bypass_replan"]["bypass_completion_rate"] == 0.0
    assert variants["no_belief_bypass_replan"]["illegal_entry_rate"] > full["illegal_entry_rate"]

    subset = evaluate_colloquial_hybrid_ablation(("full_hybrid_loop",), runtime_mode="real")
    assert subset["runtime_mode"] == "real"
    assert set(subset["variants"]) == {"full_hybrid_loop"}
    assert subset["variants"]["full_hybrid_loop"]["colloquial_resolution_accuracy"] == 1.0
    assert subset["variants"]["full_hybrid_loop"]["runtime_contamination_count"] == 0

    with pytest.raises(ValueError, match="Unknown"):
        evaluate_colloquial_hybrid_ablation(("unknown_variant",))
    with pytest.raises(ValueError, match="runtime_mode"):
        evaluate_colloquial_hybrid_ablation(runtime_mode="invalid_mode")
