import copy
from types import SimpleNamespace

import pytest
from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.mission.completion_contract import CompletionContractCompiler
from fireclaw_core.mission.mission_deliberation import MissionDeliberationRuntime
from fireclaw_core.mission.mission_planner import MissionPlan, MissionPlannerContext, MissionSubtask
from fireclaw_core.mission.plan_artifact import validate_plan_2d, validate_plan_target_binding
from fireclaw_core.mission.task_graph import MissionTarget, task_graph_from_mission_plan
from fireclaw_core.planner.llm_planner import build_constrained_graph_proposal_tool
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.plugin.task_types import task_type_registry_from_host
from fireclaw_plugin_sdk import (TaskTypeSpec, TASK_TYPE_SERVICE_PREFIX,
                                PlanValidatorSpec, PLAN_VALIDATOR_SERVICE_PREFIX)


def host_with_type(name='sample_collective', trust='trusted', data_only=True, reference_pose_parameter=None,
                   parameters_schema=None, validator=None):
    host = FireClawPluginHost()
    spec = TaskTypeSpec(task_type=name, allowed_capabilities=('sample_collection',),
                        success_tools=('inspect_fixture',), description='Inspect one authorized batch.',
                        reference_pose_parameter=reference_pose_parameter, parameters_schema=parameters_schema)
    def register(api):
        api.register_service(TASK_TYPE_SERVICE_PREFIX + name, spec, data_only=data_only)
        if validator:
            api.register_service(PLAN_VALIDATOR_SERVICE_PREFIX + name, PlanValidatorSpec(name, validator))
    host.activate('example.batch', register, trust_level=trust)
    return host


def test_plugin_task_contract_reaches_schema_and_completion_compiler():
    registry = task_type_registry_from_host(host_with_type())
    tool = build_constrained_graph_proposal_tool(MissionPlannerContext(), task_type_registry=registry)
    node = tool['function']['parameters']['properties']['nodes']['items']['properties']
    assert 'sample_collective' in node['task_type']['enum']
    assert 'Inspect one authorized batch.' in node['task_type']['description']
    assert 'parameters' in node['target']['properties']
    completion = CompletionContractCompiler(registry).compile(task_type='sample_collective',
        capability_required='sample_collection', target=MissionTarget('map', parameters={'batch_id': 'one'}),
        completion_goal='Inspect the authorized batch')
    assert any(item.criteria.get('skill_name', {}).get('value') == ['inspect_fixture']
               for item in completion.success_evidence)


def test_task_catalog_preserves_semantics_but_marks_unavailable_fleet_capabilities():
    from dataclasses import replace
    from fireclaw_core.agent.robot_registry import RobotRegistryEntry

    registry = task_type_registry_from_host(host_with_type())
    navigator = RobotRegistryEntry('navigator', 'http://robot.test', capabilities=('navigation',))
    collector = RobotRegistryEntry('collector', 'http://other.test', capabilities=('sample_collection',))

    def projected(robots):
        tool = build_constrained_graph_proposal_tool(
            MissionPlannerContext(available_robots=robots), task_type_registry=registry)
        return tool['function']['parameters']['properties']['nodes']['items']['properties']

    only_navigation = projected((navigator, replace(collector, enabled=False)))
    assert {'navigation', 'fire_suppression', 'transport', 'sample_collective'} <= set(only_navigation['task_type']['enum'])
    assert only_navigation['capability_required']['enum'] == ['navigation']
    assert 'sample_collective (UNAVAILABLE' in only_navigation['task_type']['description']
    assert 'fire_suppression (UNAVAILABLE' in only_navigation['task_type']['description']
    both = projected((navigator, collector))
    assert both['task_type']['enum'] == only_navigation['task_type']['enum']
    assert 'sample_collective (available)' in both['task_type']['description']
    assert 'sample_collection' in both['task_type']['description']
    # A fleet projection must not delete plugin contracts from the registry.
    assert registry.require('sample_collective')
    assert 'fire_suppression' in registry.names()


def test_fleet_without_supported_task_types_keeps_read_and_escalation_tools():
    from fireclaw_core.agent.robot_registry import RobotRegistryEntry
    from fireclaw_core.planner.llm_planner import build_mission_deliberation_tools

    context = MissionPlannerContext(available_robots=(RobotRegistryEntry(
        'observer', 'http://robot.test', capabilities=('emergency_stop',)),))
    tools = build_mission_deliberation_tools(context)
    names = {tool['function']['name'] for tool in tools}
    assert {'inspect_mission_state', 'escalate'} <= names
    assert not {'propose_task_graph', 'propose_plan'} & names


