"""Declarative completion contracts contributed by trusted capability Plugins."""
from dataclasses import dataclass
import json
from math import isfinite
from typing import Any, Callable, Mapping, Sequence

TASK_TYPE_SERVICE_PREFIX = 'fireclaw.task-type.'
PLAN_VALIDATOR_SERVICE_PREFIX = 'fireclaw.plan-validator.'


@dataclass(frozen=True)
class TaskTypeSpec:
    task_type: str
    allowed_capabilities: tuple[str, ...]
    success_tools: tuple[str, ...]
    description: str
    timeout_seconds: float = 180.0
    recovery_policy: str = 'abort'
    risk_level: str = 'medium'
    reference_pose_parameter: str | None = None
    parameters_schema: dict[str, Any] | None = None
    parameters_only: bool = False

    def __post_init__(self):
        for value in (self.task_type, self.description):
            if not isinstance(value, str) or not value.strip():
                raise ValueError('Task type and description must be nonempty strings')
        for field in ('allowed_capabilities', 'success_tools'):
            values = tuple(getattr(self, field))
            if not values or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError('Task capabilities and success tools must be nonempty')
            object.__setattr__(self, field, values)
        if (type(self.timeout_seconds) not in (int, float) or not isfinite(self.timeout_seconds)
                or not 0 < self.timeout_seconds <= 1800):
            raise ValueError('Invalid task timeout')
        if self.recovery_policy not in {'retry', 'reassign', 'replan', 'escalate', 'abort'}:
            raise ValueError('Invalid task recovery policy')
        if self.risk_level not in {'low', 'medium', 'high', 'critical'}:
            raise ValueError('Invalid task risk level')
        if self.reference_pose_parameter is not None and (
                not isinstance(self.reference_pose_parameter, str)
                or not self.reference_pose_parameter.isidentifier()
                or len(self.reference_pose_parameter) > 64):
            raise ValueError('Reference pose parameter must name a top-level parameters field')
        if type(self.parameters_only) is not bool or (self.parameters_only and (
                self.reference_pose_parameter is not None or self.parameters_schema is None)):
            raise ValueError('Parameter-only targets require a schema and no reference pose')
        if self.parameters_schema is not None:
            if not isinstance(self.parameters_schema, dict) or self.parameters_schema.get('type') != 'object':
                raise ValueError('Task parameters schema must describe an object')
            try:
                encoded = json.dumps(self.parameters_schema, allow_nan=False)
                if len(encoded) > 65536:
                    raise ValueError('Task parameters schema exceeds size limit')
                object.__setattr__(self, 'parameters_schema', json.loads(encoded))
            except (TypeError, ValueError) as exc:
                raise ValueError('Task parameters schema must be bounded JSON data') from exc


@dataclass(frozen=True)
class PlanValidatorSpec:
    """Pure plugin-owned constraints on candidate plans; never grants authority.

    Register through register_service(PLAN_VALIDATOR_SERVICE_PREFIX + task_type,
    spec). The handler receives a detached JSON plan and returns bounded errors.
    The host calls it at preview, confirmation and dispatch, failing closed.
    """
    task_type: str
    handler: Callable[[Mapping[str, Any]], Sequence[str]]
    timeout_seconds: float = 1.0

    def __post_init__(self):
        if not isinstance(self.task_type, str) or not self.task_type.strip():
            raise ValueError('Plan validator requires a task type')
        if not callable(self.handler):
            raise ValueError('Plan validator requires a callable handler')
        if (type(self.timeout_seconds) not in (int, float) or not isfinite(self.timeout_seconds)
                or not 0 < self.timeout_seconds <= 5):
            raise ValueError('Plan validator timeout must be in (0, 5] seconds')
