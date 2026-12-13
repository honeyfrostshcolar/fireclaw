from __future__ import annotations

from dataclasses import replace

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.graph_proposal import (
    MissionGraphCompiler, MissionGraphCompilationError, MissionGraphProposal,
    MissionGraphProposalNode,
)
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.task_graph import MissionTarget
from fireclaw_core.planner.llm_planner import (
    LLMMissionPlanner, MISSION_GRAPH_PROPOSAL_TOOL, build_constrained_graph_proposal_tool,
)


def setup():
    entries = [RobotRegistryEntry(robot_id=r,base_url=f"http://{r}.test",capabilities=("navigation",))
               for r in ("robot-a","robot-b")]
    registry = RobotRegistry(entries)
    presence = {r.robot_id:dict(online=True,last_seen_at="2026-11-06T00:00:00+00:00",state=dict(
        robot_state=dict(battery_percent=25 if r.robot_id=="robot-a" else 90),
        task_capacity=dict(active_execution_tasks=0,max_active_execution_tasks=1,available_execution_slots=1),
        emergency_stop=dict(active=False))) for r in entries}
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(
        mission_id="mission-1",presence=presence,captured_at="2026-11-06T00:00:01+00:00")
    node = MissionGraphProposalNode(node_id="go",task_type="navigation",command="Move to the given point",
        target=MissionTarget(frame_id="map",pose=dict(x=1.,y=0.,yaw=0.)),
        capability_required="navigation",completion_goal="Point reached")
    return registry,snapshot,node


def compile_node(registry,snapshot,node,**kwargs):
    proposal=MissionGraphProposal(intent="patrol",command=node.command,nodes=(node,))
    return MissionGraphCompiler(registry).compile(proposal,state_snapshot=snapshot,
        mission_id="mission-1",plan_id="plan-1",**kwargs)


def test_explicit_robot_identity_overrides_allocation_score_but_unspecified_keeps_allocator():
    registry,snapshot,node=setup()
    assert compile_node(registry,snapshot,node).plan.subtasks[0].robot_id=="robot-b"
    pinned=replace(node,robot_id="robot-a")
    assert compile_node(registry,snapshot,pinned).plan.subtasks[0].robot_id=="robot-a"
    assert MissionGraphProposalNode.from_dict(pinned.to_dict())==pinned
    assert "robot_id" not in node.to_dict()


@pytest.mark.parametrize("unavailable",["offline","stale","emergency","capability","capacity"])
def test_requested_robot_unavailable_never_silently_falls_back(unavailable):
    registry,snapshot,node=setup()
    first=snapshot.robots[0]
    changes={"offline":dict(online=False),"stale":dict(stale=True),
             "emergency":dict(emergency_stop_active=True),"capability":dict(capabilities=()),
             "capacity":dict(task_capacity=replace(first.task_capacity,available_execution_slots=0))}
    snapshot=replace(snapshot,robots=(replace(first,**changes[unavailable]),snapshot.robots[1]))
    reason = {"offline": "robot_offline", "stale": "robot_state_stale", "emergency": "emergency_stop_active",
        "capability": "required_capability_unavailable", "capacity": "task_capacity_exhausted"}[unavailable]
    with pytest.raises(MissionGraphCompilationError,match="Requested robot") as caught:
        compile_node(registry,snapshot,replace(node,robot_id="robot-a"))
    assert reason in str(caught.value)
    if unavailable != "capacity":
        assert "task_capacity_exhausted" not in str(caught.value)


def test_unknown_robot_and_conflicting_external_assignment_are_rejected():
    registry,snapshot,node=setup()
    with pytest.raises(MissionGraphCompilationError,match="Requested robot"):
        compile_node(registry,snapshot,replace(node,robot_id="robot-missing"))
    with pytest.raises(MissionGraphCompilationError,match="conflicting explicit"):
        compile_node(registry,snapshot,replace(node,robot_id="robot-a"),robot_assignments={"go":"robot-b"})


@pytest.mark.parametrize("identity",["","  ",False,7,[]])
def test_invalid_requested_identity_is_rejected_at_parsing(identity):
    _,_,node=setup()
    with pytest.raises(ValueError,match="robot_id"):
        MissionGraphProposalNode.from_dict({**node.to_dict(),"robot_id":identity})


def test_tool_exposes_optional_exact_requested_robot_without_changing_base_schema():
    registry,_,_=setup()
    tool=build_constrained_graph_proposal_tool(MissionPlannerContext(available_robots=registry.list_entries()))
    schema=tool["function"]["parameters"]["properties"]["nodes"]["items"]
    assert schema["properties"]["robot_id"]["enum"]==["robot-a","robot-b"]
    assert "robot_id" not in schema["required"]
    original=MISSION_GRAPH_PROPOSAL_TOOL["function"]["parameters"]["properties"]["nodes"]["items"]
    assert "enum" not in original["properties"]["robot_id"]


