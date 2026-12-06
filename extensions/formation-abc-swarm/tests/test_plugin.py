from types import SimpleNamespace

import pytest
from fireclaw_core.agent.robot import DryRunRobotAdapter
from fireclaw_core.execution.action_runtime import RegisteredActionBackend, RobotActionRuntime
from fireclaw_core.execution.skills import SkillRegistry
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
import formation_test_plugin as PLUGIN
from formation_fixture import ROOT, binding, goal


def register(*, role='robot_agent', mode='simulation', backend=None, host_identity=None):
    host = FireClawPluginHost()
    services = {'adapter': 'ros1'}
    if backend is not None:
        services[PLUGIN.BACKEND_SERVICE] = backend
    if host_identity:
        services['fireclaw.robot-observation.host'] = SimpleNamespace(robot_id=host_identity)
    def activate(api):
        PLUGIN.register(SimpleNamespace(mode=mode, role=role, root_dir=ROOT,
            config=dict(enabled=True, local_robot_id=binding().local_id), services=services,
            register_tool=api.register_tool, register_physical_tool=api.register_physical_tool,
            register_service=api.register_service))
    host.activate(PLUGIN.PLUGIN_ID, activate, trust_level='trusted')
    return host


def test_registration_is_lazy_and_uses_public_tool_and_service_contracts():
    host = register()
    backend = host.get('service', PLUGIN.BACKEND_SERVICE).value
    assert backend.process is None and backend.ros is None
    lifecycle = host.get('service', PLUGIN.PLUGIN_ID + '.lifecycle').value
    lifecycle.start()
    assert backend.process is None and backend.ros is None
    assert host.get('physical_capability', 'execute_formation') is not None
    for name in ('assess_formation', 'get_formation_status', 'cancel_formation', 'propose_formation_sequence'):
        assert host.get('tool', name) is not None
    lifecycle.stop()


def test_mission_role_cannot_register_physical_execution():
    host = register(role='mission_agent')
    assert host.get('physical_capability', 'execute_formation') is None
    assert host.get('tool', 'cancel_formation') is None


def test_real_mode_contributes_no_formation_motion():
    host = register(mode='real')
    assert host.get('physical_capability', 'execute_formation') is None


def test_local_identity_must_match_host_identity_when_provided():
    with pytest.raises(ValueError, match='Gateway robot identity'):
        register(host_identity='wrong_robot')


def test_physical_call_uses_registered_handler_and_cancellation_proof():
    class Backend:
        binding = binding()
        def execute(self, arguments, **kwargs):
            assert arguments == goal()
            assert callable(kwargs['cancellation_requested'])
            return dict(status='succeeded', formation_goal_reached=True,
                        runtime_stopped=True, resource_release_safe=True,
                        operation_id=arguments['operation_id'])
    host = register(backend=Backend())
    contribution = host.get('physical_capability', 'execute_formation')
    robot = DryRunRobotAdapter(robot_id=binding().local_id)
    registry = SkillRegistry(skills={}, host=host)
    tool = registry.register_plugin(contribution.value, robot=robot,
        action_runtime=RobotActionRuntime(backend=RegisteredActionBackend(robot)))
    output = tool.run(goal())
    assert output.ok and output.data['formation_goal_reached']
    assert tuple(tool.metadata['resource_locks']) == ('robot_motion', 'local_navigation')
    assert tool.max_attempts == 1
