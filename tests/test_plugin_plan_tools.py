"""Plugin-defined planning Tools use ordinary policy and graph validation."""
from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits, MissionDeliberationRuntime
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.tool_plan import planning_result_from_tool
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_plugin_sdk import TaskTypeSpec, TASK_TYPE_SERVICE_PREFIX, ToolSpec


def candidate():
    return {'intent': 'laboratory_batch', 'nodes': [{
        'node_id': 'check_batch', 'robot_id': 'lab_robot', 'task_type': 'batch_check',
        'capability_required': 'batch_check', 'command': 'Inspect authorized batch',
        'completion_goal': 'Record the batch inspection', 'target': {
            'frame_id': 'map', 'parameters': {'batch_id': 'sample'}},
        'depends_on': [], 'execution_mode': 'parallel'}]}


@pytest.mark.parametrize('unavailable', [None, 'emergency_stop', 'offline'])
def test_arbitrary_plugin_plan_tool_completes_in_one_turn_and_preserves_state_gates(tmp_path, unavailable):
    host = FireClawPluginHost()
    def register(api):
        api.register_service(TASK_TYPE_SERVICE_PREFIX + 'batch_check', TaskTypeSpec(
            'batch_check', ('batch_check',), ('inspect_batch',), 'Inspect one batch'), data_only=True)
        api.register_tool(ToolSpec('prepare_laboratory_batch', 'Prepare a batch inspection',
            {'type': 'object', 'properties': {}, 'additionalProperties': False},
            lambda arguments: candidate(), roles=('mission_agent',), effect='read', result_kind='plan_proposal'))
    host.activate('laboratory.fixture', register, trust_level='trusted')
    profile = deployment_profile_from_config({'id': 'lab', 'mode': 'simulation'}, role='mission_agent',
        default_workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,))
    tools = AgentToolRuntime(plugin_host=host, profile=profile)
    registry = RobotRegistry([RobotRegistryEntry(robot_id=name, base_url='http://robot.test', capabilities=('batch_check',))
                              for name in ('lab_robot', 'available_spare')])
    presence = {name: {'online': not (name == 'lab_robot' and unavailable == 'offline'), 'state': {
        'robot_state': {'battery_percent': 90}, 'task_capacity': {'available_execution_slots': 1},
        'emergency_stop': {'active': name == 'lab_robot' and unavailable == 'emergency_stop'}}}
        for name in ('lab_robot', 'available_spare')}
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='batch', presence=presence)
    provider = MagicMock()
    provider.chat_completion.return_value = ChatCompletion(content=None, tool_calls=[
        ToolCall(id='prep', name='prepare_laboratory_batch', arguments={})],
        usage=TokenUsage(100, 20, 120), model='fixture', finish_reason='tool_calls')
    planner = LLMMissionPlanner(provider=provider, model_id='fixture', plugin_host=host, agent_tool_runtime=tools)
    runtime = MissionDeliberationRuntime(registry=registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=1))
    result = runtime.deliberate(mission_id='batch', command='Inspect the authorized batch', state_snapshot=snapshot,
        planner_context=MissionPlannerContext(state_snapshot=snapshot.to_dict(), available_robots=registry.enabled_entries()))
    assert provider.chat_completion.call_count == 1
    names = [tool['function']['name'] for tool in provider.chat_completion.call_args.kwargs['tools']]
    assert 'prepare_laboratory_batch' in names and 'propose_plan' in names
    assert len(result.attempts) == 1
    assert result.attempts[0].tool_name == 'prepare_laboratory_batch'
    assert next(item for item in result.observations if item.kind.startswith('agent_tool:')).authoritative is False
    if unavailable:
        assert result.status == 'blocked'
        assert any('lab_robot' in message for message in result.validation_errors)
    else:
        assert result.status == 'proposed', result.validation_errors
        assert result.task_graph.nodes[0].robot_id == 'lab_robot'
        assert result.task_graph.nodes[0].exclusive_resources == ('robot:lab_robot',)
        assert result.task_graph.nodes[0].success_evidence
        assert result.planning_result.plan.command == 'Inspect the authorized batch'


@pytest.mark.parametrize('mutation', [
    lambda value: value.update(authorize=True),
    lambda value: value['nodes'][0].update(approval='granted'),
    lambda value: value['nodes'][0].pop('robot_id'),
    lambda value: value['nodes'].append(deepcopy(value['nodes'][0])),
    lambda value: value['nodes'][0].update(depends_on=['check_batch']),
    lambda value: value.update(knowledge_refs=['invented-source']),
])
def test_plan_tool_output_is_untrusted_bounded_semantic_data(mutation):
    value = candidate()
    mutation(value)
    with pytest.raises(ValueError):
        planning_result_from_tool(value, command='Current command')


@pytest.mark.parametrize('settings', [{'effect': 'bounded_mutation'}, {'roles': ('robot_agent',)},
                                     {'roles': ('mission_agent', 'robot_agent')}])
def test_plan_tool_declaration_cannot_authorize_physical_execution(settings):
    values = dict(name='prepare_batch', description='Prepare a plan', input_schema={'type': 'object'},
                  handler=lambda arguments: candidate(), roles=('mission_agent',), result_kind='plan_proposal')
    values.update(settings)
    with pytest.raises(ValueError, match='Mission-only'):
        ToolSpec(**values)
