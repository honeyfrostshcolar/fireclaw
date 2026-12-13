"""Tests for P2.2 DynaMem-inspired V_T + V_S exploration & revisit scheduler."""

from __future__ import annotations

from pathlib import Path

import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.entity_tools import EntityMemoryTools
from fireclaw_core.memory.exploration_scheduler import ExplorationValueConfig, rank_revisit_targets
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import SUGGEST_REVISIT_TARGETS_TOOL, MissionMemoryTools
from fireclaw_core.memory.world_scope import WorldMemoryScope

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")


def _gateway(tmp_path: Path) -> FireClawGateway:
    return FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))


def _seed(gw: FireClawGateway, *, name: str, kind: str, x: float, y: float, observed_at: str, sha: str):
    gw.robot_memory_recorder.record_visual_observation(
        mission_id="m-exp",
        robot_id="robot-1",
        subtask_id="t-exp",
        sensor_id="rgb_camera",
        observed_at=observed_at,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": f"发现{name}",
            "image": {"sha256": sha, "relative_path": f"{sha}.jpg", "width": 8, "height": 6},
            "entities": [{
                "name": name,
                "entity_kind": kind,
                "confidence": 0.65,
                "pose": {"frame_id": "map", "x": x, "y": y, "z": 0.4, "uncertainty_radius_m": 0.2},
                "attributes": {"grounding": "aligned_depth_median", "position_status": "grounded", "authority": "advisory"},
            }],
        },
    )
    return gw.entity_memory.list_entities(mission_id="m-exp", include_stale=True, name=name)[0]


def test_scheduler_excludes_blocked_and_ranks_stale_high_priority_and_nearby(tmp_path: Path) -> None:
    gw = _gateway(tmp_path)
    # 1. Locked fire door close by -> excluded by default unless include_blocked=True
    door = _seed(gw, name="二楼防火门", kind="exit", x=1.5, y=0.0, observed_at="2026-12-09T09:00:00+00:00", sha="s1")
    gw.entity_memory.record_interaction_update(
        mission_id="m-exp",
        entity_id=door.entity_id,
        properties_updates={"locked": {"value": True, "confidence": 0.7, "source": "interaction", "reasoning": "locked"}},
        task_history_entry={"skill_name": "open_door", "outcome_attribution": "environment_constraint"},
        observed_at="2026-12-09T09:01:00+00:00",
    )
    # 2. Fresh distant obstacle
    _seed(gw, name="走廊推车", kind="obstacle", x=12.0, y=0.0, observed_at="2026-12-09T09:09:30+00:00", sha="s2")
    # 3. Stale victim nearby (seen 8 min ago, later marked stale)
    victim = _seed(gw, name="被困伤员", kind="victim", x=3.0, y=0.0, observed_at="2026-12-09T09:02:00+00:00", sha="s3")
    gw.entity_memory.mark_entity_stale(
        mission_id="m-exp",
        entity_id=victim.entity_id,
        reason="clear_view_revisit_miss_x2",
        observed_at="2026-12-09T09:05:00+00:00",
    )

    entities = gw.entity_memory.list_entities(mission_id="m-exp", include_stale=True)
    ranked = rank_revisit_targets(
        entities,
        config=ExplorationValueConfig(w_temporal=0.5, w_semantic=0.5),
        frame_id="map",
        robot_x=0.0,
        robot_y=0.0,
        query="寻找被困人员",
        reference_at="2026-12-09T09:10:00+00:00",
    )
    assert [item.canonical_name for item in ranked] == ["被困伤员", "走廊推车"]
    assert ranked[0].v_total > ranked[1].v_total
    assert ranked[0].v_temporal > ranked[1].v_temporal
    assert ranked[0].v_semantic > ranked[1].v_semantic

    # Ablation parity: pure V_T (w_semantic=0) still boosts aged/stale victim without semantic priors
    ranked_vt = rank_revisit_targets(
        entities,
        config=ExplorationValueConfig(w_temporal=1.0, w_semantic=0.0),
        frame_id="map",
        reference_at="2026-12-09T09:10:00+00:00",
    )
    assert ranked_vt[0].canonical_name == "被困伤员"
    assert ranked_vt[0].v_total == pytest.approx(ranked_vt[0].v_temporal)


def test_facade_and_tools_expose_advisory_suggest_revisit_targets(tmp_path: Path) -> None:
    gw = _gateway(tmp_path)
    _seed(gw, name="化工桶", kind="hazardous_material", x=4.0, y=1.0, observed_at="2026-12-09T09:00:00+00:00", sha="s4")
    facade = MissionMemoryFacade(store=gw.embodied_memory, entity_memory=gw.entity_memory, runtime_mode="simulation")
    tools = MissionMemoryTools(facade)
    ctx = MemoryAccessContext(
        mission_id="m-exp",
        runtime_mode="simulation",
        requester_id="planner",
        scopes=frozenset({"state.read"}),
    )

    res = tools.execute(
        SUGGEST_REVISIT_TARGETS_TOOL,
        {"frame_id": "map", "robot_x": 0.0, "robot_y": 0.0, "query": "核查危化品", "limit": 3},
        access=ctx,
    )
    assert res["count"] == 1
    assert res["advisory_only"] is True
    assert res["safety"]["can_authorize_action"] is False
    assert res["targets"][0]["canonical_name"] == "化工桶"
    assert res["targets"][0]["evidence_event_ids"]

    robot_tools = EntityMemoryTools(gw.entity_memory, world_facade=facade)
    res_robot = robot_tools.execute(
        SUGGEST_REVISIT_TARGETS_TOOL,
        {"frame_id": "map", "robot_x": 0.0, "robot_y": 0.0, "limit": 3},
        mission_id="m-exp",
    )
    assert res_robot["count"] == 1
