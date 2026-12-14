import importlib.util
from pathlib import Path
import sys

import pytest
from fireclaw_core.infra import tomllib_compat as tomllib
from formation_fixture import ROOT

spec = importlib.util.spec_from_file_location('formation_config_setup', ROOT / 'tools/prepare_gazebo_config.py')
setup = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = setup
spec.loader.exec_module(setup)


def configs(tmp_path, mode='simulation'):
    paths = []
    for identity in ('gazebo_turtlebot3', 'gazebo_turtlebot3_2'):
        path = tmp_path / (identity + '.toml')
        path.write_text(f'''# Keep operator notes
[deployment]
mode = "{mode}"
[robot]
id = "{identity}"
capabilities = ["navigation"]
enabled_skills = ["navigate_to_point"]
llm_exposed_skills = ["navigate_to_point"]
primitive_skills = ["navigate_to_point"]
[provider]
api_key = "fixture-secret"
''')
        paths.append(path)
    return paths


def test_setup_preserves_provider_and_comments_and_is_idempotent(tmp_path):
    paths = configs(tmp_path)
    changes = setup.prepare(paths)
    for path, original, updated in changes:
        assert '# Keep operator notes' in updated
        assert tomllib.loads(updated)['provider'] == {'api_key': 'fixture-secret'}
        assert 'execute_formation' in tomllib.loads(updated)['robot']['enabled_skills']
        assert path.read_text() == original
        setup.atomic_write(path, updated)
    assert all(old == new for _, old, new in setup.prepare(paths))


def test_setup_refuses_real_mode(tmp_path):
    with pytest.raises(ValueError, match='simulation'):
        setup.prepare(configs(tmp_path, mode='real'))


def test_agent_fleet_setup_selects_plugin_and_allows_discovery_without_touching_user_files(tmp_path):
    paths = configs(tmp_path)
    third = tmp_path / 'third.toml'
    third.write_text((setup.ROOT / 'fireclaw.sim.robot3.example.toml').read_text())
    paths.append(third)
    paths[0].write_text(paths[0].read_text() + '\n[plugins]\nselected = ["navigation"]\n'
                        '[deployment.tools.mission_agent]\nallow = ["group:computer"]\n')
    binding_file = 'config/gazebo_fleet.json'
    changes = setup.prepare(paths, binding_file=binding_file)
    for path, original, updated in changes:
        parsed = tomllib.loads(updated)
        assert path.read_text() == original
        assert len(parsed['mission']['robot_profiles']) == 3
        assert parsed['plugins']['config'][setup.PLUGIN_ID]['binding_file'] == binding_file
        assert parsed['plugins']['config'][setup.PLUGIN_ID]['local_robot_id'] == parsed['robot']['id']
        setup.atomic_write(path, updated)
    first = tomllib.loads(paths[0].read_text())
    assert setup.PLUGIN_ID in first['plugins']['selected']
    assert {'list_formation_candidates', 'assess_formation', 'propose_joint_formation',
            'propose_formation_sequence', 'inspect_formation_deployment',
            'summarize_formation_team', 'plan_formation_routes',
            'infer_formation_leader', 'assign_formation_leader'} <= set(
        first['deployment']['tools']['mission_agent']['allow'])
    assert all(old == new for _, old, new in setup.prepare(paths, binding_file=binding_file))
    with pytest.raises(ValueError, match='per candidate'):
        setup.prepare(paths[:2], binding_file=binding_file)


def test_setup_extends_explicit_tool_allowlists_and_preserves_denials(tmp_path):
    paths = configs(tmp_path)
    for path in paths:
        with path.open('a') as handle:
            handle.write('\n[deployment.tools.robot_agent]\nallow = ["group:computer"]\ndeny = ["group:credential_access"]\n')
    for _, _, updated in setup.prepare(paths):
        policy = tomllib.loads(updated)['deployment']['tools']['robot_agent']
        assert 'group:computer' in policy['allow'] and 'cancel_formation' in policy['allow']
        assert policy['deny'] == ['group:credential_access']


def test_setup_can_update_multiline_array_without_touching_other_sections():
    original = '[robot] # Preserve this table comment\ncapabilities = [\n "navigation",\n]\n[provider]\napi_key = "fixture-secret"\n'
    updated = setup.set_entry(original, 'robot', 'capabilities', ['navigation', 'formation'])
    assert tomllib.loads(updated)['robot']['capabilities'] == ['navigation', 'formation']
    assert updated.endswith('[provider]\napi_key = "fixture-secret"\n')


def test_setup_recognizes_quoted_table_names():
    original = '["robot"]\n"capabilities" = ["navigation"]\n["plugins"."config"."fireclaw.formation.abc-swarm"]\n"enabled" = false\n'
    updated = setup.set_entry(original, 'robot', 'capabilities', ['navigation', 'formation'])
    updated = setup.set_entry(updated, 'plugins.config."fireclaw.formation.abc-swarm"', 'enabled', True)
    parsed = tomllib.loads(updated)
    assert parsed['robot']['capabilities'] == ['navigation', 'formation']
    assert parsed['plugins']['config'][setup.PLUGIN_ID]['enabled'] is True