def test_deliberation_uses_the_same_trusted_plugin_task_catalog():
    tools = SimpleNamespace(plugin_host=host_with_type())
    runtime = MissionDeliberationRuntime(registry=RobotRegistry([]),
                                        policy=SimpleNamespace(agent_tool_runtime=tools))
    assert runtime.graph_compiler.completion_contract_compiler.registry.require('sample_collective')


def test_plugin_cannot_replace_a_builtin_task_contract():
    with pytest.raises(ValueError, match='Duplicate task type'):
        task_type_registry_from_host(host_with_type('navigation'))


def test_task_type_requires_data_only_declaration():
    with pytest.raises(ValueError, match='data-only service'):
        task_type_registry_from_host(host_with_type(data_only=False))


def test_parameters_survive_legacy_plan_graph_and_storage_roundtrip():
    parameters = {'batch_id': 'one', 'members': ['a', 'b'], 'options': {'threshold': .2}}
    target = {'frame_id': 'map', 'parameters': copy.deepcopy(parameters)}
    plan = MissionPlan('inspect', 'Inspect batch', [MissionSubtask(robot_id='a', command='Inspect', floor=None,
        capability_required='sample_collection', target=target)])
    graph = task_graph_from_mission_plan(plan, mission_id='m', plan_id='p')
    encoded = graph.nodes[0].target.to_dict()
    assert encoded == target
    assert MissionTarget.from_dict(encoded).to_dict() == target
    parameters['members'].append('c')
    assert encoded['parameters']['members'] == ['a', 'b']


@pytest.mark.parametrize('parameters', [None, [], {'x': float('nan')}, {'x': float('inf')},
                                         {1: 'bad key'}, {'x': object()}, {'text': 'x' * 65537}])
def test_invalid_unbounded_or_non_json_parameters_are_rejected(parameters):
    with pytest.raises((ValueError, TypeError)):
        MissionTarget('map', parameters=parameters)


def test_declared_shared_reference_is_grounded_without_fabricating_participant_pose():
    from dataclasses import replace
    registry = task_type_registry_from_host(host_with_type(reference_pose_parameter='goal_pose',
        validator=lambda plan: [] if (len(plan['subtasks']) == 2
            and len({task['execution_group'] for task in plan['subtasks']}) == 1)
            else ['Batch requires two parallel nodes']))
    assert registry.require('sample_collective').to_dict()['reference_pose_parameter'] == 'goal_pose'
    target = {'frame_id': 'map', 'parameters': {'members': ['a', 'b'], 'goal_pose': {
        'frame_id': 'map', 'x': 2., 'y': 1., 'yaw': .3}}}
    plan = MissionPlan('inspect', 'Inspect together at (2, 1), yaw=0.3', [
        MissionSubtask(robot_id=identity, command='Inspect', floor=None, task_type='sample_collective',
            capability_required='sample_collection', target=copy.deepcopy(target)) for identity in ('a', 'b')])
    assert not validate_plan_2d(plan, task_type_registry=registry)
    assert not validate_plan_target_binding(plan, task_type_registry=registry)
    assert any('parallel nodes' in error for error in validate_plan_2d(
        replace(plan, subtasks=plan.subtasks[:1]), task_type_registry=registry))
    serial = replace(plan, subtasks=[plan.subtasks[0], replace(plan.subtasks[1], execution_group=1)])
    assert any('parallel nodes' in error for error in validate_plan_2d(serial, task_type_registry=registry))
    assert validate_plan_2d(plan)
    plan.subtasks[1].target['parameters']['goal_pose']['x'] = 9.
    assert validate_plan_target_binding(plan, task_type_registry=registry)
    plan.subtasks[1].target['pose'] = {'x': 2., 'y': 1., 'yaw': .3}
    plan.subtasks[1].target['parameters']['goal_pose']['frame_id'] = 'untrusted_frame'
    assert validate_plan_2d(plan, task_type_registry=registry)
    plan.subtasks[1].target['parameters'].clear()
    assert validate_plan_2d(plan, task_type_registry=registry)


@pytest.mark.parametrize('field', ['', 'nested.goal', 'x/y', 1, [], 'a' * 65])
def test_pose_reference_declaration_rejects_invalid_field_names(field):
    with pytest.raises(ValueError, match='top-level parameters field'):
        host_with_type(reference_pose_parameter=field)


