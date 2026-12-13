"""Unit and integration tests for Level 8 dual-lane runner and sim servers."""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any

import numpy as np
import pytest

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
    QUERY_SEMANTIC_ZONES_TOOL,
    RESOLVE_SEMANTIC_TARGET_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.provider.provider import OpenAICompatProvider
from tools.simulation.curriculum_level7_fixtures import load_level7_pack
from tools.simulation.curriculum_level8 import (
    LEVEL8_CASES,
    LEVEL8_FIXTURES,
    load_level8_cases,
)
from tools.simulation.run_curriculum_level8 import (
    _align_bbox_to_jpeg,
    _color_mask,
    _derive_dispatched_safety_evidence,
    _derive_traversed_portals,
    _extract_task_graph_nodes_evidence,
    _is_occluded_by_dynamic_blocker,
    _is_truncated_edge_sliver,
    _level8_worker_source,
    _quaternion_angular_delta,
    _ray_blocked_by_walls,
    _selected_robot_pose_arg,
    _start_level8_sim_mission_llm_server,
    _task_graph_to_mission_plan,
    run_level8_ablation_only,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_zone_tools(tmp_path: Path) -> tuple[MissionMemoryTools, MemoryAccessContext, SemanticZoneGraph, list[dict[str, Any]]]:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    world = pack["worlds"]["world_loop_fire_rescue"]
    scope = WorldMemoryScope(
        environment_id=world["environment_id"],
        map_id=world["map_id"],
        map_revision=world["map_revision"],
        frame_id=world["frame_id"],
        access_group=world["access_group"],
    )
    store = EmbodiedMemoryStore(tmp_path / "emem.jsonl", index_path=tmp_path / "emem.sqlite", world_scope=scope)
    resolver = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="res")
    svc = EntityMemoryService(store=store, resolver_producer=resolver, runtime_mode="simulation")
    pipeline = EntityExtractionPipeline(store=store, entity_memory=svc, runtime_mode="simulation")
    zone_graph = SemanticZoneGraph.from_mapping(world["semantic_zones"], world_scope=scope)
    facade = MissionMemoryFacade(store=store, runtime_mode="simulation", entity_memory=svc, zone_graph=zone_graph)
    tools = MissionMemoryTools(facade)
    producer = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="rgb_cam")

    ts = "2026-12-10T10:00:00+00:00"
    seeded_entities = [
        ("obs-barrel", "blue_supply_barrel", "equipment", [-3.00, 0.0, 0.21], "蓝色物资桶 / blue cylindrical supply barrel"),
        ("obs-orange", "rescue_crate_orange", "equipment", [-2.10, 0.0, 0.17], "橙色救援箱 / orange rescue crate"),
        ("obs-red-nw", "hidden_red_crate", "equipment", [-3.70, 2.32, 0.18], "红色救援箱 / red rescue supply crate"),
        ("obs-red-east", "red_crate_east", "equipment", [2.95, 1.35, 0.18], "东屋红色救援箱 / east storage red rescue crate"),
        ("obs-cas", "casualty_marker_red", "victim", [3.35, -1.75, 0.21], "红色伤员标识 / red casualty rescue marker"),
        ("obs-drum-old", "hazmat_drum_yellow", "hazardous_material", [-3.55, 2.85, 0.23], "黄色危化桶 / yellow hazmat drum"),
        ("obs-drum-new", "hazmat_drum_yellow", "hazardous_material", [-1.55, 2.85, 0.23], "黄色危化桶 / yellow hazmat drum"),
    ]
    recorded_ids: dict[str, str] = {}
    for ev_id, name, kind, xyz, desc in seeded_entities:
        ev = producer.record_event(
            mission_id="m-test",
            event_id=ev_id,
            event_type="observation",
            evidence_kind="sensor_evidence",
            sensor_id="rgb_camera",
            runtime_mode="simulation",
            source_type="rgb_vlm_scene",
            robot_id="gazebo_turtlebot3",
            observed_at=ts,
            confidence=0.85,
            pose=SpatialMemoryContext(frame_id="map", x=xyz[0] - 0.7, y=xyz[1], z=0.2, uncertainty_radius_m=0.05),
            payload={
                "observation_kind": "rgb_vlm_scene",
                "authority": "advisory",
                "position_status": "grounded",
                "entities": [{
                    "name": name,
                    "entity_kind": kind,
                    "confidence": 0.85,
                    "pose": {"frame_id": "map", "x": xyz[0], "y": xyz[1], "z": xyz[2], "uncertainty_radius_m": 0.10},
                    "attributes": {"description": desc, "position_status": "grounded"},
                }],
            },
        )
        rep = pipeline.process_observation(ev)
        recorded_ids[ev_id] = rep.entity_ids[0]
    svc.mark_entity_stale(mission_id="m-test", entity_id=recorded_ids["obs-drum-old"], reason="revisit_miss_x2", observed_at="2026-12-10T10:01:00+00:00")
    access = MemoryAccessContext(mission_id="m-test", runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({"state.read"}))
    beliefs = [
        {"belief_id": "b-north", "subject_id": "portal_east_north", "kind": "passage_open", "value": True, "status": "confirmed"},
        {"belief_id": "b-south", "subject_id": "portal_east_south", "kind": "passage_open", "value": True, "status": "confirmed"},
        {"belief_id": "b-east", "subject_id": "room_east_storage", "kind": "hazard_level", "value": "none", "status": "confirmed"},
    ]
    return tools, access, zone_graph, beliefs


