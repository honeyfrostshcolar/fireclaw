"""Natural-language planning contract; no ROS startup, network or actuation."""
import copy
import json
from unittest.mock import MagicMock

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits, MissionDeliberationRuntime
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
from fireclaw_core.mission.plan_artifact import validate_plan_2d, validate_plan_target_binding
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from formation_fixture import ROOT, binding, goal
import formation_test_plugin as PLUGIN


@pytest.mark.parametrize('bad_parameters', [None, {}, 'renamed_members', 'reversed_members', 'extra_intent', 'two_nodes'])
def test_typed_formation_proposal_compiles_and_repairs_parameter_errors(tmp_path, bad_parameters):
    host = FireClawPluginHost()
    report = load_fireclaw_extensions(host, (ROOT,), mode='simulation', role='mission_agent',
        plugin_configs={'fireclaw.formation.abc-swarm': {
            'enabled': True, 'local_robot_id': 'gazebo_turtlebot3'}},
        services={'adapter': 'ros1'}, strict=True)
    assert report.ok
    profile = deployment_profile_from_config({'id': 'formation-planning-test', 'mode': 'simulation'},
        role='mission_agent', default_workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,))
    tools = AgentToolRuntime(plugin_host=host, profile=profile)
    identities = ('gazebo_turtlebot3', 'gazebo_turtlebot3_2')
    roster = (*identities, 'observer')
    registry = RobotRegistry([RobotRegistryEntry(robot_id=identity, base_url='http://robot.test',
        capabilities=('formation', 'navigation')) for identity in roster])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='formation-planning',
        presence={identity: {'online': True, 'state': {'robot_state': {'battery_percent': 100 if identity == 'observer' else 90},
            'task_capacity': {'available_execution_slots': 1}, 'emergency_stop': {'active': False}}}
            for identity in roster})
    parameters = {'operation_id': 'formation-planning', 'robot_ids': list(identities),
        'profile_id': 'column_0_6m', 'reference_goal': {'frame_id': 'map', 'x': .2, 'y': -.5, 'yaw': 0.}}
    command = ('让 gazebo_turtlebot3 作为领航，gazebo_turtlebot3_2 作为跟随，'
               '使用 column_0_6m 编队前往 map 坐标 (0.2, -0.5)，目标朝向为 0。')
    responses = []
    if bad_parameters is not None:
        invalid = copy.deepcopy(parameters)
        if bad_parameters == 'renamed_members':
            invalid['ordered_robot_ids'] = invalid.pop('robot_ids')
        elif bad_parameters == 'reversed_members':
            invalid['robot_ids'].reverse()
        elif bad_parameters == 'extra_intent':
            invalid['intent'] = 'formation'
        elif bad_parameters == 'two_nodes':
            invalid['nodes'] = [{}, {}]
        else:
            invalid = bad_parameters
        responses.append(invalid)
    responses.append(copy.deepcopy(parameters))
    provider = MagicMock()
    provider.chat_completion.side_effect = [ChatCompletion(content=None,
        tool_calls=[ToolCall(id='proposal-' + str(index), name='propose_joint_formation', arguments=value)],
        usage=TokenUsage(100, 50, 150), model='test-model', finish_reason='tool_calls')
        for index, value in enumerate(responses)]
    planner = LLMMissionPlanner(provider=provider, model_id='test-model',
        plugin_host=host, agent_tool_runtime=tools, max_output_tokens=1024)
    runtime = MissionDeliberationRuntime(registry=registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=len(responses)))
    context = MissionPlannerContext(available_robots=registry.enabled_entries(),
        state_snapshot=snapshot.to_dict(), conversation_history=[{'content': {'role': 'assistant',
            'message': 'A previous navigation mission completed at (1.48, 1.58).'}}],
        historical_execution=[{'mission_id': 'previous-navigation', 'status': 'completed'}])
    result = runtime.deliberate(mission_id='formation-planning', command=command,
        state_snapshot=snapshot, planner_context=context,
        proposal_validators=(
            lambda plan: validate_plan_2d(plan, task_type_registry=planner.task_type_registry),
            lambda plan: validate_plan_target_binding(plan, task_type_registry=planner.task_type_registry)))
    assert result.status == 'proposed', (result.message, result.validation_errors)
    assert len(result.planning_result.graph_proposal.nodes) == 2
    assert result.planning_result.intent == 'formation'
    catalog = provider.chat_completion.call_args_list[-1].kwargs['tools']
    assert 'propose_plan' in [tool['function']['name'] for tool in catalog]
    schema = next(tool['function']['parameters'] for tool in catalog
                  if tool['function']['name'] == 'propose_joint_formation')
    assert set(schema['properties']) == set(parameters)
    assert schema['properties']['robot_ids']['enum'] == [list(identities)]
    assert len(result.task_graph.nodes) == 2
    assert {node.robot_id for node in result.task_graph.nodes} == set(identities)
    assert all(not node.depends_on for node in result.task_graph.nodes)
    for node in result.task_graph.nodes:
        assert node.task_type == 'formation' and node.target.pose is None
        assert node.target.parameters == parameters
    assert all(subtask.execution_group == 0 for subtask in result.planning_result.plan.subtasks)
    subtasks = result.planning_result.plan.subtasks
    assert '作为领航' in subtasks[0].command
    assert 'gazebo_turtlebot3_2' in subtasks[0].command
    assert '跟随领航 gazebo_turtlebot3' in subtasks[1].command
    assert all('map 坐标 (0.2, -0.5)' in task.command and '目标朝向 0.0 rad' in task.command
               and 'column_0_6m' in task.command for task in subtasks)
    if bad_parameters is not None:
        assert result.attempts[0].outcome == 'rejected'
        detail = ('robot_ids' if bad_parameters in ('renamed_members', 'reversed_members')
                  else 'intent' if bad_parameters == 'extra_intent' else 'nodes' if bad_parameters == 'two_nodes'
                  else 'operation_id')
        assert any(detail in error for error in result.attempts[0].validation_errors)
        last_payload = json.loads(provider.chat_completion.call_args_list[-1].kwargs['messages'][-1]['content'])
        assert last_payload['operator_command'] == command
        assert any(detail in error for error in
            last_payload['planning_context']['authoritative']['validation_errors'])
    plan = result.planning_result.plan
    assert validate_plan_2d(plan)  # An unregistered parameter field cannot bypass the 2D gate.
    changed = copy.deepcopy(plan)
    changed.subtasks[0].target['parameters']['reference_goal']['x'] = 2.
    assert validate_plan_target_binding(changed, task_type_registry=planner.task_type_registry)
    changed.subtasks[0].target['pose'] = {'x': .2, 'y': -.5, 'yaw': 0.}
    changed.subtasks[0].target['parameters']['reference_goal']['frame_id'] = 'other'
    assert validate_plan_2d(changed, task_type_registry=planner.task_type_registry)
    backend = host.get('service', 'fireclaw.formation.abc-swarm.backend').value
    assert backend.process is None and backend.ros is None


