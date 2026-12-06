"""Plugin-local controller interface, selected only by trusted deployment config.

A factory receives a detached JSON settings object and returns an object with
pose_velocity(pose, goal, **limits) -> (v, w, phase) and
tracking_velocity(relative_pose, leader_velocity, offset, d, kx, ky) -> (v, w).
Units are metres, seconds and radians. The shared runtime owns sensors, APF,
leases, velocity limits and stopping. Controller factories never receive ROS.
"""
from copy import deepcopy
import importlib
import json
import math
import re

DEFAULT_FACTORY = 'abc_formation_runtime.controllers.abc_swarm:create'
SLOT_PURSUIT_FACTORY = 'abc_formation_runtime.controllers.slot_pursuit:create'


def normalize_algorithm(value=None):
    if value is None:
        value = {'factory': DEFAULT_FACTORY, 'config': {}}
    if not isinstance(value, dict) or set(value) != {'factory', 'config'}:
        raise ValueError('Algorithm requires factory and config')
    factory = value['factory']
    if not isinstance(factory, str) or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*', factory):
        raise ValueError('Algorithm factory must be an installed module:callable')
    if not isinstance(value['config'], dict):
        raise ValueError('Algorithm config must be a JSON object')
    try:
        encoded = json.dumps(value, allow_nan=False)
        if len(encoded) > 8192:
            raise ValueError('Algorithm configuration exceeds 8192 characters')
        return json.loads(encoded)
    except (ValueError, TypeError) as exc:
        raise ValueError('Algorithm configuration must be bounded finite JSON') from exc


def create_controller(algorithm):
    settings = normalize_algorithm(algorithm)
    module, name = settings['factory'].split(':')
    try:
        controller = getattr(importlib.import_module(module), name)(deepcopy(settings['config']))
    except Exception as exc:
        raise ValueError('Controller factory failed: ' + type(exc).__name__) from exc
    if not all(callable(getattr(controller, method, None)) for method in ('pose_velocity', 'tracking_velocity')):
        raise ValueError('Algorithm factory returned an incompatible controller')
    return CheckedController(controller)


class CheckedController:
    def __init__(self, implementation):
        self.implementation = implementation

    def _call(self, method, size, *args, **kwargs):
        result = getattr(self.implementation, method)(*args, **kwargs)
        if (not isinstance(result, (tuple, list)) or len(result) != size
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in result[:2])
                or (size == 3 and result[2] not in ('aligning', 'approaching', 'orienting', 'arrived'))):
            raise ValueError('Controller returned an invalid velocity or phase')
        return result

    def pose_velocity(self, *args, **kwargs):
        return self._call('pose_velocity', 3, *args, **kwargs)

    def tracking_velocity(self, *args, **kwargs):
        return self._call('tracking_velocity', 2, *args, **kwargs)