@pytest.mark.parametrize("field", ["robot_id", "robot", "assignments"])
def test_unknown_graph_fields_cannot_silently_drop_robot_constraints(field):
    from unittest.mock import MagicMock
    from fireclaw_core.provider.provider import ChatCompletion, ToolCall, TokenUsage
    registry,snapshot,node=setup()
    context=MissionPlannerContext(available_robots=registry.list_entries(),state_snapshot=snapshot.to_dict())
    planner=LLMMissionPlanner(provider=MagicMock(),model_id="test-model")
    arguments={"intent":"patrol","nodes":[node.to_dict()],field:"robot-a"}
    def response(values):
        return ChatCompletion(content=None,tool_calls=[ToolCall(id="call-1",name="propose_task_graph",arguments=values)],
            usage=TokenUsage(prompt_tokens=10,completion_tokens=10,total_tokens=20),model="test-model",finish_reason="tool_calls")
    try:
        rejected=planner._parse_graph_proposal_response(response(arguments),context,command="robot-a move",tool_schema=MISSION_GRAPH_PROPOSAL_TOOL)
        assert rejected.status=="error"
        assert rejected.graph_proposal is None
        assert "nodes[].robot_id" in rejected.message
        assert field in rejected.message
        corrected={"intent":"patrol","nodes":[{**node.to_dict(),"robot_id":"robot-a"}]}
        accepted=planner._parse_graph_proposal_response(response(corrected),context,command="robot-a move",tool_schema=MISSION_GRAPH_PROPOSAL_TOOL)
        assert accepted.status=="planned"
        compiled=MissionGraphCompiler(registry).compile(accepted.graph_proposal,state_snapshot=snapshot,
            mission_id="mission-1",plan_id="plan-1")
        assert compiled.plan.subtasks[0].robot_id=="robot-a"
    finally:
        planner.plugin_host.dispose()


def test_allowed_robot_ids_scoping_keeps_multi_node_unspecified_graph_on_requested_robot():
    from fireclaw_core.mission.mission_deliberation import (
        MissionDeliberationDecision,
        MissionDeliberationPolicy,
        MissionDeliberationRuntime,
    )
    from fireclaw_core.mission.mission_planner import MissionPlanningResult

    registry, snapshot, node = setup()
    second_node = replace(node, node_id="inspect", depends_on=("go",))
    proposal = MissionGraphProposal(
        intent="patrol",
        command=node.command,
        nodes=(node, second_node),
    )

    # Without allowed_robot_ids, two-robot load balancing assigns second_node to robot-b.
    unscoped = MissionGraphCompiler(registry).compile(
        proposal,
        state_snapshot=snapshot,
        mission_id="mission-1",
        plan_id="plan-unscoped",
    )
    assert [subtask.robot_id for subtask in unscoped.plan.subtasks] == ["robot-b", "robot-a"]

    # With allowed_robot_ids={"robot-a"}, all nodes stay pinned to robot-a even when node.robot_id is omitted.
    scoped = MissionGraphCompiler(registry).compile(
        proposal,
        state_snapshot=snapshot,
        mission_id="mission-1",
        plan_id="plan-scoped",
        allowed_robot_ids={"robot-a"},
    )
    assert [subtask.robot_id for subtask in scoped.plan.subtasks] == ["robot-a", "robot-a"]

    # Explicit out-of-scope robot_id fails cleanly with scope blocker diagnostic.
    with pytest.raises(MissionGraphCompilationError, match="robot_not_in_allowed_scope"):
        compile_node(
            registry,
            snapshot,
            replace(node, robot_id="robot-b"),
            allowed_robot_ids={"robot-a"},
        )

    # Deliberation runtime honors single-robot planner_context.available_robots automatically.
    class _SingleProposalPolicy(MissionDeliberationPolicy):
        def decide(self, request):
            return MissionDeliberationDecision.propose(
                MissionPlanningResult(
                    status="planned",
                    message="planned",
                    intent="patrol",
                    graph_proposal=proposal,
                )
            )

    runtime = MissionDeliberationRuntime(registry=registry, policy=_SingleProposalPolicy())
    robot_a_only = [entry for entry in registry.enabled_entries() if entry.robot_id == "robot-a"]
    deliberation = runtime.deliberate(
        mission_id="mission-1",
        command=node.command,
        state_snapshot=snapshot,
        planner_context=MissionPlannerContext(
            available_robots=robot_a_only,
            state_snapshot=snapshot.to_dict(),
        ),
    )
    assert deliberation.status == "proposed"
    assert deliberation.planning_result is not None
    assert deliberation.planning_result.plan is not None
    assert [s.robot_id for s in deliberation.planning_result.plan.subtasks] == ["robot-a", "robot-a"]