@pytest.mark.parametrize('count,size', [(2, 2), (3, 2), (8, 2), (3, 3)])
def test_sequence_proposal_compiles_all_participants_and_full_success_barriers(tmp_path, count, size):
    host = FireClawPluginHost()
    config = {'enabled': True}
    if size == 3:
        config['binding_file'] = 'config/gazebo_fleet.json'
    loaded = load_fireclaw_extensions(host, (ROOT,), mode='simulation', role='mission_agent',
        plugin_configs={'fireclaw.formation.abc-swarm': config}, strict=True)
    assert loaded.ok
    profile = deployment_profile_from_config({'id': 'sequence-test', 'mode': 'simulation'},
        role='mission_agent', default_workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,))
    tools = AgentToolRuntime(plugin_host=host, profile=profile)
    identities = host.get('service', 'fireclaw.formation.abc-swarm.backend').value.binding.robot_ids
    assert len(identities) == size
    registry = RobotRegistry([RobotRegistryEntry(robot_id=r, base_url='http://robot.test', capabilities=('formation',)) for r in identities])
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='sequence-test',
        presence={r: {'online': True, 'state': {'robot_state': {'battery_percent': 90},
            'task_capacity': {'available_execution_slots': 1}, 'emergency_stop': {'active': False}}} for r in identities})
    operations = []
    for i in range(count):
        parameters = goal()
        parameters['robot_ids'] = list(identities)
        parameters['operation_id'] = 'sequence-' + str(i)
        parameters['reference_goal']['x'] = -1.0 + i * .2
        operations.append(parameters)
    before = copy.deepcopy(operations)
    provider = MagicMock()
    provider.chat_completion.return_value = ChatCompletion(content=None,
        tool_calls=[ToolCall(id='sequence', name='propose_formation_sequence', arguments={'operations': operations})],
        usage=TokenUsage(100, 50, 150), model='test-model', finish_reason='tool_calls')
    planner = LLMMissionPlanner(provider=provider, model_id='test-model', plugin_host=host,
        agent_tool_runtime=tools, max_output_tokens=1024)
    runtime = MissionDeliberationRuntime(registry=registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=1))
    coordinates = '、'.join(f"map({p['reference_goal']['x']}, {p['reference_goal']['y']})" for p in operations)
    command = f'让 {identities[0]} 领航、{"、".join(identities[1:])} 跟随，保持 column_0_6m，按顺序编队到 {coordinates}，所有目标朝向为 0.3 rad。'
    result = runtime.deliberate(mission_id='sequence-test', command=command,
        state_snapshot=snapshot, planner_context=MissionPlannerContext(available_robots=registry.enabled_entries(), state_snapshot=snapshot.to_dict()),
        proposal_validators=(lambda p: validate_plan_2d(p, task_type_registry=planner.task_type_registry),
            lambda p: validate_plan_target_binding(p, task_type_registry=planner.task_type_registry)))
    assert result.status == 'proposed', (result.message, result.validation_errors)
    assert operations == before
    nodes = result.planning_result.graph_proposal.nodes
    assert len(nodes) == count * size
    assert len({node.node_id for node in nodes}) == count * size
    for stage in range(count):
        team = nodes[stage * size:(stage+1) * size]
        previous = {n.node_id for n in nodes[(stage-1)*size:stage*size]} if stage else set()
        expected = before[stage].copy()
        if size == 3:
            expected['sequence'] = dict(id='sequence-0', index=stage, count=count)
        assert all(set(n.depends_on) == previous for n in team)
        assert all(n.target.parameters == expected for n in team)
        subtasks = [t for t in result.planning_result.plan.subtasks if t.execution_group == stage]
        assert len(subtasks) == size
        assert {task.robot_id for task in subtasks} == set(identities)
        assert all(t.target['parameters'] == expected for t in subtasks)
    backend = host.get('service', 'fireclaw.formation.abc-swarm.backend').value
    assert backend.ros is None and backend.process is None


