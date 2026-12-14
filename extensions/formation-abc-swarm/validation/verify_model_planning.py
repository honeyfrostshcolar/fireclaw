"""Read-only configured-model previews against the private validation Gateways.

Called only by verify_fireclaw.py after it creates its isolated simulation.
Provider credentials are read locally; generated artifacts never contain config.
"""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import time

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.config import load_config
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
from fireclaw_core.mission.conversation import ConversationHistory
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.mission_memory import MissionMemoryStore
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.plan_artifact import PlanArtifactStore
from fireclaw_core.mission.runtime_identity import build_gateway_runtime_identity
from fireclaw_core.planner.planner_builder import build_planner
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.subagent.subagent_client import RobotSubagentClient


class ReadOnlyClient(RobotSubagentClient):
    def submit_task(self, *args, **kwargs):
        raise AssertionError('Model preview must never dispatch tasks')

    def confirm_task(self, *args, **kwargs):
        raise AssertionError('Model preview must never confirm tasks')

    def cancel_task(self, *args, **kwargs):
        raise AssertionError('Model preview must never cancel tasks')


def verify(config_path, *, root, output, profiles, binding_path, algorithm, runs):
    config = load_config(config_path)
    fleet = len(profiles) > 2
    summaries = []
    for number in range(runs):
        out = output / ('model-preview-' + str(number + 1))
        out.mkdir()
        for filename in (() if fleet else ('memory.jsonl', 'missions.jsonl', 'conversations.jsonl')):
            original = root / 'data/mission' / filename
            if original.exists():
                shutil.copyfile(original, out / filename)
        deployment = deployment_profile_from_config(config['deployment'], role='mission_agent',
            default_workspace_root=out / 'workspace', allowed_workspace_roots=(root,), path_base=root)
        plugin_configs = deepcopy(config.get('plugin_configs') or {})
        plugin_configs['fireclaw.formation.abc-swarm'] = dict(enabled=True, local_robot_id='gazebo_turtlebot3',
            binding_file=str(binding_path), algorithm=algorithm)
        planner = build_planner(planner_type='llm', deployment_profile=deployment,
            provider_base_url=config['provider_base_url'], provider_api_key=config['provider_api_key'],
            provider_timeout_seconds=config.get('provider_timeout_seconds', 60), provider_thinking=config.get('provider_thinking'),
            model=config['model'], max_output_tokens=config.get('planner_max_output_tokens', 3072),
            model_catalog_path=config.get('model_catalog_path'), llm_trace_path=str(out / 'llm-traces.jsonl'),
            plugin_paths=tuple(config.get('plugin_paths') or ['extensions']), plugin_configs=plugin_configs)
        capabilities = [load_robot_capability_profile(path) for path in profiles]
        registry = RobotRegistry([RobotRegistryEntry(**profile.to_robot_registry_entry()) for profile in capabilities])
        client = ReadOnlyClient(timeout_seconds=15)
        agent = MissionAgent(registry=registry, planner=planner, subagent_client=client,
            mission_memory=MissionMemoryStore(out / 'memory.jsonl'), mission_registry=JsonlMissionRegistry(out / 'missions.jsonl'),
            mission_deliberation_limits=MissionDeliberationLimits(max_iterations=4, timeout_seconds=180))
        gateway = MissionGateway(MissionGatewayConfig(port=0), mission_agent=agent, registry=registry,
            subagent_client=client, plan_artifact_store=PlanArtifactStore(out / 'plan-artifacts.jsonl'),
            conversation_history=ConversationHistory(out / 'conversations.jsonl'),
            runtime_identity=build_gateway_runtime_identity(profiles[0],
                configured_runtime_mode='simulation'))
        command = ('让 gazebo_turtlebot3 作为领航，gazebo_turtlebot3_2 作为跟随，'
                   '使用 column_0_6m 编队前往 map 坐标 (0.2, -0.5)，目标朝向为 0。请使用编队工具执行。')
        if fleet:
            command = ('查看当前可用车辆，自主决定队伍人数、队员和领航顺序。'
                       '请编队前往 map 坐标 (0.2, -0.5)，目标朝向为 0。')
        started = time.monotonic()
        try:
            preview = gateway.plan_mission(command, operator=DEFAULT_LOCAL_OPERATOR)
            (out / 'preview.json').write_text(json.dumps(preview, ensure_ascii=False, indent=2))
            tasks = preview.get('plan', {}).get('subtasks', [])
            attempts = preview.get('deliberation_attempts', [])
            traces = [json.loads(line) for line in (out / 'llm-traces.jsonl').read_text().splitlines()]
            calls = [call['name'] for trace in traces for call in trace.get('tool_calls', [])]
            selected = tasks[0]['target'].get('parameters', {}).get('robot_ids', []) if tasks else []
            valid = (preview.get('status') == 'preview_ready' and 2 <= len(tasks) <= len(profiles)
                and len(tasks) == len(set(selected)) == len(selected)
                and {task['robot_id'] for task in tasks} == set(selected)
                and set(selected) <= {p.robot_id for p in capabilities}
                and (not fleet or {'list_formation_candidates', 'assess_formation'} <= set(calls))
                and len({task['execution_group'] for task in tasks}) == 1
                and all(t['target'].get('parameters') == tasks[0]['target'].get('parameters') for t in tasks)
                and all(task.get('task_type') == 'formation' and 'pose' not in task['target']
                    and task['target']['parameters']['reference_goal'] == dict(frame_id='map', x=.2, y=-.5, yaw=0.) for task in tasks)
                and 'propose_joint_formation' in calls)
            summary = dict(status='passed' if valid else 'failed', configured_model=config['model'],
                preview_status=preview.get('status'), elapsed_seconds=time.monotonic() - started,
                model_requests=len(traces), tool_calls=calls, tasks_dispatched=0, confirmations=0,
                private_live_gateway_state=True, history_copied=not fleet, selected=selected,
                rejected_proposals=sum(attempt.get('outcome') == 'rejected' for attempt in attempts))
            (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
            print(json.dumps(dict(stage='configured_model_preview', **summary), ensure_ascii=False), flush=True)
            assert valid, 'Configured-model preview failed; inspect private preview artifact'
            summaries.append(summary)
        finally:
            provider = planner._provider_runtime._provider
            if hasattr(provider, 'close'):
                provider.close()
    return summaries