def test_plugin_parameter_schema_reaches_model_and_rejects_misspelled_keys():
    from fireclaw_core.mission.completion_contract import CompletionContractError
    schema = {'type': 'object', 'properties': {'batch_id': {'type': 'string'}},
              'required': ['batch_id'], 'additionalProperties': False}
    registry = task_type_registry_from_host(host_with_type(parameters_schema=schema))
    schema['required'].clear()
    assert registry.require('sample_collective').parameters_schema['required'] == ['batch_id']
    tool = build_constrained_graph_proposal_tool(MissionPlannerContext(), task_type_registry=registry)
    description = tool['function']['parameters']['properties']['nodes']['items']['properties']['target']['properties']['parameters']['description']
    assert 'batch_id' in description
    compiler = CompletionContractCompiler(registry)
    compiler.compile(task_type='sample_collective', capability_required='sample_collection',
        target=MissionTarget('map', parameters={'batch_id': 'authorized'}), completion_goal='Inspect batch')
    with pytest.raises(CompletionContractError, match='batch_id'):
        compiler.compile(task_type='sample_collective', capability_required='sample_collection',
            target=MissionTarget('map', parameters={'batch_ids': 'typo'}), completion_goal='Inspect batch')


@pytest.mark.parametrize('schema', [{'type': 'array'}, {'type': 'object', 'x': float('nan')},
                                   {'type': 'object', 'description': 'x' * 65537}])
def test_plugin_parameter_schema_must_be_bounded_json_object(schema):
    with pytest.raises(ValueError, match='schema'):
        host_with_type(parameters_schema=schema)


@pytest.fixture
def assigned_compilation():
    from fireclaw_core.agent.robot_registry import RobotRegistryEntry
    from fireclaw_core.mission.graph_proposal import MissionGraphCompiler, MissionGraphProposalNode
    from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
    catalog = task_type_registry_from_host(host_with_type(reference_pose_parameter='goal_pose',
        parameters_schema={'type': 'object'}))
    registry = RobotRegistry([RobotRegistryEntry(robot_id=identity, base_url='http://robot.test',
        capabilities=('sample_collection', 'navigate') if identity != 'outsider' else ('sample_collection',))
        for identity in ('a', 'b', 'outsider')])
    presence = {identity: {'online': True, 'state': {
        'robot_state': {'battery_percent': 100 if identity == 'outsider' else 70},
        'task_capacity': {'available_execution_slots': 1, 'active_execution_tasks': 0,
                          'max_active_execution_tasks': 1}, 'emergency_stop': {'active': False}}}
        for identity in ('a', 'b', 'outsider')}
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='joint-test', presence=presence)
    node = MissionGraphProposalNode(node_id='collect_batch', task_type='sample_collective', command='Collect',
        capability_required='sample_collection', completion_goal='Batch complete', execution_mode='parallel',
        target=MissionTarget('map', parameters={'members': ['a', 'b'], 'goal_pose': {
            'frame_id': 'map', 'x': .2, 'y': -.5, 'yaw': 0.}}))
    return MissionGraphCompiler(registry, task_type_registry=catalog), registry, snapshot, presence, node


def test_plugin_prepared_nodes_preserve_assignments_dependencies_and_host_contracts(assigned_compilation):
    from dataclasses import replace
    from fireclaw_core.mission.graph_proposal import MissionGraphProposal
    compiler, registry, snapshot, _, operation = assigned_compilation
    before = replace(operation, node_id='before', task_type='navigation', capability_required='navigate',
        target=MissionTarget('map', pose={'x': 0., 'y': 0.}), execution_mode='sequential')
    next_before = replace(before, node_id='next_before', depends_on=('before',))
    members = tuple(replace(operation, node_id='collect_' + identity, depends_on=('next_before',))
                    for identity in ('a', 'b'))
    after = replace(before, node_id='after', depends_on=('collect_a', 'collect_b'))
    proposal = MissionGraphProposal('transport', 'Work together', (before, next_before, *members, after))
    assignments = {'collect_a': 'a', 'collect_b': 'b'}
    result = compiler.compile(proposal, state_snapshot=snapshot, mission_id='joint-test', plan_id='plan-1',
                              robot_assignments=assignments)
    assert result.proposal is proposal and len(result.task_graph.nodes) == 5
    first, second, member_a, member_b, successor = result.task_graph.nodes
    assert (member_a.robot_id, member_b.robot_id) == ('a', 'b')
    assert second.node_id in member_a.depends_on and second.node_id in member_b.depends_on
    assert set(successor.depends_on) == {member_a.node_id, member_b.node_id}
    assert result.plan.subtasks[2].execution_group == result.plan.subtasks[3].execution_group
    assert member_a.target.parameters == member_b.target.parameters == operation.target.parameters
    assert member_a.exclusive_resources == ('robot:a',) and member_b.exclusive_resources == ('robot:b',)
    assert all(node.preconditions and node.success_evidence for node in (member_a, member_b))
    assert not validate_plan_2d(result.plan, task_type_registry=compiler.completion_contract_compiler.registry)
    again = compiler.compile(proposal, state_snapshot=snapshot, mission_id='joint-test', plan_id='plan-2',
                             robot_assignments=assignments)
    assert [node.node_id for node in again.task_graph.nodes] == [node.node_id for node in result.task_graph.nodes]


