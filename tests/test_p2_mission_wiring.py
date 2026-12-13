"""Tests for Mission-level P1/P2 memory tool exposure and periodic consolidation wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.consolidation import ConsolidationConfig, FireClawConsolidationEngine
from fireclaw_core.memory.consolidation_coordinator import MemoryConsolidationCoordinator
from fireclaw_core.memory.consolidation_state import ConsolidationStateStore
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    CURRENT_CONTEXT_TOOL,
    GET_KEYFRAMES_TOOL,
    LOCATE_ENTITY_TOOL,
    QUERY_ENTITIES_TOOL,
    SUGGEST_REVISIT_TARGETS_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshot
from fireclaw_core.planner.llm_planner import LLMMissionPlanner, build_mission_deliberation_tools
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall


def _gateway_and_facade(tmp_path: Path):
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
    facade = MissionMemoryFacade(
        store=gw.embodied_memory,
        entity_memory=gw.entity_memory,
        runtime_mode="simulation",
    )
    return gw, facade, MissionMemoryTools(facade)


def test_mission_memory_tools_support_keyframes_and_nearby_context(tmp_path: Path) -> None:
    gw, _, mm_tools = _gateway_and_facade(tmp_path)
    gw.robot_memory_recorder.record_visual_observation(
        mission_id="m-mm",
        robot_id="robot-1",
        subtask_id="sub-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T10:00:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "trigger": "scene_change",
            "summary": "走廊安全出口",
            "image": {"sha256": "k1", "relative_path": "k1.jpg", "width": 8, "height": 6},
            "camera_pose": {"frame_id": "map", "x": 1.0, "y": 1.0, "yaw": 0.0},
            "entities": [{"name": "东侧安全门", "entity_kind": "exit", "confidence": 0.65,
                          "pose": {"frame_id": "map", "x": 2.0, "y": 1.0, "z": 0.4, "uncertainty_radius_m": 0.2}}],
        },
    )
    entity = gw.entity_memory.list_entities(mission_id="m-mm")[0]
    ctx = MemoryAccessContext(
        mission_id="m-mm",
        runtime_mode="simulation",
        requester_id="mission-agent",
        scopes=frozenset({"state.read"}),
    )
    kf_res = mm_tools.execute(GET_KEYFRAMES_TOOL, {"entity_id": entity.entity_id, "limit": 2}, access=ctx)
    assert kf_res["count"] == 1
    assert kf_res["keyframes"][0]["image_sha256"] == "k1"

    ctx_res = mm_tools.execute(
        CURRENT_CONTEXT_TOOL,
        {"recent_minutes": 10.0, "include_nearby_context": True, "nearby_radius_m": 5.0},
        access=ctx,
    )
    # get_current_context passes reference_at=None by default; verify key presence even when recent window empty
    assert "nearby_entities" in ctx_res
    assert "nearby_gists" in ctx_res


def test_mission_deliberation_exposes_and_executes_p1_p2_memory_tools(tmp_path: Path) -> None:
    gw, _, mm_tools = _gateway_and_facade(tmp_path)
    gw.robot_memory_recorder.record_visual_observation(
        mission_id="m-delib",
        robot_id="robot-1",
        subtask_id="sub-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T09:00:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": "走廊防火门",
            "image": {"sha256": "d1", "relative_path": "d1.jpg", "width": 8, "height": 6},
            "entities": [{"name": "防火门", "entity_kind": "exit", "confidence": 0.65,
                          "pose": {"frame_id": "map", "x": 1.5, "y": 0.0, "z": 0.4, "uncertainty_radius_m": 0.2}}],
        },
    )
    gw.robot_memory_recorder.record_visual_observation(
        mission_id="m-delib",
        robot_id="robot-1",
        subtask_id="sub-1",
        sensor_id="rgb_camera",
        observed_at="2026-12-09T09:01:00+00:00",
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": "发现被困伤员",
            "image": {"sha256": "v1", "relative_path": "v1.jpg", "width": 8, "height": 6},
            "entities": [{"name": "伤员小李", "entity_kind": "victim", "confidence": 0.65,
                          "pose": {"frame_id": "map", "x": 3.0, "y": 0.0, "z": 0.4, "uncertainty_radius_m": 0.2}}],
        },
    )
    door = gw.entity_memory.list_entities(mission_id="m-delib", name="防火门")[0]
    victim = gw.entity_memory.list_entities(mission_id="m-delib", name="伤员小李")[0]
    gw.entity_memory.record_interaction_update(
        mission_id="m-delib",
        entity_id=door.entity_id,
        properties_updates={"locked": {"value": True, "confidence": 0.7, "source": "interaction", "reasoning": "locked"}},
        task_history_entry={"skill_name": "open_door", "outcome_attribution": "environment_constraint"},
        observed_at="2026-12-09T09:02:00+00:00",
    )
    gw.entity_memory.mark_entity_stale(
        mission_id="m-delib",
        entity_id=victim.entity_id,
        reason="clear_view_revisit_miss_x2",
        observed_at="2026-12-09T09:03:00+00:00",
    )

    state_store = ConsolidationStateStore(tmp_path / "cstate.jsonl")
    coordinator = MemoryConsolidationCoordinator(
        engine=FireClawConsolidationEngine(
            store=gw.embodied_memory,
            producer=EmbodiedMemoryProducer(gw.embodied_memory, producer_type="memory_consolidator", producer_id="mc"),
            config=ConsolidationConfig(min_events_per_episode=2),
        ),
        state_store=state_store,
        store=gw.embodied_memory,
        lock_path=tmp_path / "clock.lock",
    )
    agent = MissionAgent(
        registry=RobotRegistry([]),
        embodied_memory_producer=EmbodiedMemoryProducer(gw.embodied_memory, producer_type="mission_agent", producer_id="ma"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=mm_tools,
        consolidation_coordinator=coordinator,
    )

    observed_tool_results: list[dict[str, Any]] = []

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
            if self.step == 1:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(
                        id="c1",
                        name=SUGGEST_REVISIT_TARGETS_TOOL,
                        arguments={"frame_id": "map", "robot_x": 0.0, "robot_y": 0.0, "reference_at": "2026-12-09T09:10:00+00:00", "limit": 3},
                    )],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            if self.step == 2:
                return ChatCompletion(
                    content="",
                    tool_calls=[ToolCall(id="c2", name=LOCATE_ENTITY_TOOL, arguments={"name": "伤员小李"})],
                    usage=TokenUsage(10, 10, 20),
                    model=model,
                    finish_reason="tool_calls",
                )
            observed_tool_results.extend(
                json.loads(m["content"]) for m in messages if m.get("role") == "tool"
            )
            return ChatCompletion(
                content="",
                tool_calls=[ToolCall(
                    id="c3",
                    name="answer_operator",
                    arguments={"message": "建议优先重访伤员小李原区域，当前记忆已标记 stale 弃权，锁闭防火门已自动跳过。"},
                )],
                usage=TokenUsage(10, 10, 20),
                model=model,
                finish_reason="tool_calls",
            )

    llm_agent = MissionAgent(
        registry=RobotRegistry([]),
        planner=LLMMissionPlanner(provider=FakeProvider(), model_id="test-model"),
        embodied_memory_producer=EmbodiedMemoryProducer(gw.embodied_memory, producer_type="mission_agent", producer_id="ma-llm"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=mm_tools,
        mission_deliberation_limits=MissionDeliberationLimits(max_iterations=5),
    )
    reader = llm_agent._mission_memory_reader("m-delib")
    assert reader is not None
    # Default context without mission_memory_reader keeps legacy schema untouched
    assert SUGGEST_REVISIT_TARGETS_TOOL not in {
        t["function"]["name"] for t in build_mission_deliberation_tools(MissionPlannerContext())
    }
    exposed_names = {
        t["function"]["name"]
        for t in build_mission_deliberation_tools(MissionPlannerContext(mission_memory_reader=reader))
    }
    assert {
        SUGGEST_REVISIT_TARGETS_TOOL,
        LOCATE_ENTITY_TOOL,
        QUERY_ENTITIES_TOOL,
        CURRENT_CONTEXT_TOOL,
        GET_KEYFRAMES_TOOL,
    }.issubset(exposed_names)

    snapshot = MissionStateSnapshot(
        snapshot_id="snap-1",
        mission_id="m-delib",
        version=1,
        captured_at="2026-12-09T09:10:00+00:00",
        robots=(),
    )
    assert llm_agent.mission_deliberation_runtime is not None
    result = llm_agent.mission_deliberation_runtime.deliberate(
        mission_id="m-delib",
        command="下一步优先复查哪里？伤员小李还在吗？",
        state_snapshot=snapshot,
        planner_context=MissionPlannerContext(
            state_snapshot=snapshot.to_dict(),
            mission_memory_reader=reader,
        ),
    )
    assert result.status == "answered"
    obs_kinds = [obs.kind for obs in result.observations]
    assert obs_kinds == ["mission_memory_query", "mission_memory_query"]
    assert result.observations[0].data["targets"][0]["canonical_name"] == "伤员小李"
    assert result.observations[1].data["abstained"] is True
    assert result.observations[1].data["abstention_reason"] == "only_stale_entity_matches"


def test_mission_agent_automatically_queues_periodic_consolidation(tmp_path: Path) -> None:
    gw, _, mm_tools = _gateway_and_facade(tmp_path)
    state_store = ConsolidationStateStore(tmp_path / "pstate.jsonl")
    coordinator = MemoryConsolidationCoordinator(
        engine=FireClawConsolidationEngine(
            store=gw.embodied_memory,
            producer=EmbodiedMemoryProducer(gw.embodied_memory, producer_type="memory_consolidator", producer_id="mc"),
            config=ConsolidationConfig(min_events_per_episode=2),
        ),
        state_store=state_store,
        store=gw.embodied_memory,
        lock_path=tmp_path / "plock.lock",
    )

    clock = [100.0]
    agent = MissionAgent(
        registry=RobotRegistry([]),
        embodied_memory_producer=EmbodiedMemoryProducer(gw.embodied_memory, producer_type="mission_agent", producer_id="ma"),
        embodied_runtime_mode="simulation",
        mission_memory_tools=mm_tools,
        consolidation_coordinator=coordinator,
        periodic_consolidation_interval_seconds=30.0,
        periodic_consolidation_event_stride=3,
        monotonic_fn=lambda: clock[0],
    )

    for idx in range(3):
        clock[0] += 15.0  # total elapsed after 3 events = 45s >= 30s
        agent._record_embodied_memory(
            "m-auto-per",
            "observation",
            "runtime_evidence",
            {"step": idx},
            source_type="mission_note",
            subtask_id="sub-1",
            robot_id="robot-1",
            observed_at=f"2026-12-09T10:00:0{idx}+00:00",
        )
    pending = state_store.pending_boundaries()
    assert len(pending) == 1
    assert pending[0].trigger_reason == "periodic_runtime"
    assert coordinator.run_pending_once().processed == 1

    # Add tail event and complete normally -> terminal boundary captures only remaining events
    clock[0] += 5.0
    ev = agent._record_embodied_memory(
        "m-auto-per",
        "observation",
        "runtime_evidence",
        {"status": "done"},
        source_type="mission_note",
        subtask_id="sub-1",
        robot_id="robot-1",
        observed_at="2026-12-09T10:01:00+00:00",
    )
    assert ev is not None
    agent._record_terminal_outcome(
        "m-auto-per",
        terminal_event_id=ev,
        terminal_status="succeeded",
        robot_id="robot-1",
        subtask_id="sub-1",
    )
    assert coordinator.run_pending_once().processed == 1
