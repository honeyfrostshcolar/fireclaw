"""Translate the stable plan_proposal Tool result into an untrusted candidate.

No tool/capability names or coordination policies belong here. Normal graph
compilation, current-state gates and operator authorization still follow.
"""
from copy import deepcopy
from typing import Any

from .graph_proposal import MissionGraphProposal, MissionGraphProposalValidator
from .mission_planner import MissionPlanningResult


def planning_result_from_tool(output: Any, *, command: str, known_knowledge_ids=()) -> MissionPlanningResult:
    if not isinstance(output, dict) or set(output) - {'intent', 'nodes', 'knowledge_refs'}:
        raise ValueError('Plan proposal Tool must return intent, nodes and optional knowledge_refs')
    raw_nodes = output.get('nodes')
    if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= 32:
        raise ValueError('Plan proposal Tool must return 1 to 32 nodes')
    payload, assignments = deepcopy(output), {}
    allowed = {'node_id', 'robot_id', 'task_type', 'command', 'target', 'capability_required',
               'completion_goal', 'depends_on', 'execution_mode', 'belief_assumptions'}
    for node in payload['nodes']:
        if not isinstance(node, dict) or set(node) - allowed:
            raise ValueError('Plan proposal Tool returned unsupported node fields')
        robot_id = node.pop('robot_id', None)
        node_id = node.get('node_id')
        if not isinstance(robot_id, str) or not robot_id.strip() or not isinstance(node_id, str):
            raise ValueError('Prepared nodes require explicit node_id and robot_id')
        assignments[node_id] = robot_id
    proposal = MissionGraphProposal.from_dict(payload, command=command)
    errors = MissionGraphProposalValidator().validate(proposal)
    if set(proposal.knowledge_refs) - set(known_knowledge_ids):
        errors.append('Plan proposal references unavailable external knowledge')
    if any(set(item.knowledge_refs) - set(proposal.knowledge_refs)
           for node in proposal.nodes for item in node.belief_assumptions):
        errors.append('Plan assumptions cite knowledge absent from proposal knowledge_refs')
    if errors:
        raise ValueError('; '.join(errors))
    return MissionPlanningResult(status='planned', message='Plugin prepared a candidate plan for host validation.',
        intent=proposal.intent, graph_proposal=proposal, robot_assignments=assignments)