@pytest.mark.parametrize('mutation', ['empty', 'single', 'too_many', 'duplicate_id', 'wrong_roles', 'wrong_goal', 'extra_key'])
def test_sequence_rejects_ambiguous_or_invalid_operation_lists(mutation):
    first, second = goal(), goal()
    second['operation_id'] += '-next'
    second['reference_goal']['x'] += .3
    arguments = {'operations': [first, second]}
    if mutation == 'empty':
        arguments['operations'] = []
    elif mutation == 'single':
        arguments['operations'] = [first]
    elif mutation == 'too_many':
        arguments['operations'] = [first] * 9
    elif mutation == 'duplicate_id':
        second['operation_id'] = first['operation_id']
    elif mutation == 'wrong_roles':
        second['robot_ids'].reverse()
    elif mutation == 'wrong_goal':
        second['reference_goal']['x'] = 100
    else:
        arguments['intent'] = 'formation'
    with pytest.raises(ValueError):
        PLUGIN.prepare_sequence(arguments, binding())


def test_plugin_validator_blocks_operation_reuse_and_concurrent_same_pair():
    from formation_test_plugin.planning import validate_plan
    first, second = goal(), goal()
    second['reference_goal']['x'] += .2
    def tasks(parameters, group):
        return [{'robot_id': r, 'task_type': 'formation', 'execution_group': group,
            'target': {'parameters': copy.deepcopy(parameters)}} for r in binding().robot_ids]
    assert any('distinct operation_id' in e for e in validate_plan({'subtasks': tasks(first, 0) + tasks(second, 1)}, binding()))
    second['operation_id'] += '-next'
    assert any('sequential execution groups' in e for e in validate_plan({'subtasks': tasks(first, 0) + tasks(second, 0)}, binding()))
    assert not validate_plan({'subtasks': tasks(first, 0) + tasks(second, 1)}, binding())


