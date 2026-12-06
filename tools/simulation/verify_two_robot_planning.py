"""Verify live two-robot Mission planning with frozen inputs and no dispatch.

Uses the configured Provider and production LLMMissionPlanner defaults. Never
constructs a Gateway, scheduler or Robot Adapter, and never prints credentials.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from fireclaw_core.evaluation.contracts import load_evaluation_suite
from fireclaw_core.evaluation.planning import build_offline_planning_inputs, RecordingProviderRuntime
from fireclaw_core.gateway.config import load_config
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits, MissionDeliberationRuntime
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.planner.planner_builder import build_provider_runtime

GOALS = {"gazebo_turtlebot3": (-1.7, -0.8), "gazebo_turtlebot3_2": (-1.7, 1.1)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "fireclaw.sim.toml")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--live-state", action="store_true",
                        help="Read current /state from both configured Gateways without dispatch")
    parser.add_argument("--model", help="Verification-only free model override; leaves deployment unchanged")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=False)
    cfg = load_config(args.config.resolve())
    if args.model and not args.model.endswith(":free"):
        raise ValueError("Verification model overrides must use an explicit free variant")
    suite = json.loads((ROOT / "tests/fixtures/embodied_eval/planning_scenarios.json").read_text())
    suite["suite_id"] = "two-robot-planning-smoke"
    defaults = suite["defaults"]
    defaults.update(expected_capability="navigation", expected_task_count=2, expected_task_types=["navigation"])
    template = defaults["planning_context"]["robots"][0]
    robots = []
    for identity in GOALS:
        robot = deepcopy(template)
        robot.update(robot_id=identity, base_url="offline://" + identity, capabilities=["navigation", "patrol", "emergency_stop"])
        robots.append(robot)
    defaults["planning_context"]["robots"] = robots
    if args.live_state:
        from fireclaw_core.agent.robot_profile import load_robot_capability_profiles
        from fireclaw_core.agent.robot_registry import RobotRegistryEntry
        from fireclaw_core.subagent.subagent_client import RobotSubagentClient

        profiles = {profile.robot_id: profile for profile in load_robot_capability_profiles(cfg["mission_robot_profiles"])}
        client = RobotSubagentClient(timeout_seconds=30)
        for robot in robots:
            profile = profiles[robot["robot_id"]]
            state = client.get_state(RobotRegistryEntry(
                robot_id=profile.robot_id, base_url=profile.base_url, capabilities=profile.capabilities,
            ))
            if not state.get("robot_state", {}).get("pose"):
                raise ValueError("Live planning verification requires each robot's own current pose")
            robot["presence"] = {
                "online": True, "stale": False, "last_seen_at": datetime.now(timezone.utc).isoformat(),
                "state": {key: state[key] for key in ("robot_state", "environment_state", "task_capacity", "emergency_stop") if key in state},
            }
        defaults["planning_context"]["captured_at"] = datetime.now(timezone.utc).isoformat()
    scenario = deepcopy(suite["scenarios"][0])
    scenario.update(scenario_id="two-robot-separate-targets", command=(
        "两台机器人同时分别巡检：gazebo_turtlebot3 到当前 map 坐标 (-1.7, -0.8)，"
        "gazebo_turtlebot3_2 到当前 map 坐标 (-1.7, 1.1)。每台只负责自己的目标，"
        "任务之间没有先后依赖。只生成计划，不执行。"
    ))
    suite["scenarios"] = [scenario]
    fixture_path = args.output_dir / "planning-input-suite.json"
    fixture_path.write_text(json.dumps(suite, ensure_ascii=False, indent=2))
    case = load_evaluation_suite(fixture_path).scenarios[0]
    inputs = build_offline_planning_inputs(case)
    catalog = cfg.get("model_catalog_path")
    if catalog:
        catalog = str((ROOT / catalog).resolve())
    selected_model = args.model or cfg.get("model")
    if args.model:
        # The observed failure backend advertises a larger context than the
        # router's conservative local catalog. Keep that conservative budget.
        raw_catalog = json.loads(Path(catalog).read_text())
        entry = deepcopy(next(item for item in raw_catalog["models"] if item["id"] == cfg["model"]))
        entry.update(id=selected_model, name="Verification-only " + selected_model)
        catalog_path = args.output_dir / "verification-model-catalog.json"
        catalog_path.write_text(json.dumps({"models": [entry]}))
        catalog = str(catalog_path)
    runtime = RecordingProviderRuntime(build_provider_runtime(
        provider_base_url=cfg.get("provider_base_url"),
        provider_api_key=cfg.get("provider_api_key") or os.environ.get(cfg.get("provider_api_key_env") or ""),
        provider_timeout_seconds=cfg.get("provider_timeout_seconds") or 60,
        provider_thinking=cfg.get("provider_thinking"), model=selected_model,
        model_catalog_path=catalog,
    ), provider_name=cfg.get("provider_name") or "configured-provider")
    output_tokens = cfg.get("planner_max_output_tokens") or 3072
    planner = LLMMissionPlanner(provider_runtime=runtime, temperature=0, seed=case.seed,
                                max_output_tokens=output_tokens)
    deliberation = MissionDeliberationRuntime(
        registry=inputs.registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=4, max_observations=3, timeout_seconds=180),
    )
    result = deliberation.deliberate(
        mission_id=inputs.state_snapshot.mission_id, command=case.command,
        state_snapshot=inputs.state_snapshot, planner_context=inputs.planner_context,
    )
    (args.output_dir / "deliberation-result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    # Requests contain the frozen fixture, optionally read-only live robot
    # state, and Tool schemas. Provider credentials are not serialized.
    (args.output_dir / "provider-calls.json").write_text(json.dumps(runtime.calls, ensure_ascii=False, indent=2))
    tasks = list(result.planning_result.plan.subtasks) if result.planning_result and result.planning_result.plan else []
    checks = {"plan_proposed": result.status == "proposed", "two_tasks": len(tasks) == 2,
              "two_robot_ids": {task.robot_id for task in tasks} == set(GOALS),
              "same_parallel_group": len({task.execution_group for task in tasks}) == 1 and len(tasks) == 2}
    checks["separate_target_bindings"] = len(tasks) == 2 and all(
        (task.target.get("pose", {}).get("x"), task.target.get("pose", {}).get("y")) == GOALS.get(task.robot_id)
        for task in tasks
    )
    summary = {
        "status": "passed" if all(checks.values()) else "failed", "physical_dispatch_count": 0,
        "configured_model": cfg.get("model"), "verification_model": selected_model,
        "live_robot_state": args.live_state, "production_output_reserve_tokens": output_tokens,
        "planning_status": result.status, "reason_code": result.reason_code, "checks": checks,
        "subtasks": [{"robot_id": task.robot_id, "execution_group": task.execution_group, "target": task.target} for task in tasks],
        "provider_calls": [{key: call.get(key) for key in ("status", "latency_ms", "tool_names")} | {
            "model": call.get("response", {}).get("model"), "usage": call.get("response", {}).get("usage"),
        } for call in runtime.calls],
    }
    (args.output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if summary["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
