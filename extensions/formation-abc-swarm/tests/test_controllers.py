import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from abc_formation_runtime.controllers import CheckedController, create_controller, normalize_algorithm, SLOT_PURSUIT_FACTORY
from formation_fixture import ROOT, binding, goal


@pytest.mark.parametrize('value', [
    {'factory': '/tmp/algorithm.py', 'config': {}}, {'factory': 'module:factory', 'config': []},
    {'factory': 'module:factory', 'config': {'gain': float('nan')}},
    {'factory': 'module:factory', 'config': {'text': 'x' * 8192}}, {},
])
def test_algorithm_configuration_rejects_paths_and_unbounded_data(value):
    with pytest.raises(ValueError):
        normalize_algorithm(value)


@pytest.mark.parametrize('factory', ['missing_algorithm:factory', 'math:missing_factory'])
def test_unavailable_factory_is_a_clear_pre_motion_failure(factory):
    with pytest.raises(ValueError, match='Controller factory failed'):
        create_controller({'factory': factory, 'config': {}})


def test_algorithm_import_cannot_be_injected_through_llm_arguments():
    arguments = goal()
    arguments['algorithm'] = {'factory': SLOT_PURSUIT_FACTORY, 'config': {}}
    with pytest.raises(ValueError, match='Expected exactly'):
        binding().goal(arguments)


@pytest.mark.parametrize('value', [(float('nan'), 0.), (0., float('inf')), (True, 0.), (0.,), 'wrong'])
def test_controller_boundary_rejects_invalid_velocity_outputs(value):
    controller = CheckedController(SimpleNamespace(tracking_velocity=lambda *args: value))
    with pytest.raises(ValueError, match='invalid velocity'):
        controller.tracking_velocity(None)


def test_slot_pursuit_runs_without_importing_abc_swarm_control_laws():
    env = {**os.environ, 'PYTHONPATH': str(ROOT / 'ros_ws/src/abc_formation_runtime/src')}
    code = ("import sys; from abc_formation_runtime.controllers import create_controller, SLOT_PURSUIT_FACTORY; "
            "controller=create_controller({'factory':SLOT_PURSUIT_FACTORY,'config':{}}); "
            "assert controller.tracking_velocity((-.6,0.,0.),(.08,0.),(-.6,0.),.1,.5,.5)==(.08,0.); "
            "assert not any('.vendor.' in name for name in sys.modules)")
    result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
