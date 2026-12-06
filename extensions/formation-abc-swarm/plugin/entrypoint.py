"""Formation Plugin: one local physical participant, advisory Tools and Skill."""
from __future__ import annotations

import json
from pathlib import Path

from fireclaw_plugin_sdk import (GatewayServiceSpec, PhysicalToolSpec, TaskInputBindingSpec, ToolSpec,
                                TaskTypeSpec, TASK_TYPE_SERVICE_PREFIX, PlanValidatorSpec,
                                PLAN_VALIDATOR_SERVICE_PREFIX)
from fireclaw_plugin_sdk import stop_evidence_service_id
from .adapter import Binding, Ros1FormationBackend
from .planning import prepare, prepare_sequence, validate_plan
from .stop_evidence import FormationStopEvidence
from abc_formation_runtime.protocol import PROFILE_ID, input_schema


PLUGIN_ID = 'fireclaw.formation.abc-swarm'
BACKEND_SERVICE = PLUGIN_ID + '.backend'


def register(api):
    if api.mode != 'simulation' or not api.config.get('enabled', False):
        return
    local_id = api.config.get('local_robot_id')
    binding_file = Path(api.config.get('binding_file', 'config/gazebo_two_robot.json'))
    if not binding_file.is_absolute():
        binding_file = api.root_dir / binding_file
    raw_binding = json.loads(binding_file.read_text())
    if local_id is None and api.role == 'mission_agent':
        local_id = raw_binding['members'][0]['robot_id']
    binding = Binding(raw_binding, local_id, api.config.get('algorithm'))
    host = api.services.get('fireclaw.robot-observation.host')
    if host is not None and host.robot_id != local_id:
        raise ValueError('Formation local_robot_id must match the Gateway robot identity')
    schema = input_schema(binding)
    schema['properties']['robot_ids']['enum'] = [list(binding.robot_ids)]
    api.register_service(TASK_TYPE_SERVICE_PREFIX + 'formation', TaskTypeSpec(
        task_type='formation', allowed_capabilities=('formation',), success_tools=('execute_formation',),
        description='Two configured robots travel to one leader reference goal. For one goal use propose_joint_formation; for multiple ordered goals use propose_formation_sequence with every operation in order, never omit later goals. The plugin prepares both participant tasks for every stage. Each robot separately authorizes execute_formation; one participant cannot move alone.',
        timeout_seconds=180, recovery_policy='abort', risk_level='medium',
        reference_pose_parameter='reference_goal', parameters_schema=schema), data_only=True)
    api.register_service(PLAN_VALIDATOR_SERVICE_PREFIX + 'formation', PlanValidatorSpec(
        task_type='formation', handler=lambda plan: validate_plan(plan, binding)))
    api.register_tool(ToolSpec(name='propose_joint_formation',
        description='Prepare a single-goal formation plan preview for the configured leader and follower. For multiple ordered goals use propose_formation_sequence instead, because a proposal ends planning. Submit operation_id, robot_ids, profile_id and reference_goal once. The plugin creates both parallel participant tasks. This does not start a ROS node, authorize or execute motion.',
        input_schema=schema, handler=lambda arguments: prepare(arguments, binding),
        roles=('mission_agent',), modes=('simulation',), effect='read', result_kind='plan_proposal',
        max_execution_seconds=2))
    api.register_tool(ToolSpec(name='propose_formation_sequence',
        description='Prepare a complete plan for 2 to 8 successive formation goals. Include EVERY requested stage in operations, in order, with a distinct operation_id and the same ordered robot_ids/profile_id. Each operation has one reference_goal. The plugin creates both parallel participant tasks per stage and makes every next stage wait for BOTH preceding participants to succeed. Planning only; no ROS startup, authorization or movement.',
        input_schema=dict(type='object', additionalProperties=False, required=['operations'],
            properties=dict(operations=dict(type='array', minItems=2, maxItems=8, items=schema))),
        handler=lambda arguments: prepare_sequence(arguments, binding),
        roles=('mission_agent',), modes=('simulation',), effect='read', result_kind='plan_proposal',
        max_execution_seconds=2))
    backend = api.services.get(BACKEND_SERVICE)
    if backend is None:
        backend = Ros1FormationBackend(binding)
        api.register_service(BACKEND_SERVICE, backend)
        api.register_service(PLUGIN_ID + '.lifecycle', GatewayServiceSpec(start=lambda: None, stop=backend.close,
            on_robot_event=backend.on_robot_event))
    elif backend.binding.local_digest != binding.local_digest:
        raise ValueError('Formation backend binding does not match this Gateway')
    read_common = dict(roles=('mission_agent', 'robot_agent'), modes=('simulation',),
                       max_execution_seconds=10, metadata=dict(family='formation', result_authority='advisory'))
    assessment = json.loads(json.dumps(schema))
    assessment['required'].remove('operation_id')
    assessment['properties'].pop('operation_id')
    api.register_tool(ToolSpec(name='assess_formation',
        description='Check two-robot formation profile, validated scene and fresh pose/lidar feedback. An eligible result completes this check: propose_joint_formation for one goal, propose_formation_sequence for all ordered goals. runtime=not_started is normal for on-demand startup; do not poll for a running node before authorization. Advisory evidence only.',
        input_schema=assessment, handler=lambda arguments: backend.assess({'operation_id': 'assessment', **dict(arguments)}),
        **{**read_common, 'metadata': {**read_common['metadata'], 'planning_read_once': True}}))
    api.register_tool(ToolSpec(name='get_formation_status',
        description='Read this participant runtime and operation status; startup or acceptance is not task success.',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')), additionalProperties=False),
        handler=lambda arguments: backend.status(arguments.get('operation_id')), **read_common))
    if api.role != 'robot_agent' or api.services.get('adapter') != 'ros1':
        return
    api.register_service(stop_evidence_service_id(FormationStopEvidence.provider_id), FormationStopEvidence(backend))
    api.register_tool(ToolSpec(name='cancel_formation',
        description='Request cancellation of this robot participating in the specified shared operation. Query status for confirmed stop.',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')),
                          required=['operation_id'], additionalProperties=False),
        handler=lambda arguments: backend.cancel(arguments['operation_id']), effect='bounded_mutation',
        roles=('robot_agent',), modes=('simulation',), max_execution_seconds=5))
    api.register_physical_tool(PhysicalToolSpec(
        plugin_id=PLUGIN_ID, name='execute_formation', label='Participate in formation',
        description='Join one shared two-robot formation operation with local lidar APF avoidance and wait for its measured terminal result. Each robot separately authorizes the same operation and reference goal. Starts the independent runtime on demand. Validated simulation arena only; reactive avoidance does not guarantee a path.',
        input_schema=schema, output_schema=dict(type='object'), action='execute_formation',
        handler=backend.execute, input_builder=lambda values: binding.goal(values),
        domain='formation', safety_class='motion', risk_level='medium',
        # Legacy flag admits non-dry-run ROS execution, including Gazebo.
        # Registration above is restricted to simulation, and the runtime
        # independently requires a simulation clock and validated scene.
        dry_run_only=False, allow_real_robot=True, timeout_seconds=180,
        cancellation_ack_timeout_seconds=10, max_attempts=1, idempotent=False,
        required_sensors=('lidar',), preconditions=('robot_online', 'formation_scene_validated'),
        degraded_mode_policy='stop', task_type='formation',
        task_input_bindings=tuple(TaskInputBindingSpec(name, (('parameters', name),), required=True,
            coercion='object' if name == 'reference_goal' else 'identity')
            for name in ('operation_id', 'robot_ids', 'profile_id', 'reference_goal')),
        resource_locks=('robot_motion', 'local_navigation'),
        success_evidence=('formation_goal_reached',),
        operator_started_message=lambda inputs: '正在等待双方就绪并执行协同行进。',
        metadata=dict(kind='primitive', primitive_capability='formation', spatial_scope='validated_simulation_arena_2d',
                      supported_deployment_modes=['simulation'],
                      plugin_owned_physical_handler=True, shared_operation_requires_local_participation=True)))