@pytest.mark.parametrize('unavailable', [None, 'offline', 'stale', 'stopped', 'busy', 'unsupported'])
def test_mission_agent_can_lead_with_third_robot_and_repair_unavailable_members(tmp_path, unavailable):
    """Exercise the real planner, schema, validator and host admission with simulated model replies."""
    from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
    from fireclaw_core.provider.model_catalog import ModelDescriptor

    host = FireClawPluginHost()
    loaded = load_fireclaw_extensions(host, (ROOT,), mode='simulation', role='mission_agent',
        plugin_configs={PLUGIN.PLUGIN_ID: dict(enabled=True, binding_file='config/gazebo_fleet.json')}, strict=True)
    assert loaded.ok
    profile = deployment_profile_from_config({'id': 'fleet-test', 'mode': 'simulation'},
        role='mission_agent', default_workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,))
    tools = AgentToolRuntime(plugin_host=host, profile=profile)
    backend = host.get('service', PLUGIN.BACKEND_SERVICE).value
    ids = backend.binding.robot_ids
    registry = RobotRegistry([RobotRegistryEntry(robot_id=r, base_url='http://robot.test',
        capabilities=('navigation',) if i == 0 and unavailable == 'unsupported' else ('formation',))
        for i, r in enumerate(ids)])
    presence = {r: {'online': True, 'state': {'robot_state': {'battery_percent': 90},
                'task_capacity': {'active_execution_tasks': 0, 'max_active_execution_tasks': 1,
                                  'available_execution_slots': 1}, 'emergency_stop': {'active': False}}}
                for r in ids}
    first = presence[ids[0]]
    if unavailable == 'offline':
        first['online'] = False
    elif unavailable == 'stale':
        first['stale'] = True
    elif unavailable == 'stopped':
        first['state']['emergency_stop']['active'] = True
    elif unavailable == 'busy':
        first['state']['task_capacity'].update(active_execution_tasks=1, available_execution_slots=0)
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='fleet', presence=presence)
    full = list(reversed(ids))
    team = full[:2] if unavailable else full
    provider = MagicMock()
    def propose(roster):
        parameters = dict(goal(x=.2, y=-.5, yaw=0.), robot_ids=roster)
        return ChatCompletion(content=None, tool_calls=[ToolCall(id='choose-' + str(len(roster)),
            name='propose_joint_formation', arguments=parameters)], usage=TokenUsage(0, 0, 0),
            model='fixture', finish_reason='tool_calls')
    provider.chat_completion.side_effect = [propose(full), propose(team)]
    manager = ModelAwareContextManager(runtime=None, task='mission_planning',
        model_descriptor=ModelDescriptor(id='fixture', name='fixture', provider='offline',
            context_window=32768, max_tokens=4096, supports_tools=True),
        policy=ContextManagementPolicy(output_reserve_tokens=1024))
    planner = LLMMissionPlanner(provider=provider, model_id='fixture', context_manager=manager,
        plugin_host=host, agent_tool_runtime=tools, max_output_tokens=1024)
    runtime = MissionDeliberationRuntime(registry=registry, policy=planner,
        limits=MissionDeliberationLimits(max_iterations=3))
    result = runtime.deliberate(mission_id='fleet',
        command='请自主决定用哪几辆车编队前往 map 坐标 (0.2, -0.5)，目标朝向 0。',
        state_snapshot=snapshot, planner_context=MissionPlannerContext(available_robots=registry.enabled_entries(),
            state_snapshot=snapshot.to_dict()))
    assert result.status == 'proposed', (result.message, result.validation_errors)
    functions = {item['function']['name']: item['function'] for item in
                 provider.chat_completion.call_args_list[0].kwargs['tools']}
    assert 'list_formation_candidates' in functions
    schema = functions['propose_joint_formation']['parameters']['properties']['robot_ids']
    assert 'enum' not in schema and schema['items']['enum'] == list(ids)
    if unavailable:
        assert result.attempts[0].outcome == 'rejected'
        assert ids[0] in str(result.attempts[0].validation_errors)
    assert provider.chat_completion.call_count == (2 if unavailable else 1)
    subtasks = result.planning_result.plan.subtasks
    assert len(subtasks) == len(team)
    assert {task.robot_id for task in subtasks} == set(team)
    assert all(task.target['parameters']['robot_ids'] == team and task.execution_group == 0 for task in subtasks)
    assert backend.process is None and backend.ros is None