@pytest.mark.parametrize('unavailable', ['offline', 'emergency_stop', 'no_capacity'])
def test_explicit_assignment_rejects_unavailable_robot_without_substitution(assigned_compilation, unavailable):
    from fireclaw_core.mission.graph_proposal import MissionGraphCompilationError, MissionGraphProposal
    from fireclaw_core.mission.mission_state import MissionStateSnapshotBuilder
    compiler, registry, _, presence, operation = assigned_compilation
    if unavailable == 'offline':
        presence['b']['online'] = False
    elif unavailable == 'emergency_stop':
        presence['b']['state']['emergency_stop']['active'] = True
    else:
        presence['b']['state']['task_capacity']['available_execution_slots'] = 0
        presence['b']['state']['task_capacity']['active_execution_tasks'] = 1
    snapshot = MissionStateSnapshotBuilder(registry=registry).build(mission_id='joint-test', presence=presence)
    with pytest.raises(MissionGraphCompilationError, match="Requested robot: 'b'"):
        compiler.compile(MissionGraphProposal('transport', 'Work together', (operation,)),
            state_snapshot=snapshot, mission_id='joint-test', plan_id='plan-1',
            robot_assignments={operation.node_id: 'b'})


def test_generic_compiler_does_not_expand_tasks_or_interpret_plugin_parameters(assigned_compilation):
    from dataclasses import replace
    from fireclaw_core.mission.graph_proposal import MissionGraphProposal
    compiler, _, snapshot, _, operation = assigned_compilation
    result = compiler.compile(MissionGraphProposal('transport', 'Work together', (operation,)),
        state_snapshot=snapshot, mission_id='joint-test', plan_id='plan-1')
    assert len(result.task_graph.nodes) == 1
    assert result.task_graph.nodes[0].robot_id == 'outsider'
    assert not validate_plan_2d(result.plan, task_type_registry=compiler.completion_contract_compiler.registry)


@pytest.mark.parametrize('output', [None, True, ['x' * 1001], ['']])
def test_invalid_plugin_validator_result_fails_closed(output):
    registry = task_type_registry_from_host(host_with_type(validator=lambda plan: output))
    assert registry.validate_plan({'subtasks': [{'task_type': 'sample_collective'}]})


def test_plugin_validator_receives_detached_plan_and_preserves_own_constraints():
    def validate(payload):
        payload['subtasks'][0]['target']['parameters']['batch_id'] = 'changed'
        return ['Batch is not ready']
    registry = task_type_registry_from_host(host_with_type(validator=validate))
    payload = {'subtasks': [{'task_type': 'sample_collective', 'target': {'parameters': {'batch_id': 'one'}}}]}
    assert registry.validate_plan(payload) == ['Batch is not ready']
    assert payload['subtasks'][0]['target']['parameters']['batch_id'] == 'one'
    assert not registry.validate_plan({'subtasks': [{'task_type': 'navigation'}]})


def test_plugin_cannot_validate_a_task_owned_by_another_plugin():
    host = host_with_type()
    host.activate('example.stranger', lambda api: api.register_service(
        PLAN_VALIDATOR_SERVICE_PREFIX + 'sample_collective', PlanValidatorSpec('sample_collective', lambda plan: [])),
        trust_level='trusted')
    with pytest.raises(ValueError, match='trusted owner'):
        task_type_registry_from_host(host)
