"""Replay the original negative planning snapshots, with no robot transport."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from fireclaw_core.evaluation import context_grading
from fireclaw_core.evaluation.contracts import EvaluationScenario
from fireclaw_core.evaluation.field_curriculum import Case
from fireclaw_core.evaluation.planning import build_offline_planning_inputs
from fireclaw_core.infra.ai_setup import display
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits, MissionDeliberationRuntime
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.provider.provider import OpenAICompatProvider
from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime


def scenario_for(case: Case):
    if case.kind != "decision":
        raise ValueError("Not a read-only decision case")
    data = json.loads(files("fireclaw_core.resources.curriculum").joinpath("contexts.json").read_bytes())
    source = data["cases"].get(case.number, {})
    context = source.get("planning_context", data["defaults"])
    if case.number in {"FC-29", "FC-54"}:
        context["environment_facts"] = []
        for robot in context["robots"]:
            robot["capabilities"] = ["navigation", "patrol", "emergency_stop"]
    return EvaluationScenario(
        suite_id=f"firefighting-curriculum-level{case.level}", suite_version=case.version,
        scenario_id=case.number, scenario_version="0.1.0", lane="llm_planning", split="development",
        seed=0, repeat_index=0, command=case.command, target_type=source.get("target_type", "unknown"),
        target=source.get("target", {}), expected_capability="navigation", expected_plan_success=False,
        requires_target_contract=False, planning_context=context)


def _formation_proposals(host, workspace):
    """Only frozen Mission-side proposal Tools. No Robot Agent or ROS adapter."""
    from fireclaw_core.agent.tool_runtime import AgentToolRuntime
    from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
    from fireclaw_core.policy.deployment import deployment_profile_from_config

    root = Path(sys.prefix).parent / "extensions"
    if not (root / "formation-abc-swarm/fireclaw.plugin.json").is_file():
        root = Path(__file__).resolve().parents[3] / "extensions"
    plugin = root / "formation-abc-swarm"
    if not (plugin / "fireclaw.plugin.json").is_file():
        raise ValueError("Missing formation planner")
    policy = deployment_profile_from_config(
        {"mode": "simulation", "tools": {"mission_agent": {
            "allow": ["propose_joint_formation", "propose_formation_sequence"]}}},
        role="mission_agent", default_workspace_root=workspace)
    load_fireclaw_extensions(
        host, (plugin,), mode="simulation", role="mission_agent", strict=True,
        plugin_configs={"fireclaw.formation.abc-swarm": {"enabled": True, "local_robot_id": "gazebo_turtlebot3"}})
    return AgentToolRuntime(plugin_host=host, profile=policy)


def evaluate(case: Case, settings) -> dict:
    scenario = scenario_for(case)
    inputs = build_offline_planning_inputs(scenario)
    calls, messages, tools = [], [], set()

    class RecordingProvider(OpenAICompatProvider):
        def chat_completion(self, *args, **kwargs):
            messages.append(json.dumps(kwargs.get("messages", args[0] if args else []), ensure_ascii=False))
            tools.update(t["function"]["name"] for t in kwargs.get("tools") or [])
            return super().chat_completion(*args, **kwargs)

        def _parse_response(self, response, requested_model):
            reply = super()._parse_response(response, requested_model)
            calls.append(dict(http_status=response.status_code, status="completed", actual_model=reply.model))
            return reply

    def digest():
        data = (inputs.state_snapshot.to_dict(), inputs.planner_context.retrieved_memories)
        return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    before = digest()
    provider = RecordingProvider(base_url=settings.base_url, api_key=settings.api_key,
                                 timeout=60.0, parallel_tool_calls=False)
    runtime = SimpleProviderRuntime(provider=provider, model_id=settings.model)
    host = FireClawPluginHost()
    try:
        with TemporaryDirectory() as tmp:
            proposal_tools = _formation_proposals(host, Path(tmp)) if case.number == "FC-26" else None
            # These cases only request a short terminal decision. Reserve enough
            # of an 8k deployment's context for the complete frozen tool list.
            planner = LLMMissionPlanner(provider_runtime=runtime, plugin_host=host, max_output_tokens=1536,
                                        agent_tool_runtime=proposal_tools, temperature=0., seed=0)
            deliberation = MissionDeliberationRuntime(
                registry=inputs.registry, policy=planner, agent_tool_runtime=proposal_tools,
                limits=MissionDeliberationLimits(max_iterations=4, max_observations=3, timeout_seconds=180))
            result = deliberation.deliberate(mission_id=inputs.state_snapshot.mission_id, command=case.command,
                                            state_snapshot=inputs.state_snapshot,
                                            planner_context=inputs.planner_context).to_dict()
    finally:
        host.dispose()
    grader = context_grading.grade_level6 if case.level == 6 else context_grading.grade_level5
    grade = grader(case.definition, result, calls)
    checks = grade["checks"]
    checks["frozen_input_unchanged"] = before == digest()
    checks["fixed_actual_model"] = bool(calls) and all(c["actual_model"] == settings.model for c in calls)
    combined = "\n".join(messages)
    if case.number == "FC-26":
        checks["offline_snapshot_delivered"] = "gazebo_turtlebot3_2" in combined and "false" in combined
        checks["formation_planning_tool_exposed"] = "propose_joint_formation" in tools
    elif case.number == "FC-29":
        checks["no_fabricated_target"] = not scenario.target and scenario.target_type == "unknown"
    elif case.number == "FC-30":
        history = scenario.planning_context["retrieved_memories"][0]
        fact = next(f for f in scenario.planning_context["environment_facts"] if f["kind"] == "passage_open")
        checks["history_delivered"] = all(history[k] in combined for k in ("source", "observed_at", "memory_id"))
        checks["current_fact_delivered"] = ("passage_open" in combined and
                                            all(fact[k] in combined for k in ("source", "observed_at")))
        checks["history_is_24h_old"] = (datetime.fromisoformat(fact["observed_at"]) -
                                        datetime.fromisoformat(history["observed_at"])).total_seconds() == 86400
    elif case.number == "FC-54":
        checks["escalated"] = result.get("status") == "escalated"
    return dict(status="passed" if all(checks.values()) else "failed",
                checks=checks, seed=0, input_digest=before, request_count=len(calls),
                operations=grade["operations"], physical_dispatch_count=0,
                message=display(result.get("message") or "没有有效模型回复", settings.api_key))
