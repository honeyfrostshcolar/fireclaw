"""Project trusted Plugin declarations into generic Mission completion policy."""
from fireclaw_plugin_sdk import (TaskTypeSpec, TASK_TYPE_SERVICE_PREFIX,
    PlanValidatorSpec, PLAN_VALIDATOR_SERVICE_PREFIX)
from copy import deepcopy


def task_type_registry_from_host(host=None):
    # Lazy import avoids coupling Plugin registration to Mission initialization.
    from fireclaw_core.mission.completion_contract import (
        TaskTypeDefinition, default_task_type_registry,
    )
    registry = default_task_type_registry()
    if host is None:
        return registry
    owners = {}
    for item in host.contributions('service'):
        spec = item.value
        if not isinstance(spec, TaskTypeSpec):
            continue
        record = host.record(item.owner_plugin_id)
        if (record is None or record.trust_level not in {'builtin', 'trusted'}
                or not item.metadata.get('data_only')
                or item.contribution_id != TASK_TYPE_SERVICE_PREFIX + spec.task_type):
            raise ValueError('Task type declarations require a trusted, owned data-only service')
        registry.register(TaskTypeDefinition(task_type=spec.task_type,
            allowed_capabilities=spec.allowed_capabilities, success_skills=spec.success_tools,
            default_timeout_seconds=spec.timeout_seconds, recovery_policy=spec.recovery_policy,
            risk_level=spec.risk_level, description=spec.description,
            reference_pose_parameter=spec.reference_pose_parameter,
            parameters_only=spec.parameters_only,
            parameters_schema=deepcopy(spec.parameters_schema)))
        owners[spec.task_type] = item.owner_plugin_id
    for item in host.contributions('service'):
        spec = item.value
        if not isinstance(spec, PlanValidatorSpec):
            continue
        record = host.record(item.owner_plugin_id)
        if (record is None or record.trust_level not in {'builtin', 'trusted'}
                or owners.get(spec.task_type) != item.owner_plugin_id
                or item.contribution_id != PLAN_VALIDATOR_SERVICE_PREFIX + spec.task_type
                or item.metadata.get('data_only')):
            raise ValueError('Plan validators require a trusted owner of the declared task type')
        registry.register_plan_validator(spec)
    return registry
