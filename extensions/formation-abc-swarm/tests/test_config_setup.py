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
    for identity in setup.IDENTITIES:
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
