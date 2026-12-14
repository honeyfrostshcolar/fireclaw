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
    # Authority and placement are shared by all participants. A local
    # preference must never silently disagree with the ROS binding.
    coordinator = api.config.get('coordinator') or {}
    shared = dict(raw_binding.get('coordinator') or {})
    for key in ('placement', 'leader_switch_authority'):
        if key in coordinator:
            if key in shared and shared[key] != coordinator[key]:
                raise ValueError('Conflicting coordinator.' + key + ' in formation binding')
            shared[key] = coordinator[key]
    if shared:
        raw_binding['coordinator'] = shared
    if local_id is None and api.role == 'mission_agent':
        local_id = raw_binding['members'][0]['robot_id']
    binding = Binding(raw_binding, local_id, api.config.get('algorithm'))
    host = api.services.get('fireclaw.robot-observation.host')
    if host is not None and host.robot_id != local_id:
        raise ValueError('Formation local_robot_id must match the Gateway robot identity')
    schema = input_schema(binding)
    execution_schema = input_schema(binding, execution=True)
    api.register_service(TASK_TYPE_SERVICE_PREFIX + 'formation', TaskTypeSpec(
        task_type='formation', allowed_capabilities=('formation',), success_tools=('execute_formation',),
        description='Choose team size and identities for this task from eligible candidates. Honor explicit operator constraints. Use list_formation_candidates and the mission snapshot, then assess_formation. For one goal use propose_joint_formation, for ordered goals use propose_formation_sequence. Each selected robot separately authorizes its participation.',
        timeout_seconds=180, recovery_policy='abort', risk_level='medium',
        reference_pose_parameter='reference_goal', parameters_schema=execution_schema), data_only=True)
    api.register_service(PLAN_VALIDATOR_SERVICE_PREFIX + 'formation', PlanValidatorSpec(
        task_type='formation', handler=lambda plan: validate_plan(plan, binding)))
    api.register_tool(ToolSpec(name='propose_joint_formation',
        description='Preview one formation goal. Unless specified, choose how many and which eligible robots the task needs, considering space, proximity and reserve capacity. Select at least two, without defaulting to the entire fleet. Submit only their ordered robot_ids, operation_id, profile_id and reference_goal. Creates one parallel task per selected robot. Ends planning without motion. For multiple goals use propose_formation_sequence.',
        input_schema=schema, handler=lambda arguments: prepare(arguments, binding),
        roles=('mission_agent',), modes=('simulation',), effect='read', result_kind='plan_proposal',
        max_execution_seconds=2))
    api.register_tool(ToolSpec(name='propose_formation_sequence',
        description='Preview 2 to 8 successive formation goals. Select a suitable team for the task. Include every requested stage in order, each with a distinct operation_id, the same selected ordered robot_ids/profile_id and one reference_goal. Each stage waits for all selected participants in the preceding stage. No motion.',
        input_schema=dict(type='object', additionalProperties=False, required=['operations'],
            properties=dict(operations=dict(type='array', minItems=2, maxItems=8, items=schema))),
        handler=lambda arguments: prepare_sequence(arguments, binding),
        roles=('mission_agent',), modes=('simulation',), effect='read', result_kind='plan_proposal',
        max_execution_seconds=2))
    backend = api.services.get(BACKEND_SERVICE)
    if backend is None:
        backend = Ros1FormationBackend(
            binding,
            monitor_teams=api.role == 'mission_agent',
            coordinator_config=api.config.get('coordinator'),
        )
        api.register_service(BACKEND_SERVICE, backend)
        api.register_service(PLUGIN_ID + '.lifecycle', GatewayServiceSpec(start=lambda: None, stop=backend.close,
            on_robot_event=backend.on_robot_event))
    elif backend.binding.local_digest != binding.local_digest:
        raise ValueError('Formation backend binding does not match this Gateway')
    read_common = dict(roles=('mission_agent', 'robot_agent'), modes=('simulation',),
                       max_execution_seconds=10, metadata=dict(family='formation', result_authority='advisory'))
    api.register_tool(ToolSpec(name='list_formation_candidates',
        description='Inspect the candidate pool, live pose/lidar and scene before choosing a team. Intersect with online capable robots in the current mission snapshot, check task slots and emergency stops. Exclude unavailable robots. This only reads advisory data.',
        input_schema=dict(type='object', properties={}, additionalProperties=False),
        handler=lambda arguments: backend.candidates(), roles=('mission_agent',), modes=('simulation',),
        max_execution_seconds=10, metadata=dict(family='formation', result_authority='advisory',
                                                planning_read_once=True)))
    assessment = json.loads(json.dumps(schema))
    assessment['required'].remove('operation_id')
    assessment['properties'].pop('operation_id')
    api.register_tool(ToolSpec(name='assess_formation',
        description='Check only the chosen team, all final slots, scene and fresh pose/lidar feedback. When eligible, propose_joint_formation for one goal or propose_formation_sequence for ordered goals. runtime=not_started is normal before authorization. Advisory evidence only.',
        input_schema=assessment, handler=lambda arguments: backend.assess({'operation_id': 'assessment', **dict(arguments)}),
        **{**read_common, 'metadata': {**read_common['metadata'], 'planning_read_once': True}}))
    api.register_tool(ToolSpec(name='get_formation_status',
        description='Read participant and operation status. Optional leader_advice is a prediction only. '
                    'Verify actual completion separately.',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')), additionalProperties=False),
        handler=lambda arguments: backend.status(arguments.get('operation_id')), **read_common))
    mission_common = dict(roles=('mission_agent',), modes=('simulation',),
                          metadata=dict(family='formation', result_authority='advisory',
                                        centralized_coordinator=True,
                                        planning_catalog_visible=False))
    api.register_tool(ToolSpec(name='inspect_formation_deployment',
        description='Inspect coordinator hardware architecture, memory, optional CPU PyTorch/leader_switch readiness, sync skew, and timing metrics without loading PyTorch on robot nodes.',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')), additionalProperties=False),
        handler=lambda arguments: backend.inspect_deployment(arguments.get('operation_id')),
        max_execution_seconds=5, **mission_common))
    api.register_tool(ToolSpec(name='summarize_formation_team',
        description='Aggregate synchronized three-robot states, poses, velocities, clock/odom skew, map readiness, handover state, and handover dispatch readiness on the Mission Agent.',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')), additionalProperties=False),
        handler=lambda arguments: backend.summarize_team(arguments.get('operation_id')),
        max_execution_seconds=5, **mission_common))
    api.register_tool(ToolSpec(name='plan_formation_routes',
        description='Plan candidate routes and slots for all three fleet members on the shared occupancy grid with per-candidate timing breakdown (no PPO inference).',
        input_schema=dict(type='object', properties=dict(operation_id=dict(type='string')), additionalProperties=False),
        handler=lambda arguments: backend.plan_routes(arguments.get('operation_id')),
        max_execution_seconds=5, **mission_common))
    api.register_tool(ToolSpec(name='infer_formation_leader',
        description='Extract map-grid features and run lightweight CPU PPO actor-critic inference (~62k params) on the Mission Agent/coordinator to evaluate leader switching and expose timing breakdown.',
        input_schema=dict(type='object',
            properties=dict(operation_id=dict(type='string'), force_refresh=dict(type='boolean')),
            additionalProperties=False),
        handler=lambda arguments: backend.infer_leader(arguments.get('operation_id'),
                                                       force_refresh=bool(arguments.get('force_refresh', False))),
        max_execution_seconds=5, **mission_common))
    api.register_tool(ToolSpec(name='assign_formation_leader',
        description='Centralized leader role assignment from Mission Agent: validate team sync/epoch/route and dispatch LeaderHandover for two-phase confirmation without altering individual robot authorizations.',
        input_schema=dict(type='object', required=['operation_id', 'leader_id'], additionalProperties=False,
            properties=dict(
                operation_id=dict(type='string'),
                leader_id=dict(type='string'),
                role_order=dict(type='array', items=dict(type='string'), minItems=3, maxItems=3),
                route_poses=dict(type='array', minItems=2,
                    items=dict(type='array', items=dict(type='number'), minItems=3, maxItems=3)),
                proposal=dict(type='object'))),
        handler=lambda arguments: backend.assign_leader(
            arguments['operation_id'], arguments['leader_id'],
            proposal=arguments.get('proposal'),
            role_order=arguments.get('role_order'),
            route_poses=arguments.get('route_poses')),
        effect='bounded_mutation', max_execution_seconds=5, **mission_common))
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
        description='Join the selected team with local lidar avoidance and wait for measured completion. All selected robots separately authorize the same ordered roster and goal. Validated simulation arena only.',
        input_schema=execution_schema, output_schema=dict(type='object'), action='execute_formation',
        handler=backend.execute, input_builder=lambda values: binding.local_goal(values),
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
            for name in ('operation_id', 'robot_ids', 'profile_id', 'reference_goal')) + (
                TaskInputBindingSpec('sequence', (('parameters', 'sequence'),), coercion='object'),),
        resource_locks=('robot_motion', 'local_navigation'),
        success_evidence=('formation_goal_reached',),
        operator_started_message=lambda inputs: f"正在等待所选 {len(inputs['robot_ids'])} 辆车就绪并执行协同行进。",
        metadata=dict(kind='primitive', primitive_capability='formation', spatial_scope='validated_simulation_arena_2d',
                      supported_deployment_modes=['simulation'],
                      plugin_owned_physical_handler=True, shared_operation_requires_local_participation=True)))
