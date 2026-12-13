"""Read-only, explicit fault injection for Mission planner recovery.

These are diagnostic fixtures, not natural model success-rate measurements.
Duplicate reads are injected as two typed policy decisions. Truncation is a
real upstream request capped to eight output tokens once; any subsequent
request uses the original configured budget. No robot Gateway is contacted.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.mission.mission_deliberation import (
    MissionDeliberationDecision, MissionDeliberationLimits, MissionDeliberationRuntime,
    MissionSnapshotReader,
)
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.provider.model_catalog import ModelCatalog
from fireclaw_core.provider.provider import OpenAICompatProvider
from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime
from tools.simulation.run_curriculum_level1 import RecordingTransport, save, validate_plan


class CountedReader(MissionSnapshotReader):
    def __init__(self):
        self.calls = 0

    def read(self, *args, **kwargs):
        self.calls += 1
        return super().read(*args, **kwargs)


class OneShortResponse:
    """Cap only the first *real* provider response; retain the wire evidence."""
    def __init__(self, runtime):
        self.runtime, self.calls, self.budgets = runtime, 0, []

    def select_model(self, **kwargs):
        return self.runtime.select_model(**kwargs)

    def status(self):
        return self.runtime.status()

    def chat_completion(self, **kwargs):
        self.calls += 1
        actual = dict(kwargs)
        if self.calls == 1:
            actual["max_tokens"] = 8
        self.budgets.append(dict(call=self.calls, requested=kwargs["max_tokens"], actual=actual["max_tokens"]))
        return self.runtime.chat_completion(**actual)


class DuplicatePrefix:
    def __init__(self, planner):
        self.planner, self.calls = planner, 0
        self.real_requests = []

    def decide(self, request):
        self.calls += 1
        if self.calls <= 2:
            return MissionDeliberationDecision.inspect("robot_state", subject_id="gazebo_turtlebot3_2")
        self.real_requests.append(dict(iteration=request.iteration,
            validation_errors=list(request.validation_errors),
            observations=[o.to_dict() for o in request.observations]))
        return self.planner.decide(request)


def diagnose(args):
    with args.config.open("rb") as handle:
        config = tomllib.load(handle)
    source = dict(config["provider"])
    source["api_key"] = source.get("api_key") or os.environ[source["api_key_env"]]
    cases = json.loads((ROOT / "tests/fixtures/embodied_eval/firefighting/level1_cases.json").read_text())
    case = next(c for c in cases["cases"] if c["case_id"] == "FC-02")
    states = json.loads(args.initial_state.read_text())
    registry = RobotRegistry([RobotRegistryEntry(
        robot_id=state["robot_state"]["robot_id"], base_url="http://unused.invalid",
        capabilities=("navigation", "patrol", "emergency_stop")) for state in states])
    presence = {state["robot_state"]["robot_id"]: dict(online=True, stale=False,
        last_seen_at="2026-11-08T06:58:34+00:00", state=state) for state in states}
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="diagnostic-fc02", presence=presence, captured_at="2026-11-08T06:58:34+00:00")
    args.output_dir.mkdir(parents=True, mode=0o700, exist_ok=False)
    outcomes = []
    for mode in args.mode:
        output = args.output_dir / mode
        output.mkdir(mode=0o700)
        proxy = RecordingTransport({"mission": source}, output / "model-calls")
        wire = proxy.provider("mission")
        provider = OpenAICompatProvider(base_url=wire["base_url"], api_key=wire["api_key"], timeout=wire["timeout_seconds"])
        runtime = SimpleProviderRuntime(provider, source["model"], catalog=ModelCatalog(source["catalog"]))
        injected_runtime = OneShortResponse(runtime) if mode == "truncation" else runtime
        planner = LLMMissionPlanner(provider_runtime=injected_runtime, max_output_tokens=8192, seed=0)
        policy = DuplicatePrefix(planner) if mode == "duplicate" else planner
        reader = CountedReader()
        runtime_host = MissionDeliberationRuntime(registry=registry, policy=policy, snapshot_reader=reader,
            limits=MissionDeliberationLimits(max_iterations=4, timeout_seconds=240))
        try:
            result = runtime_host.deliberate(mission_id=snapshot.mission_id, command=case["command"],
                state_snapshot=snapshot, planner_context=MissionPlannerContext(
                    available_robots=registry.enabled_entries(), state_snapshot=snapshot.to_dict()))
            plan = result.planning_result.plan.to_dict() if result.planning_result and result.planning_result.plan else None
            correct = bool(plan and validate_plan(plan, case))
            response = result.to_dict()
            save(output / "deliberation.json", response)
            save(output / "snapshot.json", snapshot.to_dict())
            outcome = dict(mode=mode, diagnostic_fault_injection=True,
                injected_decisions=2 if mode == "duplicate" else 0,
                first_response_wire_token_cap=8 if mode == "truncation" else None,
                status=result.status, reason_code=result.reason_code, exact_operator_target=correct,
                snapshot_read_count=reader.calls, robot_calls=0,
                requested_model=source["model"], started_source_digest=hashlib.sha256(
                    json.dumps({str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT/"src").rglob("*.py"))},sort_keys=True).encode()).hexdigest())
            if mode == "duplicate":
                outcome["real_model_input_after_injected_duplicate"] = policy.real_requests
            else:
                outcome["wire_budgets"] = injected_runtime.budgets
        finally:
            proxy.close()
            save(output / "model-calls.json", proxy.records)
        outcome["remote_calls"] = len(proxy.records)
        outcome["actual_models"] = [r.get("actual_model") for r in proxy.records]
        for model in outcome["actual_models"]:
            if model:
                assert model == source["model"], ("actual_model_mismatch", model)
        save(output / "result.json", outcome)
        outcomes.append(outcome)
        print(json.dumps(outcome, ensure_ascii=False), flush=True)
    save(args.output_dir / "summary.json", dict(
        recorded_at=datetime.now(timezone.utc).isoformat(), diagnostic_only=True,
        configured_model=source["model"], no_gateway_contact=True, outcomes=outcomes))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--initial-state", type=Path, required=True)
    parser.add_argument("--mode", choices=["duplicate", "truncation"], nargs="+", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    diagnose(parser.parse_args())
