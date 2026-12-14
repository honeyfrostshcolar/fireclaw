#!/usr/bin/env python3
"""Opt existing simulation configs into a candidate pool, preserving unrelated settings.

Operator-side setup only. This is not an Agent Tool and starts no processes.
"""
import argparse
import copy
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ros_ws/src/abc_formation_runtime/src'))
from abc_formation_runtime.protocol import Binding
from fireclaw_core.infra import tomllib_compat as tomllib

PLUGIN_ID = 'fireclaw.formation.abc-swarm'


def set_entry(text, section, key, value):
    lines = text.splitlines(keepends=True)
    header = '[' + section + ']'
    def table_path(line):
        try:
            value = tomllib.loads(line + '\n__formation_table_marker__ = true\n')
            parts = []
            while isinstance(value, dict) and '__formation_table_marker__' not in value:
                if len(value) != 1:
                    return None
                part, value = next(iter(value.items()))
                parts.append(part)
            return tuple(parts) if isinstance(value, dict) else None
        except ValueError:
            return None
    wanted = table_path(header)
    start = next((i for i, line in enumerate(lines)
                  if line.lstrip().startswith('[') and table_path(line.rstrip('\n')) == wanted), None)
    replacement = key + ' = ' + json.dumps(value, ensure_ascii=False) + '\n'
    if start is None:
        return text.rstrip() + '\n\n' + header + '\n' + replacement
    end = next((i for i in range(start + 1, len(lines)) if re.match(r'^\s*\[', lines[i])), len(lines))
    for i in range(start + 1, end):
        key_pattern = '(?:' + re.escape(key) + '|"' + re.escape(key) + '"|\'' + re.escape(key) + '\')'
        match = re.match(r'^\s*' + key_pattern + r'\s*=\s*(.*)', lines[i])
        if match:
            last = i + 1
            while last <= end:
                try:
                    tomllib.loads('value = ' + match.group(1) + '\n' + ''.join(lines[i + 1:last]))
                    return ''.join(lines[:i] + [replacement] + lines[last:])
                except ValueError:
                    last += 1
            raise ValueError('Could not update multi-line config value: ' + section + '.' + key)
    return ''.join(lines[:end] + [replacement] + lines[end:])


