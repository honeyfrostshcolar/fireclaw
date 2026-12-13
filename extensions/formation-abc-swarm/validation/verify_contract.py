#!/usr/bin/env python3
"""Freeze core/SDK sources and public Tool contracts across backend swaps."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.plugin.task_types import task_type_registry_from_host


def snapshot(algorithm):
    files = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
             for directory in ('src/fireclaw_core', 'src/fireclaw_plugin_sdk')
             for path in sorted((ROOT / directory).rglob('*.py'))}
    contracts = {}
    for role in ('mission_agent', 'robot_agent'):
        host = FireClawPluginHost()
        report = load_fireclaw_extensions(host, (PLUGIN,), mode='simulation', role=role,
            plugin_configs={'fireclaw.formation.abc-swarm': dict(enabled=True,
                local_robot_id='gazebo_turtlebot3', algorithm=dict(
                    factory='abc_formation_runtime.controllers.' + algorithm + ':create', config={}))},
            services={'adapter': 'ros1'}, strict=True)
        assert report.ok
        contracts[role] = dict(tools={item.contribution_id: dict(schema=item.value.to_tool_schema(),
            result_kind=item.value.result_kind, roles=item.value.roles) for item in host.contributions('tool')},
            physical={item.contribution_id: dict(parameters=item.value.parameters,
                output_schema=item.value.output_schema) for item in host.contributions('physical_capability')},
            task=task_type_registry_from_host(host).require('formation').to_dict())
    return json.loads(json.dumps(dict(sources=files, contracts=contracts)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--algorithm', choices=['abc_swarm', 'slot_pursuit'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--compare', type=Path)
    args = parser.parse_args()
    current = snapshot(args.algorithm)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(current, indent=2, sort_keys=True))
    if args.compare:
        baseline = json.loads(args.compare.read_text())
        assert current['sources'] == baseline['sources'], 'Core or SDK sources changed during backend swap'
        assert current['contracts'] == baseline['contracts'], 'Public Tool contracts changed during backend swap'
    print(json.dumps(dict(status='passed', algorithm=args.algorithm, source_files=len(current['sources']),
                          compared=bool(args.compare), core_sdk_and_contracts_unchanged=bool(args.compare))))


if __name__ == '__main__':
    main()