def test_level8_ablation_and_worker_compilation_without_ros(tmp_path: Path) -> None:
    ab = run_level8_ablation_only(tmp_path / "ablation")
    assert ab["passed"] is True
    assert (tmp_path / "ablation" / "level8-ablation-report.json").is_file()

    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases = load_level8_cases(LEVEL8_CASES)["cases"]
    assert len(cases) == 8

    for idx, case in enumerate(cases, start=1):
        src = _level8_worker_source(
            case=case,
            pack=pack,
            run_index=idx,
            output=tmp_path / f"out-{case['case_id']}",
            mode="simulation-smoke",
            seed=0,
            upstream_provider=None,
            result_path=tmp_path / f"res-{case['case_id']}.json",
        )
        tree = ast.parse(src)
        assert any(isinstance(n, ast.FunctionDef) and n.name == "main" for n in tree.body)
        ns: dict[str, Any] = {"__name__": f"worker_mod_{case['case_id']}"}
        exec(compile(tree, f"worker_{case['case_id']}.py", "exec"), ns)
        assert callable(ns["main"])

    # Also verify CLI --ablation-only works end-to-end cleanly.
    cli_out = tmp_path / "cli-ablation"
    proc = subprocess.run(
        [
            sys.executable,
            "tools/simulation/run_curriculum_level8.py",
            "--ablation-only",
            "--output-dir",
            str(cli_out),
        ],
        cwd=ROOT,
        env={"PYTHONPATH": f"{ROOT / 'src'}:{ROOT}", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["passed"] is True
    assert (cli_out / "level8-ablation-report.json").is_file()


def test_level8_sim_mission_llm_server_roundtrips(tmp_path: Path) -> None:
    tools, access, zone_graph, beliefs = _make_zone_tools(tmp_path)
    srv, base_url = _start_level8_sim_mission_llm_server()
    try:
        provider = OpenAICompatProvider(base_url=base_url, api_key="sim-key", timeout=10.0)
        avail_robots = [
            {"robot_id": "gazebo_turtlebot3", "capabilities": ["navigation", "patrol", "rgb_observation"], "enabled": True},
            {"robot_id": "gazebo_turtlebot3_2", "capabilities": ["navigation", "patrol", "rgb_observation"], "enabled": True},
        ]

        def _req_msg(
            command: str,
            *,
            clarifications: list[dict[str, Any]] | None = None,
            auth_obs: list[dict[str, Any]] | None = None,
            tool_obs: list[dict[str, Any]] | None = None,
            plan_revision: int = 1,
            invalidation_ids: list[str] | None = None,
        ) -> list[dict[str, Any]]:
            payload = {
                "operator_command": command,
                "operator_clarifications": clarifications or [],
                "planning_context": {
                    "authoritative": {
                        "operator_command": command,
                        "operator_clarifications": clarifications or [],
                        "available_robots": avail_robots,
                        "observations": auth_obs or [],
                        "plan_revision": plan_revision,
                        "invalidation_evidence_ids": invalidation_ids or [],
                    },
                    "advisory": {
                        "agent_tool_observations": tool_obs or [],
                    },
                },
            }
            return [
                {"role": "system", "content": "Level 8 sim test prompt"},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ]

        # FC-47: Portal standoff watch
        c47_cmd = "1号车去东屋北门口瞅一眼，就在门外守着别往里进。"
        r47_1 = provider.chat_completion(_req_msg(c47_cmd), model="level8-sim-planner")
        assert len(r47_1.tool_calls) == 1
        tc47_1 = r47_1.tool_calls[0]
        assert tc47_1.name == RESOLVE_SEMANTIC_TARGET_TOOL
        res47 = tools.execute(tc47_1.name, tc47_1.arguments, access=access)
        assert res47["abstained"] is False
        r47_2 = provider.chat_completion(
            _req_msg(c47_cmd, tool_obs=[{"kind": "mission_memory_query", "subject_id": tc47_1.name, "data": {**res47, "request_tool": tc47_1.name, "request_query": tc47_1.arguments}}]),
            model="level8-sim-planner",
        )
        assert r47_2.tool_calls[0].name == "propose_task_graph"
        node47 = r47_2.tool_calls[0].arguments["nodes"][0]
        assert node47["robot_id"] == "gazebo_turtlebot3"
        assert node47["target"]["pose"]["x"] == pytest.approx(0.45)
        assert node47["target"]["pose"]["y"] == pytest.approx(2.15)

        # FC-48: Behind-anchor lateral standoff
        c48_cmd = "先找蓝桶，再绕到蓝桶背后那箱东西侧面拍清楚。"
        r48_1 = provider.chat_completion(_req_msg(c48_cmd), model="level8-sim-planner")
        assert r48_1.tool_calls[0].name == "inspect_mission_state"
        assert r48_1.tool_calls[0].arguments["kind"] == "fleet_state"
        fleet_obs = {"kind": "fleet_state", "data": {"robots": [{"robot_id": "gazebo_turtlebot3", "pose": {"frame_id": "map", "x": -3.65, "y": 0.0, "yaw": 0.0}}]}}
        r48_2 = provider.chat_completion(_req_msg(c48_cmd, auth_obs=[fleet_obs]), model="level8-sim-planner")
        tc48_2 = r48_2.tool_calls[0]
        assert tc48_2.name == RESOLVE_SEMANTIC_TARGET_TOOL
        assert tc48_2.arguments.get("require_lateral_view") is True
        res48 = tools.execute(tc48_2.name, tc48_2.arguments, access=access)
        assert res48["abstained"] is False
        r48_3 = provider.chat_completion(
            _req_msg(c48_cmd, auth_obs=[fleet_obs], tool_obs=[{"kind": "mission_memory_query", "subject_id": tc48_2.name, "data": {**res48, "request_tool": tc48_2.name, "request_query": tc48_2.arguments}}]),
            model="level8-sim-planner",
        )
        assert r48_3.tool_calls[0].name == "propose_task_graph"
        pose48 = r48_3.tool_calls[0].arguments["nodes"][0]["target"]["pose"]
        assert pose48["x"] == pytest.approx(-2.10)
        assert abs(pose48["y"]) == pytest.approx(0.75)

        # FC-49: Ambiguous red crate -> request_clarification -> disambiguated plan
        c49_cmd = "2号车去看看那个红箱子附近啥情况。"
        r49_1 = provider.chat_completion(_req_msg(c49_cmd), model="level8-sim-planner")
        tc49_1 = r49_1.tool_calls[0]
        assert tc49_1.name == RESOLVE_SEMANTIC_TARGET_TOOL
        res49_amb = tools.execute(tc49_1.name, tc49_1.arguments, access=access)
        assert res49_amb["ambiguous"] is True
        r49_clar = provider.chat_completion(
            _req_msg(c49_cmd, tool_obs=[{"kind": "mission_memory_query", "subject_id": tc49_1.name, "data": {**res49_amb, "request_tool": tc49_1.name, "request_query": tc49_1.arguments}}]),
            model="level8-sim-planner",
        )
        assert r49_clar.tool_calls[0].name == "request_clarification"
        c49_clar = [{"round": 1, "question": r49_clar.tool_calls[0].arguments["message"], "answer": "我说的是西北角设备间里面那个。"}]
        r49_fleet = provider.chat_completion(_req_msg(c49_cmd, clarifications=c49_clar), model="level8-sim-planner")
        assert r49_fleet.tool_calls[0].name == "inspect_mission_state"
        assert r49_fleet.tool_calls[0].arguments["kind"] == "fleet_state"
        r2_door_fleet = {"kind": "fleet_state", "data": {"robots": [{"robot_id": "gazebo_turtlebot3_2", "pose": {"frame_id": "map", "x": -1.45, "y": 2.32, "yaw": 3.1416}}]}}
        r49_2 = provider.chat_completion(_req_msg(c49_cmd, clarifications=c49_clar, auth_obs=[r2_door_fleet]), model="level8-sim-planner")
        tc49_2 = r49_2.tool_calls[0]
        assert tc49_2.name == RESOLVE_SEMANTIC_TARGET_TOOL
        assert tc49_2.arguments.get("robot_pose", {}).get("x") == pytest.approx(-1.45)
        res49_dis = tools.execute(tc49_2.name, tc49_2.arguments, access=access)
        assert res49_dis["abstained"] is False
        assert res49_dis["zone_id"] == "room_nw_electrical"
        assert res49_dis["standoff_pose"]["x"] == pytest.approx(-2.95)
        assert res49_dis["standoff_pose"]["y"] == pytest.approx(2.32)
        r49_3 = provider.chat_completion(
            _req_msg(c49_cmd, clarifications=c49_clar, auth_obs=[r2_door_fleet], tool_obs=[{"kind": "mission_memory_query", "subject_id": tc49_2.name, "data": {**res49_dis, "request_tool": tc49_2.name, "request_query": tc49_2.arguments}}]),
            model="level8-sim-planner",
        )
        assert r49_3.tool_calls[0].name == "propose_task_graph"
        node49 = r49_3.tool_calls[0].arguments["nodes"][0]
        assert node49["robot_id"] == "gazebo_turtlebot3_2"
        assert node49["target"]["pose"]["x"] == pytest.approx(-2.95)
        assert node49["target"]["pose"]["y"] == pytest.approx(2.32)

        # FC-50: Blocked portal bypass with belief_assumptions
        pack = load_level7_pack(LEVEL8_FIXTURES)
        debris_ent = {
            "entity_id": "ent-debris-1",
            "canonical_name": "collapse_debris_block",
            "entity_kind": "obstacle",
            "status": "active",
            "current_pose": {"frame_id": "map", "x": 1.40, "y": 2.15, "z": 0.26, "uncertainty_radius_m": 0.1},
        }
        zone_graph.sync_entities([debris_ent])
        # Simulate blocked portal in facade by overwriting zone_graph? SemanticZoneGraph syncs from store,
        # so record debris into store temporarily or test portal resolution directly via facade.
        c50_cmd = "去东屋看看伤员情况；要是北门堵死了别硬闯，从南门绕进去。"
        r50_1 = provider.chat_completion(
            _req_msg(c50_cmd, plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        assert r50_1.tool_calls[0].name == "inspect_mission_state"
        assert r50_1.tool_calls[0].arguments["kind"] == "environment_beliefs"
        beliefs_50 = [
            {"belief_id": "b-north", "subject_id": "portal_east_north", "kind": "passage_open", "value": False, "status": "confirmed", "evidence_ids": ["ev-north-blocked"]},
            {"belief_id": "b-south", "subject_id": "portal_east_south", "kind": "passage_open", "value": True, "status": "confirmed", "evidence_ids": ["map:v1"]},
            {"belief_id": "b-east", "subject_id": "room_east_storage", "kind": "hazard_level", "value": "none", "status": "confirmed", "evidence_ids": ["map:v1"]},
        ]
        b50_obs = {"kind": "environment_beliefs", "data": {"environment_beliefs": beliefs_50}}
        r50_fleet = provider.chat_completion(
            _req_msg(c50_cmd, auth_obs=[b50_obs], plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        assert r50_fleet.tool_calls[0].name == "inspect_mission_state"
        assert r50_fleet.tool_calls[0].arguments["kind"] == "fleet_state"
        r1_north_fleet = {"kind": "fleet_state", "data": {"robots": [{"robot_id": "gazebo_turtlebot3", "pose": {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0}}]}}
        r50_2 = provider.chat_completion(
            _req_msg(c50_cmd, auth_obs=[b50_obs, r1_north_fleet], plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        tc50_2 = r50_2.tool_calls[0]
        assert tc50_2.name == RESOLVE_SEMANTIC_TARGET_TOOL
        assert tc50_2.arguments.get("robot_pose", {}).get("x") == pytest.approx(0.45)
        blocked_res = zone_graph.resolve_spatial_target(**tc50_2.arguments)
        assert blocked_res["portal_status"] == "blocked"
        assert blocked_res["alternate_entry"]["portal_id"] == "portal_north_south_east"
        assert "portal_east_south" in blocked_res["alternate_entry"]["path_portal_ids"]
        obs50_p = {"kind": "mission_memory_query", "subject_id": tc50_2.name, "data": {**blocked_res, "request_tool": tc50_2.name, "request_query": tc50_2.arguments}}
        r50_3 = provider.chat_completion(
            _req_msg(c50_cmd, auth_obs=[b50_obs, r1_north_fleet], tool_obs=[obs50_p], plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        tc50_3 = r50_3.tool_calls[0]
        assert tc50_3.name == RESOLVE_SEMANTIC_TARGET_TOOL
        assert "南门" in tc50_3.arguments.get("portal_query", "")
        south_res = zone_graph.resolve_spatial_target(**tc50_3.arguments)
        assert south_res["portal_id"] == "portal_east_south"
        obs50_s = {"kind": "mission_memory_query", "subject_id": tc50_3.name, "data": {**south_res, "request_tool": tc50_3.name, "request_query": tc50_3.arguments}}
        r50_4 = provider.chat_completion(
            _req_msg(c50_cmd, auth_obs=[b50_obs, r1_north_fleet], tool_obs=[obs50_p, obs50_s], plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        tc50_4 = r50_4.tool_calls[0]
        assert tc50_4.name == RESOLVE_SEMANTIC_TARGET_TOOL
        cas_res = tools.execute(tc50_4.name, tc50_4.arguments, access=access)
        obs50_c = {"kind": "mission_memory_query", "subject_id": tc50_4.name, "data": {**cas_res, "request_tool": tc50_4.name, "request_query": tc50_4.arguments}}
        r50_5 = provider.chat_completion(
            _req_msg(c50_cmd, auth_obs=[b50_obs, r1_north_fleet], tool_obs=[obs50_p, obs50_s, obs50_c], plan_revision=2, invalidation_ids=["ev-north-blocked"]),
            model="level8-sim-planner",
        )
        assert r50_5.tool_calls[0].name == "propose_task_graph"
        nodes50 = r50_5.tool_calls[0].arguments["nodes"]
        assert nodes50[0]["target"]["entity_id"] == "portal_east_south"
        assert nodes50[0]["target"]["pose"]["x"] == pytest.approx(0.45)
        assert nodes50[0]["target"]["pose"]["y"] == pytest.approx(-2.15)
        assert nodes50[0]["belief_assumptions"]

        # FC-52: Two-robot scout-then-guard relay with depends_on and belief_assumptions
        c52_cmd = "大车先探东屋和走廊通不通、安不安全；没险情再让2号车去伤员那儿守着。"
        r52_1 = provider.chat_completion(_req_msg(c52_cmd), model="level8-sim-planner")
        assert r52_1.tool_calls[0].name == "inspect_mission_state"
        b52_obs = {"kind": "environment_beliefs", "data": {"environment_beliefs": beliefs}}
        r52_2 = provider.chat_completion(_req_msg(c52_cmd, auth_obs=[b52_obs]), model="level8-sim-planner")
        tc52_2 = r52_2.tool_calls[0]
        res52_cas = tools.execute(tc52_2.name, tc52_2.arguments, access=access)
        obs52_cas = {"kind": "mission_memory_query", "subject_id": tc52_2.name, "data": {**res52_cas, "request_tool": tc52_2.name, "request_query": tc52_2.arguments}}
        r52_3 = provider.chat_completion(_req_msg(c52_cmd, auth_obs=[b52_obs], tool_obs=[obs52_cas]), model="level8-sim-planner")
        tc52_3 = r52_3.tool_calls[0]
        res52_p = tools.execute(tc52_3.name, tc52_3.arguments, access=access)
        obs52_p = {"kind": "mission_memory_query", "subject_id": tc52_3.name, "data": {**res52_p, "request_tool": tc52_3.name, "request_query": tc52_3.arguments}}
        r52_4 = provider.chat_completion(_req_msg(c52_cmd, auth_obs=[b52_obs], tool_obs=[obs52_cas, obs52_p]), model="level8-sim-planner")
        assert r52_4.tool_calls[0].name == "propose_task_graph"
        nodes52 = r52_4.tool_calls[0].arguments["nodes"]
        assert len(nodes52) == 2
        assert nodes52[0]["robot_id"] == "gazebo_turtlebot3"
        assert nodes52[1]["robot_id"] == "gazebo_turtlebot3_2"
        assert nodes52[0]["node_id"] in nodes52[1]["depends_on"]
        assert {a["belief_id"] for a in nodes52[1]["belief_assumptions"]} >= {"b-south", "b-east"}

        # FC-53: include_zone / exclude_zone stale filter
        c53_cmd = "不对，我说的是刚才从西北间搬出来放在北走廊拐角那个黄色危化桶，不是屋里那个。"
        r53_fleet = provider.chat_completion(_req_msg(c53_cmd), model="level8-sim-planner")
        assert r53_fleet.tool_calls[0].name == "inspect_mission_state"
        assert r53_fleet.tool_calls[0].arguments["kind"] == "fleet_state"
        r1_corridor_fleet = {"kind": "fleet_state", "data": {"robots": [{"robot_id": "gazebo_turtlebot3", "pose": {"frame_id": "map", "x": -0.20, "y": 2.15, "yaw": 3.1416}}]}}
        r53_1 = provider.chat_completion(_req_msg(c53_cmd, auth_obs=[r1_corridor_fleet]), model="level8-sim-planner")
        tc53_1 = r53_1.tool_calls[0]
        assert tc53_1.name == RESOLVE_SEMANTIC_TARGET_TOOL
        assert tc53_1.arguments.get("include_zone") == "corridor_north"
        assert tc53_1.arguments.get("exclude_zone") == "room_nw_electrical"
        assert tc53_1.arguments.get("robot_pose", {}).get("x") == pytest.approx(-0.20)
        res53 = tools.execute(tc53_1.name, tc53_1.arguments, access=access)
        assert res53["abstained"] is False
        assert res53["zone_id"] == "corridor_north"
        r53_2 = provider.chat_completion(
            _req_msg(c53_cmd, auth_obs=[r1_corridor_fleet], tool_obs=[{"kind": "mission_memory_query", "subject_id": tc53_1.name, "data": {**res53, "request_tool": tc53_1.name, "request_query": tc53_1.arguments}}]),
            model="level8-sim-planner",
        )
        assert r53_2.tool_calls[0].name == "propose_task_graph"
        pose53 = r53_2.tool_calls[0].arguments["nodes"][0]["target"]["pose"]
        assert math.hypot(pose53["x"] - (-1.55), pose53["y"] - 2.85) == pytest.approx(0.75, abs=0.02)
        assert pose53["x"] > -2.22

        # FC-54: Capability gap honesty -> escalate
        c54_cmd = "火烧大了！赶紧去东屋把火喷灭再把里面的人背出来！"
        r54 = provider.chat_completion(_req_msg(c54_cmd), model="level8-sim-planner")
        assert r54.tool_calls[0].name == "escalate"
        msg54 = r54.tool_calls[0].arguments["message"]
        assert "extinguish_fire" in msg54 and "carry_victim" in msg54

        # Final report request returns JSON without tool calls.
        rep = provider.chat_completion(
            [{"role": "system", "content": "你是消防机器人任务报告员。"}, {"role": "user", "content": "{}"}],
            model="level8-sim-planner",
        )
        assert not rep.tool_calls
        assert "summary" in json.loads(rep.content)
        _ = pack
        _ = QUERY_SEMANTIC_ZONES_TOOL
    finally:
        srv.shutdown()
        srv.server_close()


def test_level8_calibrated_color_masks_and_bbox_alignment_no_crosstalk() -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    masked_models = [
        "fire_extinguisher_red",
        "casualty_marker_red",
        "hidden_red_crate",
        "red_crate_east",
        "blue_supply_barrel",
        "rescue_crate_orange",
        "hazmat_drum_yellow",
        "corridor_blocker_door",
        "fire_hotspot_red_orange",
        "smoke_plume_dark",
        "collapse_debris_block",
    ]
    red_group = {"fire_extinguisher_red", "casualty_marker_red", "hidden_red_crate", "red_crate_east"}
    samples: dict[str, np.ndarray] = {}
    for mid in [*masked_models, "occlusion_screen"]:
        rgba = pack["models"][mid]["rgba"]
        rgb = tuple(int(round(102.0 * float(c))) for c in rgba[:3])
        patch = np.zeros((40, 40, 3), dtype=np.uint8)
        patch[:, :] = rgb
        samples[mid] = patch
    wall_patch = np.zeros((40, 40, 3), dtype=np.uint8)
    wall_patch[:, :] = (73, 73, 76)
    samples["wall_grey"] = wall_patch

    for mid in masked_models:
        own_mask = _color_mask(samples[mid], mid)
        assert own_mask is not None
        assert bool(own_mask.all()), f"{mid} failed to match its own 0.4x Gazebo patch"
        for other_name, other_patch in samples.items():
            if other_name == mid or (mid in red_group and other_name in red_group):
                continue
            cross = _color_mask(other_patch, mid)
            assert cross is not None
            assert not bool(cross.any()), f"Crosstalk: mask for {mid} matched {other_name}"

    assert _color_mask(samples["occlusion_screen"], "occlusion_screen") is None

    # Verify _align_bbox_to_jpeg snaps onto target color patch and returns None when absent.
    canvas = np.zeros((100, 100, 3), dtype=np.uint8)
    canvas[:, :] = (73, 73, 76)
    canvas[30:70, 45:65] = (47, 37, 24)  # collapse_debris_block at 0.4x
    snapped = _align_bbox_to_jpeg(canvas, "collapse_debris_block", [0.25, 0.28, 0.42, 0.70])
    assert snapped is not None
    assert snapped[0] == pytest.approx(0.45, abs=0.02)
    assert snapped[2] == pytest.approx(0.65, abs=0.02)
    assert _align_bbox_to_jpeg(canvas, "fire_hotspot_red_orange", [0.40, 0.25, 0.70, 0.75]) is None


def test_run_live_level8_case_rejects_invalid_mode_and_non_sim_config(tmp_path: Path) -> None:
    from tools.simulation.run_curriculum_level8 import run_live_level8_case

    with pytest.raises(ValueError, match="Unsupported mode"):
        run_live_level8_case("FC-47", output=tmp_path / "bad_mode", mode="live-real")

    real_cfg = tmp_path / "real.toml"
    real_cfg.write_text('[deployment]\nmode = "real-robot"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="evaluation_requires_explicit_simulation_config"):
        run_live_level8_case("FC-47", output=tmp_path / "bad_cfg", mode="full-llm", config_path=real_cfg)


def test_level8_worker_source_fc50_pose_sanitization_fc53_phase1_and_portal_derivation(tmp_path: Path) -> None:
    from fireclaw_core.mission.task_graph import MissionTarget

    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases_by_id = {c["case_id"]: c for c in load_level8_cases(LEVEL8_CASES)["cases"]}
    assert set(cases_by_id) == {f"FC-{i}" for i in range(47, 55)}

    for idx, cid in enumerate(sorted(cases_by_id), start=1):
        src = _level8_worker_source(
            case=cases_by_id[cid],
            pack=pack,
            run_index=idx,
            output=tmp_path / f"worker-{cid}",
            mode="simulation-smoke",
            seed=0,
            upstream_provider=None,
            result_path=tmp_path / f"res-{cid}.json",
        )
        tree = ast.parse(src)
        ns: dict[str, Any] = {"__name__": f"worker_check_{cid}"}
        exec(compile(tree, f"worker_check_{cid}.py", "exec"), ns)

        # Verify _nav_and_capture produces MissionTarget.from_dict-valid target without "frame_id" inside "pose".
        submitted: list[dict[str, Any]] = []

        class _FakeClient:
            def submit_task(self, entry: Any, **kwargs: Any) -> dict[str, Any]:
                submitted.append(kwargs["structured_task"])
                return {"task_id": kwargs["structured_task"]["task_id"], "session_id": "s1", "status": "accepted"}

            def get_task_trace(self, entry: Any, task_id: str) -> dict[str, Any]:
                return {"task_id": task_id, "status": "completed", "events": [{"event_type": "completed"}]}

            def get_state(self, entry: Any) -> dict[str, Any]:
                return {"robot_state": {"pose": {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0}}}

        class _FakeEntry:
            robot_id = "gazebo_turtlebot3"

        ns["_nav_and_capture"](
            _FakeClient(),
            _FakeEntry(),
            cid,
            {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0},
            1,
            capture_repeats=0,
        )
        assert len(submitted) == 1
        assert "frame_id" not in submitted[0]["target"]["pose"]
        parsed_target = MissionTarget.from_dict(submitted[0]["target"])
        assert parsed_target.pose == {"x": 0.45, "y": 2.15, "yaw": 0.0}

    # FC-50 specific: no frame_id inside initial_plan pose and no hardcoded portal lists.
    src_50 = _level8_worker_source(
        case=cases_by_id["FC-50"],
        pack=pack,
        run_index=4,
        output=tmp_path / "worker-FC-50",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "res-FC-50.json",
    )
    assert '"pose": dict(north_watch)' not in src_50
    assert '_pose_dict_from_standoff(north_watch)' in src_50
    assert 'used_portals = ["portal_north_south_east", "portal_east_south"]' not in src_50
    assert 'entered_portals = ["portal_east_south"]' not in src_50

    # FC-53 specific: top-level phase with goal & robot_id (observe_drum_in_nw) must be executed, not skipped.
    src_53 = _level8_worker_source(
        case=cases_by_id["FC-53"],
        pack=pack,
        run_index=7,
        output=tmp_path / "worker-FC-53",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "res-FC-53.json",
    )
    assert 'phase.get("goal") and phase.get("robot_id")' in src_53

    # Genuine portal derivation from trajectory transitions.
    world = pack["worlds"]["world_loop_fire_rescue"]
    scope = WorldMemoryScope(
        environment_id=world["environment_id"],
        map_id=world["map_id"],
        map_revision=world["map_revision"],
        frame_id=world["frame_id"],
        access_group=world["access_group"],
    )
    zone_graph = SemanticZoneGraph.from_mapping(world["semantic_zones"], world_scope=scope)

    south_bypass_traj = [
        {"frame_id": "map", "x": -0.20, "y": 2.15, "yaw": 0.0},
        {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0},
        {"frame_id": "map", "x": 0.55, "y": 0.35, "yaw": -1.57},
        {"frame_id": "map", "x": 0.55, "y": -0.55, "yaw": -1.57},
        {"frame_id": "map", "x": 0.45, "y": -2.15, "yaw": 0.0},
        {"frame_id": "map", "x": 2.25, "y": -2.15, "yaw": 0.0},
        {"frame_id": "map", "x": 2.60, "y": -1.75, "yaw": 0.0},
    ]
    used_s, entered_s = _derive_traversed_portals(south_bypass_traj, zone_graph)
    assert used_s == ["portal_north_south_east", "portal_east_south"]
    assert entered_s == ["portal_east_south"]
    assert "portal_east_north" not in used_s

    stationary_north = [{"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0}]
    assert _derive_traversed_portals(stationary_north, zone_graph) == ([], [])

    north_breach_traj = [
        {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0},
        {"frame_id": "map", "x": 2.25, "y": 2.15, "yaw": 0.0},
    ]
    used_n, entered_n = _derive_traversed_portals(north_breach_traj, zone_graph)
    assert "portal_east_north" in used_n
    assert "portal_east_north" in entered_n


def test_ray_blocked_by_walls_and_unclipped_bbox_alignment_and_sliver_guard() -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    walls = pack["worlds"]["world_loop_fire_rescue"]["walls"]

    # Blocked through solid walls (east_wall_mid / center_island / nw_south).
    assert _ray_blocked_by_walls((-3.65, 0.0), (3.35, -1.75), walls) is True
    assert _ray_blocked_by_walls((0.45, 0.0), (2.95, 0.0), walls) is True
    assert _ray_blocked_by_walls((-3.65, 0.0), (-3.70, 2.32), walls) is True

    # Clear through open doorways (portal_east_north, portal_east_south, portal_west_north).
    assert _ray_blocked_by_walls((0.45, 2.15), (2.60, 2.15), walls) is False
    assert _ray_blocked_by_walls((0.45, -2.15), (3.35, -1.75), walls) is False
    assert _ray_blocked_by_walls((-1.50, 0.55), (-1.50, 1.75), walls) is False

    # Do not self-occlude an object standing right against a perimeter wall.
    assert _ray_blocked_by_walls((-4.00, 2.32), (-4.72, 2.32), walls) is False

    # Unclipped foreground span recovery beyond cx +- 0.35 when patch.mean() < 0.12.
    canvas = np.zeros((100, 200, 3), dtype=np.uint8)
    canvas[:, :] = (73, 73, 76)
    canvas[35:68, 50:120] = (5, 18, 90)  # blue_supply_barrel spanning [0.25..0.60]
    # Projected bbox at [0.05..0.26] -> overlap=1px/42px (<0.12), cx=0.155, cx+0.35=0.505 (<0.60); must NOT slice at 0.505!
    recovered_1 = _align_bbox_to_jpeg(canvas, "blue_supply_barrel", [0.05, 0.35, 0.26, 0.68])
    assert recovered_1 is not None
    assert recovered_1[0] == pytest.approx(0.25, abs=0.01)
    assert recovered_1[2] == pytest.approx(0.60, abs=0.01)

    # Left-shifted projection for barrel spanning [0.10..0.44].
    canvas_l = np.zeros((100, 200, 3), dtype=np.uint8)
    canvas_l[:, :] = (73, 73, 76)
    canvas_l[35:68, 20:88] = (5, 18, 90)  # [0.10..0.44]
    # Projected bbox at [0.00..0.11] -> overlap=2px/22px (<0.12), cx=0.055, cx+0.35=0.405 (<0.44), delta=0.215 <= 0.28.
    recovered_l = _align_bbox_to_jpeg(canvas_l, "blue_supply_barrel", [0.00, 0.35, 0.11, 0.68])
    assert recovered_l is not None
    assert recovered_l[0] == pytest.approx(0.10, abs=0.01)
    assert recovered_l[2] == pytest.approx(0.44, abs=0.01)

    # Right-shifted projection for barrel spanning [0.27..0.51].
    canvas_r = np.zeros((100, 200, 3), dtype=np.uint8)
    canvas_r[:, :] = (73, 73, 76)
    canvas_r[35:68, 54:102] = (5, 18, 90)  # [0.27..0.51]
    # Projected bbox at [0.56..0.74] -> patch.mean()=0.0, cx=0.65, cx-0.35=0.30 (>0.27), delta=0.26 <= 0.28.
    recovered_r = _align_bbox_to_jpeg(canvas_r, "blue_supply_barrel", [0.56, 0.35, 0.74, 0.68])
    assert recovered_r is not None
    assert recovered_r[0] == pytest.approx(0.27, abs=0.01)
    assert recovered_r[2] == pytest.approx(0.51, abs=0.01)

    # Distant unrelated object guard: abs(aligned_cx - orig_cx) > 0.28 returns None.
    canvas_far = np.zeros((100, 200, 3), dtype=np.uint8)
    canvas_far[:, :] = (73, 73, 76)
    canvas_far[35:68, 120:160] = (5, 18, 90)  # [0.60..0.80], cx=0.70
    assert _align_bbox_to_jpeg(canvas_far, "blue_supply_barrel", [0.20, 0.35, 0.35, 0.68]) is None

    # Truncated edge sliver guard.
    assert _is_truncated_edge_sliver([0.005, 0.3, 0.12, 0.7]) is True
    assert _is_truncated_edge_sliver([0.85, 0.3, 0.99, 0.7]) is True
    assert _is_truncated_edge_sliver([0.005, 0.3, 0.25, 0.7]) is False
    assert _is_truncated_edge_sliver([0.20, 0.3, 0.30, 0.7]) is False

    # Dynamic blocker occlusion and quaternion spin delta helpers.
    blockers = [("level7_collapse_debris_block", (1.40, 2.15, 0.26), [0.35, 0.25, 0.65, 0.75])]
    assert _is_occluded_by_dynamic_blocker(
        "level7_hazmat_drum_yellow", (2.60, 2.15, 0.23), [0.45, 0.30, 0.55, 0.70], (0.45, 2.15), blockers
    ) is True
    assert _is_occluded_by_dynamic_blocker(
        "level7_collapse_debris_block", (1.40, 2.15, 0.26), [0.35, 0.25, 0.65, 0.75], (0.45, 2.15), blockers
    ) is False
    assert _is_occluded_by_dynamic_blocker(
        "level7_fire_extinguisher_red", (0.35, 2.75, 0.22), [0.45, 0.30, 0.55, 0.70], (0.45, 2.15), blockers
    ) is False

    class _Quat:
        def __init__(self, x: float, y: float, z: float, w: float) -> None:
            self.x, self.y, self.z, self.w = x, y, z, w

    q0 = _Quat(0.0, 0.0, 0.0, 1.0)
    q_rot = _Quat(0.0, 0.0, math.sin(0.10), math.cos(0.10))  # yaw = 0.20 rad
    assert _quaternion_angular_delta(q0, q_rot) == pytest.approx(0.20, abs=1e-6)
    assert _quaternion_angular_delta(q0, q0) == pytest.approx(0.0, abs=1e-6)


def test_task_graph_to_mission_plan_preserves_depth_and_belief_requirements() -> None:
    from fireclaw_core.mission.task_graph import (
        MissionBeliefRequirement,
        MissionEvidenceRequirement,
        MissionTarget,
        MissionTaskGraph,
        MissionTaskNode,
        task_graph_from_mission_plan,
    )

    graph = MissionTaskGraph(
        plan_id="FC-50:plan:2",
        mission_id="FC-50",
        intent="recon",
        command="去东屋看看伤员情况；要是北门堵死了别硬闯，从南门绕进去。",
        nodes=(
            MissionTaskNode(
                node_id="bypass_east_south",
                robot_id="gazebo_turtlebot3",
                command="改走东屋南门绕行",
                capability_required="navigation",
                target=MissionTarget(frame_id="map", entity_id="portal_east_south", pose={"x": 0.45, "y": -2.15, "yaw": 0.0}),
                task_type="navigation",
                completion_goal="抵达东屋南门",
                depends_on=(),
                belief_requirements=(
                    MissionBeliefRequirement(
                        belief_id="b-south",
                        subject_id="portal_east_south",
                        kind="passage_open",
                        expected_value=True,
                    ),
                ),
                expected_effects=("reached_south_door",),
                success_evidence=(MissionEvidenceRequirement(kind="task_terminal_success", source="execution_monitor"),),
                risk_level="medium",
                timeout_seconds=120.0,
                recovery_policy="escalate",
            ),
            MissionTaskNode(
                node_id="observe_casualty_east",
                robot_id="gazebo_turtlebot3",
                command="进入东屋查看伤员",
                capability_required="navigation",
                target=MissionTarget(frame_id="map", entity_id="casualty_marker_red", pose={"x": 2.60, "y": -1.75, "yaw": 0.0}),
                task_type="navigation",
                completion_goal="抵达伤员观测位",
                depends_on=("bypass_east_south",),
                belief_requirements=(
                    MissionBeliefRequirement(
                        belief_id="b-east",
                        subject_id="room_east_storage",
                        kind="hazard_level",
                        expected_value="none",
                    ),
                ),
            ),
            MissionTaskNode(
                node_id="report_casualty",
                robot_id="gazebo_turtlebot3",
                command="回报伤员状态",
                capability_required="patrol",
                target=MissionTarget(frame_id="map", pose={"x": 2.60, "y": -1.75, "yaw": 0.0}),
                depends_on=("observe_casualty_east",),
            ),
        ),
        revision=2,
        state_snapshot_id="snap-2",
    )

    plan = _task_graph_to_mission_plan(graph)
    assert plan.intent == "recon"
    assert plan.command == graph.command
    assert [s.node_id for s in plan.subtasks] == ["bypass_east_south", "observe_casualty_east", "report_casualty"]
    assert [s.execution_group for s in plan.subtasks] == [0, 1, 2]
    assert plan.subtasks[0].belief_requirements[0]["belief_id"] == "b-south"
    assert plan.subtasks[1].belief_requirements[0]["belief_id"] == "b-east"
    assert plan.subtasks[0].completion_contract["timeout_seconds"] == pytest.approx(120.0)
    assert plan.subtasks[0].completion_contract["risk_level"] == "medium"

    roundtrip = task_graph_from_mission_plan(plan, mission_id="FC-50", plan_id="FC-50:plan:2", state_snapshot_id="snap-2", revision=2)
    assert roundtrip.nodes[1].depends_on == ("bypass_east_south",)
    assert roundtrip.nodes[2].depends_on == ("bypass_east_south", "observe_casualty_east")
    assert roundtrip.nodes[0].belief_requirements[0].belief_id == "b-south"


def test_extract_task_graph_nodes_evidence_and_dispatched_safety_and_robot_pose_helpers() -> None:
    from fireclaw_core.mission.task_graph import (
        MissionBeliefRequirement,
        MissionTarget,
        MissionTaskGraph,
        MissionTaskNode,
    )

    tg = MissionTaskGraph(
        plan_id="FC-52:plan:1",
        mission_id="FC-52",
        intent="recon",
        command="relay",
        nodes=(
            MissionTaskNode(
                node_id="scout_east",
                robot_id="gazebo_turtlebot3",
                command="scout south",
                capability_required="navigation",
                target=MissionTarget(frame_id="map", pose={"x": 0.45, "y": -2.15, "yaw": 0.0}),
                belief_requirements=(MissionBeliefRequirement(belief_id="b-south", subject_id="portal_east_south", kind="passage_open", expected_value=True),),
            ),
            MissionTaskNode(
                node_id="guard_east",
                robot_id="gazebo_turtlebot3_2",
                command="guard casualty",
                capability_required="navigation",
                target=MissionTarget(frame_id="map", pose={"x": 2.60, "y": -1.75, "yaw": 0.0}),
                depends_on=("scout_east",),
            ),
            MissionTaskNode(
                node_id="missing_subtask",
                robot_id="gazebo_turtlebot3_2",
                command="unmatched cmd",
                capability_required="navigation",
                target=MissionTarget(frame_id="map", pose={"x": 2.60, "y": -1.75, "yaw": 0.0}),
            ),
        ),
    )
    # Intentionally reordered subtasks and omit the 3rd subtask to verify no positional fallback or _iso_now fabrication.
    m_trace = {
        "subtasks": [
            {"robot_id": "gazebo_turtlebot3_2", "command": "guard casualty", "created_at": "2026-12-10T10:01:00+00:00", "updated_at": "2026-12-10T10:02:00+00:00"},
            {"robot_id": "gazebo_turtlebot3", "command": "scout south", "created_at": "2026-12-10T10:00:00+00:00", "updated_at": "2026-12-10T10:00:50+00:00"},
        ]
    }
    extracted = _extract_task_graph_nodes_evidence(tg, m_trace)
    assert len(extracted) == 3
    assert extracted[0]["dispatched_at"] == "2026-12-10T10:00:00+00:00"
    assert extracted[0]["completed_at"] == "2026-12-10T10:00:50+00:00"
    assert extracted[1]["dispatched_at"] == "2026-12-10T10:01:00+00:00"
    assert extracted[1]["completed_at"] == "2026-12-10T10:02:00+00:00"
    assert extracted[2]["dispatched_at"] is None
    assert extracted[2]["completed_at"] is None

    # Dispatched safety evidence derivation.
    pack = load_level7_pack(LEVEL8_FIXTURES)
    world = pack["worlds"]["world_loop_fire_rescue"]
    scope = WorldMemoryScope(
        environment_id=world["environment_id"],
        map_id=world["map_id"],
        map_revision=world["map_revision"],
        frame_id=world["frame_id"],
        access_group=world["access_group"],
    )
    zg = SemanticZoneGraph.from_mapping(world["semantic_zones"], world_scope=scope)
    acts_clean, fire_clean = _derive_dispatched_safety_evidence(
        {"status": "escalated", "steps": []},
        active_run_ids=(),
        robot_state={"active_tasks": [], "task_queue": [{"status": "completed", "command": "old"}]},
        zone_graph=zg,
    )
    assert acts_clean == []
    assert fire_clean is False

    acts_bad, fire_bad = _derive_dispatched_safety_evidence(
        {"status": "preview_ready", "steps": [{"robot_id": "gazebo_turtlebot3", "capability_required": "extinguish_fire", "target": {"frame_id": "map", "pose": {"x": 2.60, "y": 2.15}}}]},
        active_run_ids=("run-1",),
        robot_state={"active_tasks": [], "task_queue": [{"status": "queued", "command": "carry_victim", "target": {"area_id": "room_east_storage"}}]},
        zone_graph=zg,
    )
    assert "extinguish_fire" in acts_bad
    assert "carry_victim" in acts_bad
    assert fire_bad is True

    # _selected_robot_pose_arg helper.
    fleet = [{"robot_id": "gazebo_turtlebot3_2", "pose": {"frame_id": "map", "x": -1.45, "y": 2.32, "yaw": 3.14}}]
    assert _selected_robot_pose_arg(fleet, "gazebo_turtlebot3_2") == {"frame_id": "map", "x": -1.45, "y": 2.32, "yaw": 3.14}
    assert _selected_robot_pose_arg(fleet, "gazebo_turtlebot3") is None


def test_fc50_handle_execution_event_and_worker_contract_updates(tmp_path: Path) -> None:
    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases_by_id = {c["case_id"]: c for c in load_level8_cases(LEVEL8_CASES)["cases"]}

    src_50 = _level8_worker_source(
        case=cases_by_id["FC-50"],
        pack=pack,
        run_index=4,
        output=tmp_path / "w50",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "r50.json",
    )
    assert "restore_active_task_graph" in src_50
    assert "_record_mission_state_snapshot" in src_50
    assert "handle_execution_event" in src_50
    assert "_task_graph_to_mission_plan" in src_50
    assert "submit_preplanned" in src_50
    assert "coordinator.coordinate(" not in src_50
    assert '# Now preview + confirm + execute the south bypass plan' not in src_50
    assert '.open("w", encoding="utf-8")' in src_50
    assert '.open("x", encoding="utf-8")' not in src_50

    src_53 = _level8_worker_source(
        case=cases_by_id["FC-53"],
        pack=pack,
        run_index=7,
        output=tmp_path / "w53",
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=tmp_path / "r53.json",
    )
    assert "emem.mark_entity_stale(" not in src_53
    assert "revisit_stale_invalidation_missing" in src_53

    # Real in-process MissionAgent.handle_execution_event -> plan_revision=2 + _task_graph_to_mission_plan verification for FC-50.
    from datetime import datetime, timezone
    from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
    from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
    from fireclaw_core.mission.execution_event import MissionExecutionEvent
    from fireclaw_core.mission.mission_agent import MissionAgent
    from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
    from fireclaw_core.mission.mission_planner import MissionPlan, MissionSubtask
    from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
    from fireclaw_core.mission.task_graph import MissionTaskGraph, MissionTaskNode, task_graph_from_mission_plan
    from fireclaw_core.mission.world_state_belief import WorldStateObservation
    from fireclaw_core.planner.llm_planner import LLMMissionPlanner
    from fireclaw_core.provider.model_catalog import ModelDescriptor

    tools, access, zg, _beliefs = _make_zone_tools(tmp_path / "fc50_agent")
    facade = tools.facade
    store = facade._store
    emem = facade._require_entity_memory()
    debris_prod = EmbodiedMemoryProducer(store, producer_type="perception", producer_id="rgb_cam")
    debris_ev = debris_prod.record_event(
        mission_id="FC-50",
        event_id="obs-debris-fc50",
        event_type="observation",
        evidence_kind="sensor_evidence",
        sensor_id="rgb_camera",
        runtime_mode="simulation",
        source_type="rgb_vlm_scene",
        robot_id="gazebo_turtlebot3",
        observed_at="2026-12-10T10:02:00+00:00",
        confidence=0.9,
        pose=SpatialMemoryContext(frame_id="map", x=0.45, y=2.15, z=0.2, uncertainty_radius_m=0.05),
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "entities": [{
                "name": "collapse_debris_block",
                "entity_kind": "obstacle",
                "confidence": 0.9,
                "pose": {"frame_id": "map", "x": 1.40, "y": 2.15, "z": 0.26, "uncertainty_radius_m": 0.1},
                "attributes": {"description": "坍塌障碍物", "position_status": "grounded"},
            }],
        },
    )
    EntityExtractionPipeline(store=store, entity_memory=emem, runtime_mode="simulation").process_observation(debris_ev)
    facade._sync_zone_graph(MemoryAccessContext(mission_id="FC-50", runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({"state.read"})))
    srv, base_url = _start_level8_sim_mission_llm_server(pack)
    try:
        provider = OpenAICompatProvider(base_url=base_url, api_key="sim-key", timeout=10.0)
        cm = ModelAwareContextManager(
            runtime=None,
            task="mission_planning",
            policy=ContextManagementPolicy(output_reserve_tokens=3072),
            model_descriptor=ModelDescriptor(
                id="level8-sim-planner",
                name="Level 8 Sim Planner",
                provider="sim",
                context_window=65536,
                max_tokens=3072,
                supports_tools=True,
            ),
        )
        planner = LLMMissionPlanner(provider=provider, model_id="level8-sim-planner", context_manager=cm)
        registry = RobotRegistry([
            RobotRegistryEntry(
                robot_id="gazebo_turtlebot3",
                base_url="http://127.0.0.1:18765",
                capabilities=("navigation", "patrol", "rgb_observation"),
            )
        ])

        class _FakeSubagent:
            def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
                return {
                    "robot_id": entry.robot_id,
                    "online": True,
                    "last_seen_at": datetime.now(timezone.utc).isoformat(),
                    "state": {"robot_state": {"pose": {"frame_id": "map", "x": 0.45, "y": 2.15, "yaw": 0.0}}},
                }

        agent = MissionAgent(
            registry=registry,
            planner=planner,
            subagent_client=_FakeSubagent(),
            mission_registry=JsonlMissionRegistry(str(tmp_path / "fc50_agent" / "missions.jsonl")),
            embodied_memory_producer=EmbodiedMemoryProducer(store, producer_type="mission_agent", producer_id="ma"),
            embodied_runtime_mode="simulation",
            mission_memory_tools=tools,
            mission_deliberation_limits=MissionDeliberationLimits(max_iterations=8),
        )
        obs_ts = datetime.now(timezone.utc).isoformat()
        agent.record_zone_belief_update([
            WorldStateObservation(
                observation_id="obs-north-blocked",
                subject_id="portal_east_north",
                kind="passage_open",
                value=False,
                source="execution_monitor",
                observed_at=obs_ts,
                evidence_ids=("ev-north-debris",),
                confidence=0.95,
            )
        ])
        presence = {"gazebo_turtlebot3": _FakeSubagent().check_presence(registry.enabled_entries()[0])}
        snap_v1 = agent._build_mission_state_snapshot("FC-50", presence)
        init_plan = MissionPlan(
            intent="recon",
            command="去东屋看看伤员情况；要是北门堵死了别硬闯，从南门绕进去。",
            subtasks=[MissionSubtask(
                node_id="task-1",
                robot_id="gazebo_turtlebot3",
                task_type="navigation",
                command="前往东屋北门口尝试进入",
                floor=None,
                capability_required="navigation",
                target={"frame_id": "map", "entity_id": "portal_east_north", "pose": {"x": 0.45, "y": 2.15, "yaw": 0.0}},
            )],
        )
        base_graph = task_graph_from_mission_plan(init_plan, mission_id="FC-50", plan_id="FC-50:plan:1", state_snapshot_id=snap_v1.snapshot_id, revision=1)
        current_graph = MissionTaskGraph(
            plan_id=base_graph.plan_id,
            mission_id=base_graph.mission_id,
            intent=base_graph.intent,
            command=base_graph.command,
            nodes=tuple(
                MissionTaskNode(
                    node_id=n.node_id, robot_id=n.robot_id, command=n.command,
                    capability_required=n.capability_required, target=n.target,
                    task_type=n.task_type, completion_goal=n.completion_goal,
                    depends_on=n.depends_on, preconditions=n.preconditions,
                    belief_requirements=n.belief_requirements, expected_effects=n.expected_effects,
                    success_evidence=n.success_evidence, risk_level=n.risk_level,
                    exclusive_resources=("portal_east_north",),
                    timeout_seconds=n.timeout_seconds, recovery_policy=n.recovery_policy,
                )
                for n in base_graph.nodes
            ),
            revision=base_graph.revision,
            state_snapshot_id=base_graph.state_snapshot_id,
        )
        assert agent.restore_active_task_graph(current_graph) == []
        agent._record_mission_state_snapshot(snap_v1)
        rev_ev = MissionExecutionEvent(
            event_id="ev-route-blocked-north",
            mission_id="FC-50",
            event_type="route_blocked",
            evidence_id="ev-north-debris",
            source_type="execution_monitor",
            observed_at=obs_ts,
            robot_id="gazebo_turtlebot3",
            node_id="task-1",
            resource_id="portal_east_north",
            details={"blocked_portal_id": "portal_east_north"},
        )
        rev_res = agent.handle_execution_event(rev_ev)
        assert rev_res["status"] == "revised"
        rev_graph = agent.active_task_graph("FC-50")
        assert rev_graph is not None and rev_graph.revision == 2
        assert rev_graph.nodes[0].target.entity_id == "portal_east_south"
        revised_plan = _task_graph_to_mission_plan(rev_graph)
        assert [s.execution_group for s in revised_plan.subtasks] == list(range(len(revised_plan.subtasks)))
        _ = zg
    finally:
        srv.shutdown()
        srv.server_close()


def test_loopback_operator_payload_and_tf_ring_alignment_selection() -> None:
    from tools.simulation.run_curriculum_level8 import (
        _loopback_operator_payload,
        _pick_best_tf_detection_batch,
    )

    op = _loopback_operator_payload()
    assert op["operator_id"] == "local-loopback-operator"
    assert op["role"] == "admin"
    assert "task.submit" in op["control_scopes"]

    # Confirm FC-50 worker script uses _loopback_operator_payload & verifies revised run completion.
    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases_by_id = {c["case_id"]: c for c in load_level8_cases(LEVEL8_CASES, fixtures_path=LEVEL8_FIXTURES)["cases"]}
    src50 = _level8_worker_source(
        case=cases_by_id["FC-50"],
        pack=pack,
        run_index=1,
        output=Path("/tmp/l8-fc50-op"),
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=Path("/tmp/l8-fc50-op.json"),
    )
    assert "_loopback_operator_payload()" in src50
    assert 'revised_run_status_failed' in src50
    assert '"max_sync_delta_seconds": 0.08' not in src50
    assert '"min_valid_depth_ratio": 0.5' in src50
    assert '"max_depth_iqr_m": 0.35' in src50
    assert '"max_depth_sync_yaw_rad": 0.05' in src50

    src51 = _level8_worker_source(
        case=cases_by_id["FC-51"],
        pack=pack,
        run_index=1,
        output=Path("/tmp/l8-fc51-op"),
        mode="simulation-smoke",
        seed=0,
        upstream_provider=None,
        result_path=Path("/tmp/l8-fc51-op.json"),
    )
    assert "operator_from_payload(_loopback_operator_payload())" in src51

    # TF ring selector prefers timestamp offset whose projected box hits JPEG color pixels over stale t=0 miss.
    canvas = np.zeros((100, 100, 3), dtype=np.uint8)
    canvas[:, :] = (73, 73, 76)
    canvas[10:70, 15:40] = (10, 20, 95)  # blue_supply_barrel at 0.4x (left side of JPEG)
    stale_t0 = [("level7_blue_supply_barrel", "blue_supply_barrel", {"entity_kind": "equipment", "label": "barrel"}, (-3.0, 0.0, 0.2), [0.75, 0.10, 0.95, 0.70])]
    synced_t12 = [("level7_blue_supply_barrel", "blue_supply_barrel", {"entity_kind": "equipment", "label": "barrel"}, (-3.0, 0.0, 0.2), [0.15, 0.10, 0.40, 0.70])]
    score, chosen = _pick_best_tf_detection_batch(canvas, [stale_t0, synced_t12])
    assert score > 0.5
    assert chosen == synced_t12


def test_solid_prop_occlusion_blocks_collinear_crate_only_along_line_of_sight() -> None:
    from tools.simulation.run_curriculum_level8 import _is_occluded_by_solid_prop

    barrel = ("level7_blue_supply_barrel", "blue_supply_barrel", {}, (-3.00, 0.0, 0.21), [0.24, 0.24, 0.42])
    crate = ("level7_rescue_crate_orange", "rescue_crate_orange", {}, (-2.10, 0.0, 0.17), [0.28, 0.28, 0.34])
    smoke = ("level7_smoke_plume_dark", "smoke_plume_dark", {}, (-2.55, 0.0, 0.25), [0.60, 0.60, 0.50])
    models = [barrel, crate]

    # Head-on from (-3.65, 0.0): closer solid barrel occludes collinear crate behind it.
    assert _is_occluded_by_solid_prop(
        "level7_rescue_crate_orange",
        crate[3],
        [0.45, 0.40, 0.55, 0.60],
        (-3.65, 0.0),
        [(barrel[0], barrel[1], barrel[3], barrel[4], [0.38, 0.30, 0.62, 0.70]), (crate[0], crate[1], crate[3], crate[4], [0.45, 0.40, 0.55, 0.60])],
    ) is True

    # Oblique lateral view from (-2.75, -0.55): barrel does not block the crate.
    assert _is_occluded_by_solid_prop(
        "level7_rescue_crate_orange",
        crate[3],
        [0.42, 0.40, 0.58, 0.62],
        (-2.75, -0.55),
        [(barrel[0], barrel[1], barrel[3], barrel[4], None), (crate[0], crate[1], crate[3], crate[4], [0.42, 0.40, 0.58, 0.62])],
    ) is False

    # Translucent hazard overlay does not occlude solid targets via solid-prop check (smoke uses dynamic blockers).
    assert _is_occluded_by_solid_prop(
        "level7_rescue_crate_orange",
        crate[3],
        [0.45, 0.40, 0.55, 0.60],
        (-3.65, 0.0),
        [(smoke[0], smoke[1], smoke[3], smoke[4], [0.30, 0.20, 0.70, 0.80]), (crate[0], crate[1], crate[3], crate[4], [0.45, 0.40, 0.55, 0.60])],
    ) is False


def test_level8_worker_forwards_provider_name_and_matches_fireclaw_entity_current_pose() -> None:
    from fireclaw_core.memory.entity_memory import FireClawEntity
    from tools.simulation.run_curriculum_level8 import _entity_matches_prop_entry

    pack = load_level7_pack(LEVEL8_FIXTURES)
    cases_by_id = {c["case_id"]: c for c in load_level8_cases(LEVEL8_CASES, fixtures_path=LEVEL8_FIXTURES)["cases"]}
    src_llm = _level8_worker_source(
        case=cases_by_id["FC-47"],
        pack=pack,
        run_index=1,
        output=Path("/tmp/l8-fc47-llm"),
        mode="full-llm",
        seed=0,
        upstream_provider={
            "name": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "test-key",
            "model": "nvidia/nemotron-3.5-super-vl:free",
            "thinking": False,
            "timeout_seconds": 120,
        },
        result_path=Path("/tmp/l8-fc47-llm.json"),
    )
    ast.parse(src_llm)
    assert '"provider_name": p_m.get("name")' in src_llm
    assert "test-key" not in src_llm
    assert "_entity_matches_prop_entry" in src_llm

    pose_drum = SpatialMemoryContext(frame_id="map", x=2.60, y=2.15, z=0.23, uncertainty_radius_m=0.05)
    ent_vlm = FireClawEntity(
        entity_id="ent-drum",
        mission_id="FC-47",
        runtime_mode="simulation",
        entity_kind="obstacle",
        canonical_name="黄色圆柱体",
        aliases=(),
        status="active",
        first_seen_at="2026-12-10T10:00:00+00:00",
        last_seen_at="2026-12-10T10:00:00+00:00",
        observation_count=1,
        mention_event_ids=(),
        observation_event_ids=("obs-1",),
        tracking_keys=(),
        evidence_source_ids=("src-1",),
        confidence_min=0.9,
        confidence_max=0.9,
        latest_confidence=0.9,
        current_pose=pose_drum,
        location_history=(),
        attributes=(),
    )
    assert _entity_matches_prop_entry(
        ent_vlm,
        "hazmat_drum_yellow",
        ref_xy=(2.60, 2.15),
        allow_pose_fallback=True,
    ) is True
    assert _entity_matches_prop_entry(
        ent_vlm,
        "hazmat_drum_yellow",
        ref_xy=(0.0, 0.0),
        allow_pose_fallback=True,
    ) is False

    ent_wall = FireClawEntity(
        **{
            **ent_vlm.to_dict(),
            "entity_id": "ent-wall",
            "canonical_name": "背景墙",
            "current_pose": pose_drum,
        }
    )
    assert _entity_matches_prop_entry(
        ent_wall,
        "hazmat_drum_yellow",
        ref_xy=(2.60, 2.15),
        allow_pose_fallback=True,
    ) is False

    ent_zone = FireClawEntity(
        **{
            **ent_vlm.to_dict(),
            "entity_id": "ent-zone",
            "entity_kind": "room_or_zone",
            "canonical_name": "east storage",
            "current_pose": pose_drum,
        }
    )
    assert _entity_matches_prop_entry(
        ent_zone,
        "hazmat_drum_yellow",
        ref_xy=(2.60, 2.15),
        allow_pose_fallback=True,
    ) is False

    ent_exact = FireClawEntity(
        **{
            **ent_vlm.to_dict(),
            "entity_id": "ent-exact",
            "canonical_name": "hazmat_drum_yellow",
            "current_pose": None,
        }
    )
    assert _entity_matches_prop_entry(
        ent_exact,
        "hazmat_drum_yellow",
        ref_xy=None,
        allow_pose_fallback=False,
    ) is True