def prepare(paths, *, binding_file='config/gazebo_two_robot.json', profiles=None):
    binding_path = Path(__file__).resolve().parents[1] / binding_file
    raw_binding = json.loads(binding_path.read_text())
    pool = Binding(raw_binding, raw_binding['members'][0]['robot_id'])
    if profiles is None:
        profiles = [ROOT / 'examples/robot_profiles' / (identity + '_formation.toml') for identity in pool.robot_ids]
    if len(paths) != len(pool.robot_ids) or len(profiles) != len(pool.robot_ids):
        raise ValueError('Specify one configuration and one profile per candidate')
    for identity, profile in zip(pool.robot_ids, profiles):
        if tomllib.loads(Path(profile).read_text()).get('robot', {}).get('id') != identity:
            raise ValueError('Candidate profiles must match the binding order')
    changes = []
    for i, path in enumerate(paths):
        path = Path(path).expanduser().absolute()
        if path.is_symlink():
            raise ValueError('Config must not be a symbolic link')
        text = path.read_text()
        raw = tomllib.loads(text)
        if raw.get('deployment', {}).get('mode') != 'simulation':
            raise ValueError('Formation setup accepts explicit simulation configs only')
        if raw.get('robot', {}).get('id') != pool.robot_ids[i]:
            raise ValueError('Config robot IDs must match the binding order')
        expected = copy.deepcopy(raw)
        def update(section, keys, key, value):
            nonlocal text
            table = expected
            for part in keys:
                table = table.setdefault(part, {})
            if table.get(key) == value:
                return
            table[key] = value
            text = set_entry(text, section, key, value)
        robot = expected['robot']
        for field, capability in (('capabilities', 'formation'), ('enabled_skills', 'execute_formation'),
                                  ('llm_exposed_skills', 'execute_formation'), ('primitive_skills', 'execute_formation')):
            values = robot.get(field)
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError('Expected existing robot capability/tool lists')
            update('robot', ('robot',), field, values + ([] if capability in values else [capability]))
        update('capability_skill_chains', ('capability_skill_chains',), 'formation', ['execute_formation'])
        update('robot_gateway', ('robot_gateway',), 'profile_path', os.path.relpath(profiles[i], path.parent))
        update('mission', ('mission',), 'robot_profiles', [os.path.relpath(p, path.parent) for p in profiles])
        selected = expected.get('plugins', {}).get('selected')
        if selected is not None and PLUGIN_ID not in selected:
            update('plugins', ('plugins',), 'selected', [*selected, PLUGIN_ID])
        table = expected.get('plugins', {}).get('config', {}).get(PLUGIN_ID, {})
        if table.get('binding_file', 'config/gazebo_two_robot.json') not in ('config/gazebo_two_robot.json', str(binding_file)):
            raise ValueError('Refusing to replace a custom formation binding')
        section = 'plugins.config."' + PLUGIN_ID + '"'
        update(section, ('plugins', 'config', PLUGIN_ID), 'enabled', True)
        update(section, ('plugins', 'config', PLUGIN_ID), 'local_robot_id', pool.robot_ids[i])
        update(section, ('plugins', 'config', PLUGIN_ID), 'binding_file', str(binding_file))
        for role in ('mission_agent', 'robot_agent'):
            policy = expected.get('deployment', {}).get('tools', {}).get(role, {})
            if 'allow' in policy:
                allowed = policy['allow']
                if not isinstance(allowed, list):
                    raise ValueError('Tool allow policy must be an array')
                names = ['assess_formation', 'get_formation_status']
                if role == 'mission_agent':
                    names += ['list_formation_candidates', 'propose_joint_formation', 'propose_formation_sequence',
                              'inspect_formation_deployment', 'summarize_formation_team',
                              'plan_formation_routes', 'infer_formation_leader', 'assign_formation_leader']
                if role == 'robot_agent':
                    names += ['execute_formation', 'cancel_formation']
                update('deployment.tools.' + role, ('deployment', 'tools', role), 'allow',
                       allowed + [name for name in names if name not in allowed])
        if tomllib.loads(text) != expected:
            raise ValueError('Config update altered an unrelated setting')
        changes.append((path, path.read_text(), text))
    return changes


def atomic_write(path, text):
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.formation-', dir=str(path.parent))
    try:
        os.fchmod(descriptor, stat.S_IMODE(path.stat().st_mode))
        with os.fdopen(descriptor, 'w') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--leader-config', type=Path)
    parser.add_argument('--follower-config', type=Path)
    parser.add_argument('--member-config', type=Path, action='append', help='Repeat in candidate binding order')
    parser.add_argument('--profile', type=Path, action='append', help='Optional matching profiles in candidate order')
    parser.add_argument('--binding-file', help='Absolute or relative to the plugin directory')
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    if args.member_config:
        if args.leader_config or args.follower_config:
            parser.error('Use --member-config alone for a candidate pool')
        configs = args.member_config
        binding = args.binding_file or 'config/gazebo_fleet.json'
    else:
        if not args.leader_config or not args.follower_config:
            parser.error('Specify --member-config for each candidate or both legacy config paths')
        configs = (args.leader_config, args.follower_config)
        binding = args.binding_file or 'config/gazebo_two_robot.json'
    changes = prepare(configs, binding_file=binding, profiles=args.profile)
    written = []
    try:
        if args.write:
            for path, old, new in changes:
                if old != new:
                    atomic_write(path, new)
                    written.append((path, old))
    except Exception:
        for path, old in written:
            atomic_write(path, old)
        raise
    print(json.dumps(dict(status='prepared' if args.write else 'preview',
        changed_files=[str(path) for path, old, new in changes if old != new],
        processes_started=0, credentials_printed=False), ensure_ascii=False))


if __name__ == '__main__':
    main()
