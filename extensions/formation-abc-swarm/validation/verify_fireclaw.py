#!/usr/bin/env python3
"""Exercise selected formation teams through real FireClaw Gateways and an isolated Gazebo.

Uses a deterministic model-response fixture through the public planning Tool
and normal per-task confirmation. Optional --model-config adds read-only model
previews. Always uses a private ROS master and generated robot configuration.
"""
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
import argparse
import copy
import json
import math
import os
from pathlib import Path
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import xmlrpc.client

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = ROOT / 'extensions/formation-abc-swarm'
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools/simulation'))
from prepare_two_robot_config import toml_text
from curriculum_fixtures import both_robots_moving
from fireclaw_core.infra import tomllib_compat as tomllib
from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.context.manager import ContextManagementPolicy, ModelAwareContextManager
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.planner.llm_planner import LLMMissionPlanner
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.policy.deployment import deployment_profile_from_config
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall
from fireclaw_core.mission.mission_run import MissionRunManager
from fireclaw_core.mission.mission_runtime import MissionRuntimePaths, build_mission_agent_from_paths
from fireclaw_core.subagent.subagent_client import RobotSubagentClient


def emit(stage, **data):
    print(json.dumps(dict(stage=stage, **data), ensure_ascii=False), flush=True)


def measured_timing(frames, decisions, goal, vehicle, yaw_tolerance):
    """Compare the first route ETA with subsequent ROS pose evidence."""
    if not decisions:
        return {}
    decision = decisions[0]
    first = decision['stamp']
    incumbent = decision['robot_ids'].index(decision['leader_id'])
    final_leader_id = decisions[-1]['leader_id']
    final_leader = decision['robot_ids'].index(final_leader_id)
    def arrived(frame):
        x, y, yaw = frame['poses'][final_leader]
        diff = yaw - goal['yaw']
        return (math.hypot(x-goal['x'], y-goal['y']) <= vehicle.waypoint_tolerance_m
                and abs(math.atan2(math.sin(diff), math.cos(diff))) <= yaw_tolerance)
    reached = next((f['stamp'] for f in frames if f['valid'] and f['stamp'] >= first and arrived(f)), None)
    stopping = next((f['stamp'] for f in frames if f['phase'] == 'stopping'), None)
    result = dict(incumbent_route_eta_s=decision['candidates'][incumbent]['duration_s'],
        observed_leader_arrival_s=reached-first if reached is not None else None,
        arrival_to_team_stop_request_s=stopping-reached if reached is not None and stopping is not None else None,
        decision_to_team_stop_request_s=stopping-first if stopping is not None else None)
    if final_leader != incumbent:
        result['new_leader_route_eta_s'] = decision['candidates'][final_leader]['duration_s']
    return result


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def wait_until(predicate, seconds, label):
    deadline, error = time.monotonic() + seconds, None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:
            error = str(exc)[:300]
        time.sleep(.15)
    raise TimeoutError(f'{label}: {error}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--run-motion', action='store_true', required=True)
    parser.add_argument('--obstacles', action='store_true', help='Use the static-cylinder APF arena')
    parser.add_argument('--algorithm', choices=['abc_swarm', 'slot_pursuit'], default='abc_swarm')
    parser.add_argument('--model-config', type=Path, help='Optional local provider config for read-only model previews')
    parser.add_argument('--ppo-source', type=Path, help='Run the frozen v5 observer with the known fleet arena grid')
    parser.add_argument('--vehicle-profile', choices=['mission_ppo_v5', 'abc_swarm'],
                        help='Explicit fleet-only kinematic comparison in the private simulation')
    parser.add_argument('--vehicle-config', type=Path,
                        help='JSON file with a measured vehicle_profile object (fleet cases only)')
    parser.add_argument('--ppo-checkpoint', type=Path, help='Retrained checkpoint instead of frozen v5')
    parser.add_argument('--ppo-checkpoint-sha256', default='', help='SHA-256 pin for --ppo-checkpoint')
    parser.add_argument('--preview-runs', type=int, default=2)
    parser.add_argument('--initial-poses', type=Path,
                        help='Optional JSON model poses for the private simulator initialization')
    parser.add_argument('--wheel-phases', type=Path,
                        help='Optional private-model wheel angles for contact regression')
    parser.add_argument('--history-registry', type=Path,
                        help='Read-only copy of a historical Mission ledger into private case storage')
    parser.add_argument('--history-memory', type=Path, help='Read-only copy of Mission memory into private case storage')
    parser.add_argument('--history-conversations', type=Path, help='Read-only copy of conversation history into private case storage')
    parser.add_argument('--cases', nargs='+', choices=['fleet_pair', 'fleet_three', 'fleet_reverse', 'fleet_handover', 'fleet_scan_loss', 'sealed_success', 'state_latency', 'success', 'obstacle_success', 'cancel', 'scan_loss', 'scan_invalid', 'runtime_crash', 'recovery', 'restart_recovery', 'zero_hold'],
                        default=['success', 'cancel', 'runtime_crash'])
    args = parser.parse_args()
    fleet = any(case.startswith('fleet_') for case in args.cases)
    if args.ppo_source and (not fleet or 'fleet_three' not in args.cases or args.algorithm != 'abc_swarm'):
        parser.error('PPO acceptance needs fleet_three and abc_swarm')
    if fleet and (not all(case.startswith('fleet_') for case in args.cases) or args.obstacles
                  or args.wheel_phases or args.initial_poses):
        parser.error('Run fleet cases together in their own open arena without pair-only options')
    binding_file = 'gazebo_fleet.json' if fleet else 'gazebo_two_robot.json'
    raw_binding = json.loads((PLUGIN / 'config' / binding_file).read_text())
    if args.vehicle_profile and args.vehicle_config:
        parser.error('Use either --vehicle-profile or --vehicle-config')
    if bool(args.ppo_checkpoint) != bool(args.ppo_checkpoint_sha256) or (args.ppo_checkpoint and not args.ppo_source):
        parser.error('--ppo-checkpoint needs --ppo-checkpoint-sha256 and --ppo-source')
    if args.vehicle_profile or args.vehicle_config:
        if not fleet:
            parser.error('--vehicle-profile/--vehicle-config requires fleet cases')
        raw_binding['vehicle_profile'] = (json.loads(args.vehicle_config.read_text()) if args.vehicle_config
                                          else args.vehicle_profile)
    from abc_formation_runtime.vehicle import vehicle_from_config
    vehicle = vehicle_from_config(raw_binding.get('vehicle_profile', 'abc_swarm'))
    vehicle_name = vehicle.name
    if 'fleet_handover' in args.cases and (not args.ppo_source or vehicle.legacy_abc or not raw_binding.get('leader_handover', False)):
        parser.error('fleet_handover requires --ppo-source, non-legacy vehicle_profile and leader_handover=true')
    if 'fleet_reverse' in args.cases and (not vehicle.leader.reverse or vehicle.legacy_abc or
            args.cases.index('fleet_reverse') == 0 or args.cases[args.cases.index('fleet_reverse')-1] != 'fleet_three'):
        parser.error('Run fleet_reverse after fleet_three with a reversing vehicle profile')
    models = ['turtlebot3_burger' + (f'_{i+1}' if i else '') for i in range(len(raw_binding['members']))]
    if 'obstacle_success' in args.cases and not args.obstacles:
        parser.error('obstacle_success requires --obstacles')
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ)
    ros_port, gazebo_port = free_port(), free_port()
    while ros_port == gazebo_port:
        gazebo_port = free_port()
    env.update(ROS_MASTER_URI=f'http://127.0.0.1:{ros_port}', GAZEBO_MASTER_URI=f'http://127.0.0.1:{gazebo_port}',
               ROS_IP='127.0.0.1', ROS_HOSTNAME='127.0.0.1',
               ROS_HOME=str(output / 'ros-home'), ROS_LOG_DIR=str(output / 'ros-logs'),
               GAZEBO_LOG_PATH=str(output / 'gazebo-logs'), GAZEBO_MODEL_DATABASE_URI='', TURTLEBOT3_MODEL='burger')
    os.environ.update({key: value for key, value in env.items() if key.startswith(('ROS_', 'GAZEBO_'))})
    summary = dict(status='running', real_hardware=False, isolated_ros_master=True, model_calls=0,
                   cases=[], gateway_processes=len(models), obstacle_arena=args.obstacles, algorithm=args.algorithm,
                   vehicle_profile=vehicle_name,
                   planning_path='public_plan_proposal_tool_with_fixture_model_response')
    algorithm = dict(factory='abc_formation_runtime.controllers.' + args.algorithm + ':create', config={})
    host = FireClawPluginHost()
    plugin_config = dict(enabled=True, local_robot_id='gazebo_turtlebot3', algorithm=algorithm)
    if args.ppo_source:
        coord = dict(placement='mission_agent', ppo_source=str(args.ppo_source.resolve()),
                     map_topic='/formation/' + raw_binding['group_id'] + '/arena_map',
                     static_map=True, torch_threads=1)
        if args.ppo_checkpoint:
            coord['checkpoint'] = str(args.ppo_checkpoint.resolve())
            coord['checkpoint_sha256'] = args.ppo_checkpoint_sha256
        plugin_config['coordinator'] = coord
    processes, logs, managers, mission_servers = [], [], [], []
    def start(name, command):
        log = (output / f'{name}.log').open('w')
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        processes.append((name, process))
        logs.append(log)
        emit('process_started', name=name, pid=process.pid)
        return process
    try:
        import rospy
        import rosnode
        import tf
        from sensor_msgs.msg import LaserScan
        from abc_formation_runtime.msg import FormationActionFeedback
        from abc_formation_runtime.protocol import Binding, PROFILE
        from abc_formation_runtime.evaluation import POLICY, column_metrics
        from gazebo_msgs.msg import ModelState, ModelStates
        from gazebo_msgs.srv import GetModelState, GetWorldProperties, SetModelState, SetModelConfiguration
        start('roscore', ['roscore', '-p', str(ros_port)])
        master = xmlrpc.client.ServerProxy(env['ROS_MASTER_URI'])
        wait_until(lambda: master.getPid('/formation_gateway_probe')[0] == 1, 25, 'private master')
        rospy.set_param('/use_sim_time', True)
        rospy.init_node('formation_gateway_probe', disable_signals=True)
        gazebo = start('gazebo', ['roslaunch', str(PLUGIN / 'launch/formation_simulation.launch'),
                                 'gui:=false', 'fleet:=' + str(fleet).lower(), 'obstacles:=' + str(args.obstacles).lower()])
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if gazebo.poll() is not None:
                raise RuntimeError('Gazebo launch exited; inspect gazebo.log')
            try:
                code, _, uri = master.lookupService('/formation_gateway_probe', '/gazebo/get_world_properties')
                if code != 1 or not uri:
                    time.sleep(.15)
                    continue
                break
            except (OSError, xmlrpc.client.Error):
                time.sleep(.15)
        else:
            raise TimeoutError('Gazebo service startup')
        world = rospy.ServiceProxy('/gazebo/get_world_properties', GetWorldProperties)
        wait_until(lambda: set(models).issubset(world().model_names), 60, 'fleet models')
        get_model = rospy.ServiceProxy('/gazebo/get_model_state', GetModelState)
        if args.wheel_phases:
            phases = json.loads(args.wheel_phases.read_text())
            if set(phases) != {'turtlebot3_burger', 'turtlebot3_burger_2'}:
                raise ValueError('Wheel phases must specify exactly the two private models')
            configure = rospy.ServiceProxy('/gazebo/set_model_configuration', SetModelConfiguration)
            for name, joints in phases.items():
                if (set(joints) != {'wheel_left_joint', 'wheel_right_joint'}
                        or any(type(value) not in (int, float) or not math.isfinite(value)
                               for value in joints.values())):
                    raise ValueError('Wheel phases require finite left/right joint angles')
                parameter = '/robot_description' if name == 'turtlebot3_burger' else '/robot2/robot_description'
                configured = configure(name, parameter, list(joints), list(joints.values()))
                assert configured.success, configured.status_message
            summary['wheel_phases'] = phases
        if args.initial_poses:
            initial = json.loads(args.initial_poses.read_text())
            if set(initial) != {'turtlebot3_burger', 'turtlebot3_burger_2'}:
                raise ValueError('Initial poses must specify exactly the two private simulator models')
            set_model = rospy.ServiceProxy('/gazebo/set_model_state', SetModelState)
            for name, pose in initial.items():
                if (set(pose) != {'x', 'y', 'yaw'} or
                        any(type(value) not in (int, float) or not math.isfinite(value) for value in pose.values())):
                    raise ValueError('Initial poses must contain finite x, y, yaw')
                message = ModelState(model_name=name, reference_frame='world')
                message.pose = get_model(name, 'world').pose
                message.pose.position.x, message.pose.position.y = pose['x'], pose['y']
                message.pose.orientation.x = message.pose.orientation.y = 0.
                message.pose.orientation.z = math.sin(pose['yaw']/2)
                message.pose.orientation.w = math.cos(pose['yaw']/2)
                response = set_model(message)
                assert response.success, response.status_message
            summary['initial_poses'] = initial
        # Fault injection changes only this test's formation scan inputs. Raw
        # Gazebo sensors and Gateway sensor discovery continue running normally.
        fault_indices = set()
        if any(case in ('scan_loss', 'scan_invalid', 'fleet_scan_loss') for case in args.cases):
            fault_indices.add(len(raw_binding['members']) - 1)
            if any(case in ('scan_loss', 'scan_invalid') for case in args.cases) and len(raw_binding['members']) > 1:
                fault_indices.add(1)
        relays, probe_subscribers, laser_faults, laser_frames = [], [], {}, {}
        for i, member in enumerate(raw_binding['members']):
            source = member['scan_topic']
            if i not in fault_indices:
                # Non-faulted robots use direct Gazebo->Runtime transport so heavy
                # harness logging/polling never shares their control sensor thread.
                emit('direct_scan_transport', member_index=i, topic=source)
                continue
            member['scan_topic'] = '/formation_probe/scan_' + str(i)
            publisher = rospy.Publisher(member['scan_topic'], LaserScan, queue_size=1)
            relays.append(publisher)
            def relay(message, index=i, target=publisher):
                if index not in laser_frames:
                    laser_frames[index] = message.header.frame_id
                    emit('laser_connected', member_index=index, frame_id=message.header.frame_id)
                fault = laser_faults.get(index)
                if fault == 'scan_loss':
                    return
                if fault == 'scan_invalid':
                    message = copy.deepcopy(message)
                    message.ranges = list(message.ranges)
                    message.ranges[0] = float('nan')
                target.publish(message)
            probe_subscribers.append(rospy.Subscriber(source, LaserScan, relay, queue_size=1))
        binding_path = output / 'test-binding.json'
        binding_path.write_text(json.dumps(raw_binding, indent=2))
        plugin_config['binding_file'] = str(binding_path)
        report = load_fireclaw_extensions(host, (PLUGIN,), mode='simulation', role='mission_agent',
            plugin_configs={'fireclaw.formation.abc-swarm': plugin_config}, services={'adapter': 'ros1'}, strict=True)
        assert report.ok
        planning_profile = deployment_profile_from_config({'id': 'formation-proof', 'mode': 'simulation'},
            role='mission_agent', default_workspace_root=output, allowed_workspace_roots=(output,))
        planning_tools = AgentToolRuntime(plugin_host=host, profile=planning_profile)
        class FixtureModel:
            def chat_completion(self, **kwargs):
                names = [tool['function']['name'] for tool in kwargs.get('tools', [])]
                if not names:
                    return ChatCompletion(content='Simulation fixture report; use the execution audit for measured results.',
                        tool_calls=[], usage=TokenUsage(0, 0, 0), model='fixture', finish_reason='stop')
                assert 'propose_joint_formation' in names
                if fleet:
                    payload = json.loads(kwargs['messages'][-1]['content'])
                    reads = payload['planning_context']['advisory'].get('agent_tool_observations', [])
                    outputs = {r['data']['tool_name']: r['data']['output'] for r in reads}
                    for name, arguments in (
                            ('list_formation_candidates', {}),
                            ('assess_formation', {k: v for k, v in target.items() if k != 'operation_id'})):
                        if name not in outputs:
                            assert name in names, names
                            return ChatCompletion(content=None, tool_calls=[ToolCall(id=name + operation,
                                name=name, arguments=arguments)], usage=TokenUsage(0, 0, 0), model='fixture',
                                finish_reason='tool_calls')
                    assert set(selected) <= set(outputs['list_formation_candidates']['eligible_ids'])
                    assert outputs['assess_formation']['eligible'], outputs
                return ChatCompletion(content=None, tool_calls=[ToolCall(id='prepare-' + operation,
                    name='propose_joint_formation', arguments=copy.deepcopy(target))],
                    usage=TokenUsage(0, 0, 0), model='fixture', finish_reason='tool_calls')
        context = ModelAwareContextManager(runtime=None, task='mission_planning',
            model_descriptor=ModelDescriptor(id='fixture', name='fixture', provider='offline',
                context_window=32768, max_tokens=4096, supports_tools=True),
            policy=ContextManagementPolicy(output_reserve_tokens=1024))
        planner = LLMMissionPlanner(provider=FixtureModel(), model_id='fixture', plugin_host=host, context_manager=context,
                                    agent_tool_runtime=planning_tools, max_output_tokens=1024)
        telemetry_lock = threading.Lock()
        telemetry = dict(operation=None, samples=[], avoidance=[0]*len(models), holds=0, last=0.)
        def count_command(_message, identity):
            with telemetry_lock:
                if telemetry['operation']:
                    telemetry['commands'][identity] += 1
                    telemetry['twists'].append((rospy.get_time(), identity, _message.linear.x, _message.angular.z))
        for i, member in enumerate(raw_binding['members']):
            if fleet:
                from geometry_msgs.msg import Twist
                probe_subscribers.append(rospy.Subscriber(member['cmd_topic'], Twist, count_command,
                                                          member['robot_id'], queue_size=10))
            endpoint = Binding(raw_binding, member['robot_id']).endpoint() + '/execute/feedback'
            def feedback(message, index=i):
                with telemetry_lock:
                    if message.feedback.operation_id == telemetry['operation']:
                        telemetry['avoidance'][index] += int(message.feedback.obstacle_avoidance_active)
                        telemetry['holds'] += int(message.feedback.formation_hold)
            probe_subscribers.append(rospy.Subscriber(endpoint, FormationActionFeedback, feedback, queue_size=10))
        def collect(message):
            now = time.monotonic()
            with telemetry_lock:
                if telemetry['operation'] is None or now - telemetry['last'] < .045:
                    return
                names = models
                if not all(name in message.name for name in names):
                    return
                values = []
                for name in names:
                    index = message.name.index(name)
                    pose, twist = message.pose[index], message.twist[index]
                    values.append(dict(x=pose.position.x, y=pose.position.y,
                        linear=math.hypot(twist.linear.x, twist.linear.y), angular=abs(twist.angular.z)))
                telemetry['samples'].append(dict(wall_time=now, ros_time=rospy.get_time(), robots=values))
                telemetry['last'] = now
        probe_subscribers.append(rospy.Subscriber('/gazebo/model_states', ModelStates, collect, queue_size=1))
        client = RobotSubagentClient(timeout_seconds=10)
        profiles, entries = [], []
        for member in raw_binding['members']:
            identity = member['robot_id']
            filename = identity + '_formation.toml'
            namespace = member['cmd_topic'].rsplit('/', 1)[0]
            data = output / identity
            data.mkdir()
            with (ROOT / 'examples/robot_profiles' / filename).open('rb') as handle:
                profile = tomllib.load(handle)
            port = free_port()
            profile['robot'].update(base_url=f'http://127.0.0.1:{port}', data_dir=str(data),
                ros1_config=str(ROOT / 'examples/ros1_configs' / (identity + '_move_base.yaml')))
            profile['deployment'] = dict(id='formation-proof', mode='simulation', output_root=str(data / 'deployments'),
                ros1=dict(distro='noetic', setup_files=['/opt/ros/noetic/setup.bash']))
            profile['plugins'] = dict(paths=[str(ROOT / 'extensions')],
                selected=['fireclaw.navigation.move-base', 'fireclaw.formation.abc-swarm'])
            profile_path = data / 'profile.toml'
            profile_path.write_text(toml_text(profile))
            profiles.append(profile_path)
            config = dict(runtime=dict(root_dir=str(ROOT)),
                deployment=dict(id='formation-proof', mode='simulation',
                    sandbox=dict(robot_agent=dict(enabled=False, workspace_root=str(data / 'workspace')))),
                robot_gateway=dict(host='127.0.0.1', port=port, profile_path=str(profile_path), dry_run=False,
                    runtime_state_path=str(data / 'runtime.sqlite3'), embodied_memory_path=str(data / 'embodied-memory.jsonl'),
                    embodied_runtime_mode='simulation'),
                robot_agent=dict(enabled=True, planner='deterministic'),
                plugins=dict(paths=[str(ROOT / 'extensions')], config={
                    'fireclaw.navigation.move-base': dict(namespace=namespace),
                    'fireclaw.perception.rgb-vlm': dict(enabled=False),
                    'fireclaw.formation.abc-swarm': dict(enabled=True, local_robot_id=identity,
                        binding_file=str(binding_path), algorithm=algorithm)}))
            config_path = data / 'gateway.toml'
            config_path.write_text(toml_text(config))
            start(identity, [sys.executable, '-m', 'fireclaw_core', 'robot-gateway', '--config', str(config_path)])
            entry = RobotRegistryEntry(robot_id=identity, base_url=profile['robot']['base_url'],
                                       capabilities=('formation', 'navigation', 'patrol', 'emergency_stop'))
            entries.append(entry)
            state = wait_until(lambda: (state if (state := client.get_state(entry)).get('robot_state', {}).get('pose') else None),
                               45, identity + ' Gateway pose')
            (data / 'initial-state.json').write_text(json.dumps(state, ensure_ascii=False, indent=2))
        nodes = rosnode.get_node_names()
        assert not any(name.startswith('/formation_') and name != '/formation_gateway_probe' for name in nodes), nodes
        summary['lazy_start_verified'] = True
        emit('gateways_ready_runtime_not_started')
        if args.model_config:
            if not 1 <= args.preview_runs <= 5:
                raise ValueError('preview-runs must be between 1 and 5')
            from verify_model_planning import verify
            summary['model_previews'] = verify(args.model_config, root=ROOT, output=output, profiles=profiles,
                binding_path=binding_path, algorithm=algorithm, runs=args.preview_runs)
            summary['model_calls'] = sum(item['model_requests'] for item in summary['model_previews'])
            assert not any(name.startswith('/formation_') and name != '/formation_gateway_probe'
                           for name in rosnode.get_node_names()), 'Model preview started a participant runtime'

        def measured():
            result = []
            for model in models:
                state = get_model(model, 'world')
                q = state.pose.orientation
                result.append(dict(x=state.pose.position.x, y=state.pose.position.y,
                    yaw=tf.transformations.euler_from_quaternion((q.x, q.y, q.z, q.w))[2],
                    linear=math.hypot(state.twist.linear.x, state.twist.linear.y), angular=abs(state.twist.angular.z)))
            return result

        def stationary():
            value = measured()
            return value if all(item['linear'] < .008 and item['angular'] < .03 for item in value) else None

        def sensor_ready(entry):
            state = client.get_state(entry)
            findings = state.get('robot_state', {}).get('sensor_diagnostics', {}).get('findings', [])
            return state if any(item.get('sensor') == 'lidar' and item.get('health_status') == 'healthy'
                                for item in findings) else None

        advice, observations, handovers, participant_states = [], [], [], {}
        if args.ppo_source:
            from std_msgs.msg import String
            from abc_formation_runtime.msg import FormationObservation, LeaderHandover, ParticipantState
            binding = host.get('service', 'fireclaw.formation.abc-swarm.backend').value.binding
            def remember_frame(msg, sender):
                observations.append(dict(operation_id=msg.operation_id, goal_digest=msg.goal_digest,
                    stamp=msg.header.stamp.to_sec(), phase=msg.phase, valid=msg.valid, sender=sender,
                    leader_id=msg.leader_id, robot_ids=list(msg.robot_ids),
                    role_order=list(msg.role_order), handover_epoch=int(msg.handover_epoch),
                    handover_locked=bool(msg.handover_locked),
                    leader_relative_slots=msg.leader_relative_slots,
                    poses=[[p.x, p.y, p.theta] for p in msg.poses],
                    linear_speeds=list(msg.linear_speeds), yaw_rates=list(msg.yaw_rates),
                    stage_elapsed_s=msg.stage_elapsed_s, mission_elapsed_s=msg.mission_elapsed_s))
            def remember_handover(msg):
                with telemetry_lock:
                    handovers.append(dict(operation_id=msg.operation_id, proposal_digest=msg.proposal_digest,
                        from_epoch=int(msg.from_epoch), handover_epoch=int(msg.handover_epoch),
                        from_leader_id=msg.from_leader_id, to_leader_id=msg.to_leader_id,
                        role_order=list(msg.role_order),
                        route_poses=[[p.x, p.y, p.theta] for p in msg.route_poses]))
            def remember_state(msg, robot_id):
                with telemetry_lock:
                    participant_states.setdefault(robot_id, []).append(dict(
                        operation_id=msg.operation_id, phase=msg.phase,
                        handover_epoch=int(msg.handover_epoch), handover_state=msg.handover_state,
                        handover_leader_id=msg.handover_leader_id,
                        handover_role_order=list(msg.handover_role_order),
                        handover_ready=bool(msg.handover_ready)))
            for robot_id in binding.robot_ids:
                probe_subscribers.append(rospy.Subscriber(binding.endpoint(robot_id) + '/observation',
                    FormationObservation, remember_frame, robot_id, queue_size=10))
                probe_subscribers.append(rospy.Subscriber(binding.endpoint(robot_id) + '/state',
                    ParticipantState, remember_state, robot_id, queue_size=20))
            probe_subscribers.append(rospy.Subscriber(binding.root + '/handover',
                LeaderHandover, remember_handover, queue_size=10))
            subscriber = rospy.Subscriber(binding.root + '/leader_advice', String,
                lambda msg: advice.append(json.loads(msg.data)), queue_size=10)
            probe_subscribers.append(subscriber)
            observer = start('ppo', ['roslaunch', str(PLUGIN / 'launch/formation_ppo.launch'),
                'python:=' + sys.executable, 'binding:=' + str(binding_path),
                'source:=' + str(args.ppo_source.resolve()), 'arena_map:=true',
                *(['checkpoint:=' + str(args.ppo_checkpoint.resolve()),
                   'checkpoint_sha256:=' + args.ppo_checkpoint_sha256] if args.ppo_checkpoint else [])])
            wait_until(lambda: subscriber.get_num_connections() or observer.poll() is not None,
                       45, 'PPO observer startup')
            assert observer.poll() is None, 'See ppo.log'
            emit('ppo_observer_started')

        for number, case in enumerate(args.cases):
            laser_faults.clear()
            time.sleep(.6)
            case_dir = output / case
            case_dir.mkdir()
            if case == 'state_latency':
                from fireclaw_core.agent.robot_registry import RobotRegistry
                from fireclaw_core.devtools.fleet_doctor import FleetDoctor

                def timed_read(entry):
                    started = time.perf_counter()
                    state = client.get_state(entry)
                    return dict(milliseconds=(time.perf_counter() - started) * 1000,
                                pose_available=state['robot_state']['pose'] is not None,
                                sensors=state['robot_state'].get('available_sensors'))

                measurements = {}
                for entry in entries:
                    reads = [timed_read(entry) for _ in range(20)]
                    # Cross the legacy whole-report cache TTL as well as the
                    # sensor freshness budget; a hot-cache-only benchmark hides
                    # the repeated blocking discovery cost.
                    time.sleep(5.2)
                    reads.append(timed_read(entry))
                    ordered = sorted(item['milliseconds'] for item in reads)
                    assert all(item['pose_available'] and 'lidar' in (item['sensors'] or []) for item in reads), reads
                    measurements[entry.robot_id] = dict(reads=reads, median_ms=ordered[len(ordered)//2],
                        p95_ms=ordered[math.ceil(.95 * len(ordered))-1], max_ms=ordered[-1])
                doctor = FleetDoctor(registry=RobotRegistry(entries), subagent_client=client)
                started = time.perf_counter()
                findings = doctor.diagnose()
                fleet_ms = (time.perf_counter() - started) * 1000
                assert doctor.summary(findings)['error_count'] == 0
                # Measure the complete Mission readiness path independently of
                # model inference, using only the private runtime stores.
                from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
                from fireclaw_core.mission.plan_artifact import PlanArtifactStore
                paths = MissionRuntimePaths(robot_registry=case_dir / 'unused.json',
                    mission_registry=case_dir / 'missions.jsonl', robot_profiles=tuple(profiles),
                    mission_memory=case_dir / 'memory.jsonl', task_registry=case_dir / 'tasks.jsonl',
                    subagent_registry=case_dir / 'subagents.jsonl', session_lineage=case_dir / 'lineage.jsonl',
                    task_flow=case_dir / 'flow.jsonl', mission_planning_audit=case_dir / 'audit.jsonl',
                    agent_loop_checkpoints=case_dir / 'loops.jsonl', embodied_runtime_mode='simulation')
                agent = build_mission_agent_from_paths(paths, operator_id='local-loopback-operator',
                    role='operator', planner=planner, subagent_client=client, resume_dispatches=False)
                gateway = MissionGateway(MissionGatewayConfig(port=0), mission_agent=agent,
                    registry=RobotRegistry(entries), subagent_client=client,
                    plan_artifact_store=PlanArtifactStore(case_dir / 'artifacts.jsonl'))
                started = time.perf_counter()
                readiness = gateway.readiness()
                readiness_ms = (time.perf_counter() - started) * 1000
                (case_dir / 'readiness.json').write_text(json.dumps(readiness, indent=2))
                # Native sample inspection without HTTP/SQLite overhead. This
                # subscriber is read-only and belongs to the private probe node.
                from fireclaw_core.ros.ros1_sensor_stream import Ros1SensorStream
                stream = Ros1SensorStream()
                stream.start()
                try:
                    wait_until(lambda: 'lidar' in stream.discover().verified_sensors(), 10, 'native sensor stream')
                    started = time.perf_counter()
                    for _ in range(500):
                        stream.discover().to_dict()
                    snapshot_ms = (time.perf_counter() - started) * 1000 / 500
                finally:
                    stream.stop()
                from std_srvs.srv import Empty
                pause = rospy.ServiceProxy('/gazebo/pause_physics', Empty)
                unpause = rospy.ServiceProxy('/gazebo/unpause_physics', Empty)
                pause()
                try:
                    time.sleep(2.3)
                    paused = [timed_read(entry) for entry in entries]
                    assert all('lidar' not in (item['sensors'] or []) for item in paused), paused
                    assert max(item['milliseconds'] for item in paused) < 1000, paused
                finally:
                    unpause()
                for entry in entries:
                    wait_until(lambda: sensor_ready(entry), 10, entry.robot_id + ' stream after unpause')
                result = dict(case=case, status='passed', robots=measurements, fleet_check_ms=fleet_ms,
                              mission_readiness_ms=readiness_ms, sensor_snapshot_mean_ms=snapshot_ms,
                              paused_samples_rejected=True, paused_state_reads=paused)
                (case_dir / 'measurements.json').write_text(json.dumps(result, indent=2))
                summary['cases'].append(result)
                emit('case_passed', case=case, fleet_check_ms=fleet_ms, mission_readiness_ms=readiness_ms,
                     sensor_snapshot_mean_ms=snapshot_ms,
                     robots={key: {name: value[name] for name in ('median_ms', 'p95_ms', 'max_ms')}
                             for key, value in measurements.items()})
                continue
            if case == 'restart_recovery':
                from datetime import datetime, timezone
                from fireclaw_core.infra.runtime_state import SqliteAuthoritativeRuntimeStore, SqliteResourceLeaseManager
                from fireclaw_core.ros.simulation_restart import observe_gazebo_instance
                from std_srvs.srv import Empty

                def stop_gateways():
                    for entry in entries:
                        process = next(process for name, process in reversed(processes)
                            if name == entry.robot_id or name.startswith(entry.robot_id + '-'))
                        if process.poll() is None:
                            os.killpg(process.pid, signal.SIGINT)
                            process.wait(timeout=25)

                def start_gateways(suffix):
                    for entry in entries:
                        start(entry.robot_id + '-' + suffix, [sys.executable, '-m', 'fireclaw_core',
                            'robot-gateway', '--config', str(output / entry.robot_id / 'gateway.toml')])
                        wait_until(lambda: client.get_health(entry), 45, entry.robot_id + ' process ready')

                def restart_world(suffix):
                    nonlocal gazebo, world, get_model
                    os.killpg(gazebo.pid, signal.SIGINT)
                    gazebo.wait(timeout=30)
                    gazebo = start('gazebo-' + suffix, ['roslaunch', str(PLUGIN / 'launch/formation_simulation.launch'),
                        'gui:=false', 'obstacles:=' + str(args.obstacles).lower()])
                    world = rospy.ServiceProxy('/gazebo/get_world_properties', GetWorldProperties)
                    wait_until(lambda: {'turtlebot3_burger', 'turtlebot3_burger_2'}.issubset(world().model_names),
                        90, 'new simulator two models')
                    get_model = rospy.ServiceProxy('/gazebo/get_model_state', GetModelState)

                old_instance = observe_gazebo_instance(robot_id=entries[0].robot_id)
                stop_gateways()
                # Seed a private interrupted runtime generation with long-lived
                # leases. No user database or live Gateway is touched.
                for entry in entries:
                    store = SqliteAuthoritativeRuntimeStore(output / entry.robot_id / 'runtime.sqlite3')
                    leases = SqliteResourceLeaseManager(store)
                    leases.acquire(robot_id=entry.robot_id,
                        resource_names=('robot_motion', 'local_navigation'), owner_id='task-private-old',
                        operation_id='task-private-old:step:1', ttl_seconds=600)
                    leases.close_admission(reason='physical_runtime_stop_unconfirmed', task_id='task-private-old',
                        closed_at=datetime.now(timezone.utc).isoformat())
                start_gateways('same-world')
                for entry in entries:
                    state = client.get_state(entry)
                    assert state['resource_admission']['admission']['closed'], state
                    assert state['simulation_startup_recovery'].get('reason_code') == 'simulation_runtime_not_restarted', state
                    (case_dir / (entry.robot_id + '-same-world.json')).write_text(json.dumps(state, indent=2))
                stop_gateways()
                restart_world('new-generation')
                new_instance = observe_gazebo_instance(robot_id=entries[0].robot_id)
                assert new_instance['runtime_id'] != old_instance['runtime_id']
                pause = rospy.ServiceProxy('/gazebo/pause_physics', Empty)
                unpause = rospy.ServiceProxy('/gazebo/unpause_physics', Empty)
                pause()
                try:
                    start_gateways('new-world-paused')
                    for entry in entries:
                        state = client.get_state(entry)
                        assert state['resource_admission']['admission']['closed'], state
                        (case_dir / (entry.robot_id + '-paused.json')).write_text(json.dumps(state, indent=2))
                finally:
                    unpause()
                for entry in entries:
                    state = wait_until(lambda: (value if not (value := client.get_state(entry))
                        ['resource_admission']['admission']['closed'] else None), 45, entry.robot_id + ' automatic recovery')
                    assert state['robot_state']['online'] and not state['emergency_stop']['active'], state
                    assert state['simulation_startup_recovery']['status'] == 'recovered', state
                    assert not state['resource_admission']['active_leases'], state
                    audit = client.get_events(entry, limit=100)
                    event = next(event for event in audit if event['type'] == 'resource_admission.recovered')
                    assert event['payload']['recovery_mode'] == 'simulation_restart'
                    assert len(event['payload']['retired_leases']) == 2
                    (case_dir / (entry.robot_id + '-automatically-ready.json')).write_text(json.dumps(state, indent=2))
                    (case_dir / (entry.robot_id + '-audit.json')).write_text(json.dumps(event, indent=2))
                assert not any(name.startswith('/formation_') and name != '/formation_gateway_probe'
                    for name in rosnode.get_node_names()), 'Startup recovery started an algorithm'
                # A subsequent *complete* simulator restart must preserve an
                # explicit operator stop. The fixture then uses normal manual
                # recovery so the next public Tool execution can be tested.
                stopped = client._request_json('POST', entries[0].base_url, '/emergency-stop',
                    dict(reason='Explicit private operator stop must survive a new simulator'))
                assert stopped['status'] == 'emergency_stopped', stopped
                stop_gateways()
                restart_world('operator-stop')
                start_gateways('operator-stop-new-world')
                state = client.get_state(entries[0])
                assert state['resource_admission']['admission']['closed'], state
                assert state['resource_admission']['admission']['source'] == 'operator_emergency', state
                (case_dir / 'operator-stop-preserved.json').write_text(json.dumps(state, indent=2))
                wait_until(stationary, 15, 'new world physically stationary')
                request = client.request_resource_admission_recovery(entries[0],
                    reason='Private fixture operator verified the explicit emergency stop')
                assert request['status'] == 'pending_confirmation', request
                recovered = client.confirm_resource_admission_recovery(entries[0],
                    request_id=request['request_id'], confirmation_phrase=request['confirmation_phrase'])
                assert recovered['status'] == 'recovered', recovered
                (case_dir / 'explicit-stop-manual-recovery.json').write_text(json.dumps(recovered, indent=2))
                outcome = dict(case=case, status='passed', same_world_gateway_restart_kept_frozen=True,
                    new_runtime_id=new_instance['runtime_id'], previous_runtime_id=old_instance['runtime_id'],
                    paused_feedback_kept_frozen=True, automatic_recovery_without_operator_phrase=True,
                    old_generation_leases_retired=True, operator_stop_survived_full_restart=True,
                    formation_process_started=False)
                summary['cases'].append(outcome)
                emit('case_finished', **outcome)
                continue
            if case == 'zero_hold':
                from geometry_msgs.msg import Twist
                publishers = [rospy.Publisher(member['cmd_topic'], Twist, queue_size=1)
                              for member in raw_binding['members']]
                samples, started = [], time.monotonic()
                try:
                    while time.monotonic() - started < 8.:
                        for publisher in publishers:
                            publisher.publish(Twist())
                        samples.append(dict(seconds=time.monotonic()-started, robots=measured()))
                        time.sleep(.05)
                finally:
                    for publisher in publishers:
                        publisher.unregister()
                (case_dir / 'measurements.json').write_text(json.dumps(samples, indent=2))
                settled = [sample for sample in samples if sample['seconds'] >= 2.]
                maxima = [dict(linear=max(sample['robots'][i]['linear'] for sample in settled),
                               angular=max(sample['robots'][i]['angular'] for sample in settled))
                          for i in range(2)]
                assert settled and all(value['linear'] < .008 and value['angular'] < .03
                                       for value in maxima), maxima
                outcome = dict(case=case, status='passed', maxima=maxima,
                               formation_process_started=False)
                summary['cases'].append(outcome)
                emit('case_finished', **outcome)
                continue
            if case == 'recovery':
                from std_srvs.srv import Empty
                for entry in entries:
                    value = client._request_json('POST', entry.base_url, '/emergency-stop',
                        dict(reason='Private simulation recovery acceptance'))
                    assert value.get('status') == 'emergency_stopped', value
                    assert client.get_resource_admission(entry)['admission']['closed']
                # Mirror the operator's restart procedure. A restart must
                # preserve the persisted freeze, while discarding the generic
                # ROS adapter's in-process emergency-stop latch. Recovery must
                # still require fresh evidence and exact operator confirmation.
                for entry in entries:
                    process = next(process for name, process in reversed(processes)
                                   if name == entry.robot_id)
                    os.killpg(process.pid, signal.SIGINT)
                    process.wait(timeout=20)
                    start(entry.robot_id + '-after-freeze', [sys.executable, '-m',
                        'fireclaw_core', 'robot-gateway', '--config',
                        str(output / entry.robot_id / 'gateway.toml')])
                    state = wait_until(lambda: (value if (value := client.get_state(entry))
                        .get('robot_state', {}).get('pose') else None), 45,
                        entry.robot_id + ' restarted Gateway pose')
                    assert state['robot_state']['online'], state
                    assert state['emergency_stop']['active'], state
                    assert state['resource_admission']['admission']['closed'], state
                    (case_dir / (entry.robot_id + '-restarted-frozen-state.json')).write_text(
                        json.dumps(state, indent=2))
                # A paused simulator cannot provide a continuous fresh stop
                # window. Requests must fail closed without a ROS-time hang.
                pause = rospy.ServiceProxy('/gazebo/pause_physics', Empty)
                unpause = rospy.ServiceProxy('/gazebo/unpause_physics', Empty)
                pause()
                try:
                    blocked = client.request_resource_admission_recovery(entries[0],
                        reason='Frozen sensor negative test')
                    assert blocked.get('status') == 'blocked', blocked
                    assert client.get_resource_admission(entries[0])['admission']['closed']
                    (case_dir / 'paused-rejected.json').write_text(json.dumps(blocked, indent=2))
                finally:
                    unpause()
                time.sleep(.8)
                recovered = []
                for entry in entries:
                    request = client.request_resource_admission_recovery(entry,
                        reason='Private fixture operator verified the stopped simulation')
                    (case_dir / (entry.robot_id + '-request.json')).write_text(json.dumps(request, indent=2))
                    assert request.get('status') == 'pending_confirmation', request
                    assert client.get_resource_admission(entry)['admission']['closed']
                    assert {row['provider_id'] for row in request['stop_evidence']['providers']} == {
                        'formation-abc-swarm', 'navigation-move-base'}
                    confirmed = client.confirm_resource_admission_recovery(entry,
                        request_id=request['request_id'], confirmation_phrase=request['confirmation_phrase'])
                    assert confirmed.get('status') == 'recovered', confirmed
                    state = client.get_state(entry)
                    assert state['robot_state']['online'], state
                    assert not state['emergency_stop']['active']
                    assert not state['resource_admission']['admission']['closed']
                    (case_dir / (entry.robot_id + '-confirmed.json')).write_text(json.dumps(confirmed, indent=2))
                    recovered.append(entry.robot_id)
                assert not any(name.startswith('/formation_') and name != '/formation_gateway_probe'
                               for name in rosnode.get_node_names()), 'Recovery started a formation participant'
                outcome = dict(case='recovery', status='passed', robot_ids=recovered,
                    restart_preserved_freeze=True,
                    paused_odometry_rejected=True, admission_closed_until_exact_confirmation=True,
                    formation_process_started=False)
                summary['cases'].append(outcome)
                emit('case_finished', **outcome)
                continue
            operation = f'formation-proof-{case}-{number}'
            team = entries[:2] if case == 'fleet_pair' else entries
            selected = [entry.robot_id for entry in team]
            if fleet:
                backend = host.get('service', 'fireclaw.formation.abc-swarm.backend').value
                if args.ppo_source and case == 'fleet_three' and backend._coordinator is not None:
                    # Import leader_switch/numpy while robots are stationary so the
                    # live coordinator probe never stalls the in-process scan relay.
                    backend._coordinator._load_ppo_modules()
                pool = wait_until(lambda: (r if len((r := backend.candidates())['eligible_ids']) == len(entries)
                                           else None), 15, 'all candidates ready')
                (case_dir / 'candidates.json').write_text(json.dumps(pool, indent=2))
                baseline = measured()
                if case in ('fleet_handover', 'fleet_scan_loss'):
                    entry_ids = [entry.robot_id for entry in entries]
                    hx = sum(math.cos(b['yaw']) for b in baseline)
                    hy = sum(math.sin(b['yaw']) for b in baseline)
                    norm = math.hypot(hx, hy) or 1.0
                    ux, uy = hx / norm, hy / norm
                    selected = sorted(
                        selected,
                        key=lambda r: -(baseline[entry_ids.index(r)]['x'] * ux
                                        + baseline[entry_ids.index(r)]['y'] * uy))
            with telemetry_lock:
                telemetry.update(operation=operation, samples=[], avoidance=[0]*len(models), holds=0, last=0.,
                                 commands={entry.robot_id: 0 for entry in entries}, twists=[])
            success_case = case in ('success', 'obstacle_success', 'sealed_success', 'fleet_pair', 'fleet_three', 'fleet_reverse', 'fleet_handover')
            target = dict(operation_id=operation, robot_ids=selected, profile_id='column_0_6m',
                          reference_goal=dict(frame_id='map', x=.2 if success_case else .8,
                                              y=-.5 if success_case else .0, yaw=0.0))
            if fleet:
                if case == 'fleet_handover':
                    rear_x = min(baseline[i]['x'] for i in range(len(team)))
                    target['reference_goal'].update(
                        x=max(-3.0, round(rear_x - 1.2, 2)), y=-.5, yaw=math.pi)
                else:
                    target['reference_goal'].update(x={'fleet_pair': -.85, 'fleet_three': .2,
                        'fleet_reverse': -.7, 'fleet_scan_loss': 1.0}[case], y=-.5)
                assessment = backend.assess(target)
                assert assessment['eligible'] and assessment['robot_ids'] == selected, assessment
            paths = MissionRuntimePaths(robot_registry=case_dir / 'unused.json', mission_registry=case_dir / 'missions.jsonl',
                robot_profiles=tuple(profiles), mission_memory=case_dir / 'mission-memory.jsonl',
                task_registry=case_dir / 'tasks.jsonl', subagent_registry=case_dir / 'subagents.jsonl',
                session_lineage=case_dir / 'lineage.jsonl', task_flow=case_dir / 'flow.jsonl',
                mission_planning_audit=case_dir / 'planning-audit.jsonl', agent_loop_checkpoints=case_dir / 'loops.jsonl',
                embodied_runtime_mode='simulation')
            if args.history_registry:
                shutil.copyfile(args.history_registry, paths.mission_registry)
            if args.history_memory:
                shutil.copyfile(args.history_memory, paths.mission_memory)
            if args.history_conversations:
                shutil.copyfile(args.history_conversations, case_dir / 'conversations.jsonl')
            mission = build_mission_agent_from_paths(paths, operator_id='local-loopback-operator', role='operator',
                planner=planner, subagent_client=client, resume_dispatches=False, source='formation_proof')
            manager = MissionRunManager(mission)
            managers.append((manager, operation))
            reference = target['reference_goal']
            command = (f'让 gazebo_turtlebot3 作为领航，gazebo_turtlebot3_2 作为跟随，'
                       f'使用 column_0_6m 编队前往 map 坐标 ({reference["x"]}, {reference["y"]})，目标朝向为 0。')
            if fleet:
                command = f'根据当前任务自主选择合适的队伍，编队前往 map 坐标 ({reference["x"]}, -0.5)，目标朝向为 {reference["yaw"]}。'
            if case == 'sealed_success':
                from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
                from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
                from fireclaw_core.mission.console_timing import ConsoleTimingRecorder
                from fireclaw_core.mission.plan_artifact import PlanArtifactStore
                from fireclaw_core.mission.runtime_identity import build_gateway_runtime_identity
                gateway = MissionGateway(MissionGatewayConfig(port=0), mission_agent=mission,
                    registry=mission.registry, subagent_client=client, mission_run_manager=manager,
                    plan_artifact_store=PlanArtifactStore(case_dir / 'artifacts.jsonl'),
                    runtime_identity=build_gateway_runtime_identity(profiles[0], configured_runtime_mode='simulation'))
                gateway.start()
                mission_servers.append(gateway)
                console = MissionGatewayClient(gateway.base_url)
                console.set_timing_sink(ConsoleTimingRecorder(case_dir / 'console-timing.jsonl'))
                started = time.perf_counter()
                preview = next(event['payload'] for event in console.stream_preview_mission(command)
                               if event['event_type'] == 'planning.result')
                summary['sealed_preview_seconds'] = time.perf_counter() - started
                console.record_timing('confirmation_prompt_started', artifact_id=preview['artifact_id'],
                                     session_id=preview['session_id'])
                time.sleep(1.0)  # Explicit fixture input delay, not server work.
                console.record_timing('confirmation_input_received', artifact_id=preview['artifact_id'],
                                     session_id=preview['session_id'], confirmed=True, duration_ms=1000.0)
                accepted = console.confirm_plan(preview, operator_confirmed=True)
                (case_dir / 'confirmation.json').write_text(json.dumps(accepted, indent=2))
                operation = accepted['mission_id']
            else:
                accepted = manager.submit(command, mission_id=operation,
                    operator=dict(operator_id='local-loopback-operator', role='operator', source='trusted_simulation_proof'), use_scheduler=True)
            assert accepted.get('status') == 'accepted', accepted
            pending, confirmed = {}, set()
            altered = active_observed = False
            status_advice = None
            coordinator_probe = None
            last_snapshot = 0
            deadline = time.monotonic() + 170
            interrupted_at = None
            trace = {}
            emit('case_started', case=case)
            while time.monotonic() < deadline:
                # Observe the scheduler's persisted projection without asking
                # MissionAgent.mission_trace() to append reconciliation writes
                # concurrently with the scheduler under test.
                current, trace = manager.get(operation), mission.mission_registry.mission_trace(operation)
                if args.ppo_source and case == 'fleet_three' and not status_advice:
                    status_advice = backend.status(operation).get('leader_advice')
                    if status_advice and coordinator_probe is None:
                        team_summary = backend.summarize_team(operation)
                        route_plan = backend.plan_routes(operation)
                        deploy_check = backend.inspect_deployment(operation)
                        if team_summary.get('status') == 'synchronized' and route_plan.get('status') == 'planned':
                            coordinator_probe = dict(
                                team_status=team_summary['status'],
                                sync_metrics=team_summary['sync_metrics'],
                                route_planning_status=route_plan['status'],
                                route_planning_timing=route_plan['timing'],
                                deployment_hardware=deploy_check['hardware'],
                                deployment_dependencies=deploy_check['dependencies'],
                                model=deploy_check['model'],
                            )
                if time.monotonic() - last_snapshot > 5:
                    (case_dir / 'live-state.json').write_text(json.dumps(dict(run=current, trace=trace), ensure_ascii=False, indent=2))
                    with telemetry_lock:
                        live_samples = list(telemetry['samples'])
                    (case_dir / 'live-samples.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in live_samples))
                    last_snapshot = time.monotonic()
                tasks = trace.get('subtasks', [])
                for task in tasks:
                    if task.get('status') == 'awaiting_confirmation' and task.get('task_id') not in confirmed:
                        entry = next(item for item in entries if item.robot_id == task['robot_id'])
                        task_trace = client.get_task_trace(entry, task['task_id'])
                        pending[task['task_id']] = (entry, task_trace.get('session_id') or operation)
                if len(pending) == len(team) and not confirmed and case != 'sealed_success':
                    assert {entry.robot_id for entry, _ in pending.values()} == set(selected)
                    first_id, (first_entry, first_session) = next(iter(pending.items()))
                    for entry in team:
                        wait_until(lambda: sensor_ready(entry), 12, entry.robot_id + ' lidar before authorization')
                    before = measured()
                    assert client.confirm_task(first_entry, first_id, session_id=first_session).get('status') == 'accepted'
                    confirmed.add(first_id)
                    time.sleep(1)
                    after = measured()
                    assert all(math.hypot(a['x'] - b['x'], a['y'] - b['y']) < .01 for a, b in zip(after, before)), 'Unpaired authorization moved a robot'
                    for task_id, (entry, session) in pending.items():
                        if task_id not in confirmed:
                            value = client.confirm_task(entry, task_id, session_id=session)
                            assert value.get('status') == 'accepted', value
                            confirmed.add(task_id)
                    emit('all_participants_confirmed', case=case, robot_ids=selected)
                motion_ready = (any(item['linear'] > .025 for item in measured()[:len(team)])
                                if case in ('fleet_handover', 'fleet_reverse') and raw_binding.get('leader_handover') and args.ppo_source
                                else all(item['linear'] > .025 for item in measured()[:len(team)]) if fleet else
                                both_robots_moving(measured()) if case in ('cancel', 'scan_loss', 'scan_invalid')
                                else any(item['linear'] > .025 for item in measured()))
                if (len(confirmed) == len(team) or case == 'sealed_success') and motion_ready:
                    if not active_observed:
                        active_observed = True
                        for entry in entries:
                            active_state = client.get_state(entry)
                            leases = active_state['resource_admission']['active_leases']
                            if entry not in team:
                                assert not leases, leases
                                continue
                            (case_dir / (entry.robot_id + '-active-state.json')).write_text(json.dumps(active_state, ensure_ascii=False, indent=2))
                            assert {item['resource_name'] for item in leases} >= {'robot_motion', 'local_navigation'}, (
                                entry.robot_id, active_state['resource_admission'])
                        emit('motion_observed_with_tasks_active', case=case, statuses=[task.get('status') for task in tasks])
                    if not success_case and not altered:
                        first_id = next(task_id for task_id, (entry, _) in pending.items() if entry.robot_id == entries[0].robot_id)
                        if case == 'cancel':
                            client.cancel_task(entries[0], first_id)
                        elif case in ('scan_loss', 'scan_invalid', 'fleet_scan_loss'):
                            laser_faults[len(team)-1] = 'scan_loss' if case == 'fleet_scan_loss' else case
                        else:
                            import hashlib
                            node_name = '/formation_' + hashlib.sha256(entries[0].robot_id.encode()).hexdigest()[:12]
                            lookup_code, _, uri = master.lookupNode('/formation_gateway_probe', node_name)
                            assert lookup_code == 1 and isinstance(uri, str)
                            code, _, pid = xmlrpc.client.ServerProxy(uri).getPid('/formation_gateway_probe')
                            assert code == 1
                            os.kill(pid, signal.SIGKILL)
                        altered = True
                        interrupted_at = time.monotonic()
                        emit('one_participant_interrupted', case=case)
                if current.get('terminal'):
                    break
                time.sleep(.15)
            else:
                manager.cancel(operation, operator=dict(operator_id='local-loopback-operator', role='operator'))
                raise TimeoutError('Formation Mission did not finish')
            (case_dir / 'mission-run.json').write_text(json.dumps(current, ensure_ascii=False, indent=2))
            (case_dir / 'mission-trace.json').write_text(json.dumps(trace, ensure_ascii=False, indent=2))
            runtime_results = {}
            for task_id, (entry, _) in pending.items():
                task_trace = client.get_task_trace(entry, task_id)
                for event in reversed(task_trace.get('events', [])):
                    if event.get('type') in ('action.succeeded', 'action.failed', 'action.cancelled', 'action.lost'):
                        runtime_results[entry.robot_id] = event.get('payload', {}).get('output', {})
                        break
                (case_dir / (entry.robot_id + '-task.json')).write_text(json.dumps(task_trace, ensure_ascii=False, indent=2))
                final_state = client.get_state(entry)
                admission = final_state['resource_admission']
                if case == 'runtime_crash':
                    assert admission['admission']['closed']
                    assert {item['resource_name'] for item in admission['active_leases']} >= {'robot_motion', 'local_navigation'}
                else:
                    assert not admission['admission']['closed'] and not admission['active_leases']
                (case_dir / (entry.robot_id + '-final-state.json')).write_text(json.dumps(final_state, ensure_ascii=False, indent=2))
            final = wait_until(stationary, 8, 'actual stationary robots')
            (case_dir / 'final-measurements.json').write_text(json.dumps(final, indent=2))
            states = [task.get('status') for task in trace.get('subtasks', [])]
            if fleet:
                with telemetry_lock:
                    twists = list(telemetry['twists'])
                (case_dir / 'commands.jsonl').write_text(''.join(json.dumps(dict(
                    stamp=t, robot_id=r, v=v, w=w)) + '\n' for t, r, v, w in twists))
                if args.ppo_source:
                    records = [x for x in advice if x['operation_id'] == target['operation_id']]
                    frames = [x for x in observations if x['operation_id'] == target['operation_id']]
                    with telemetry_lock:
                        case_handovers = [x for x in handovers if x['operation_id'] == target['operation_id']]
                        case_states = {r: [s for s in participant_states.get(r, []) if s['operation_id'] == target['operation_id']]
                                       for r in selected}
                    (case_dir / 'observations.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in frames))
                    (case_dir / 'ppo.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in records))
                    (case_dir / 'handovers.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in case_handovers))
            assert active_observed, dict(case=case, mission_status=current.get('status'), task_statuses=states)
            assert len(states) == len(team), states
            final_order = list(selected)
            if fleet and args.ppo_source and (case == 'fleet_handover' or (
                    case == 'fleet_reverse' and case_handovers)):
                assert all(case_states[r] for r in selected), case_states
                final_states = {r: case_states[r][-1] for r in selected}
                epochs = {s['handover_epoch'] for s in final_states.values()}
                leaders = {s['handover_leader_id'] for s in final_states.values()}
                orders = {tuple(s['handover_role_order']) for s in final_states.values()}
                assert len(epochs) == 1 and next(iter(epochs)) >= 1, final_states
                assert len(leaders) == 1 and next(iter(leaders)) != selected[0], final_states
                assert len(orders) == 1 and len(case_handovers) >= 1, (orders, case_handovers)
                assert all(s['handover_state'] == 'none' for s in final_states.values()), final_states
                final_order = list(next(iter(orders)))
            if success_case:
                assert current.get('status') in {'completed', 'succeeded'}, current
                assert all(status in {'completed', 'succeeded'} for status in states), states
                reference = target['reference_goal']
                entry_ids = [entry.robot_id for entry in entries]
                ordered_final = [final[entry_ids.index(r)] for r in final_order] if fleet else final[:len(team)]
                error = math.hypot(ordered_final[0]['x'] - reference['x'], ordered_final[0]['y'] - reference['y'])
                assert error <= POLICY['goal_position_tolerance_m'], error
                for front, rear in zip(ordered_final, ordered_final[1:]):
                    dx, dy = rear['x']-front['x'], rear['y']-front['y']
                    c, s = math.cos(front['yaw']), math.sin(front['yaw'])
                    final_geometry = column_metrics((c*dx+s*dy, -s*dx+c*dy, 0.), math.hypot(dx,dy))
                    assert final_geometry['formation_geometry_ok'], final_geometry
                assert len(runtime_results) == len(team) and all(
                    value.get('formation_achieved') and value.get('navigation_goal_reached')
                    and value.get('formation_process_passed') and value.get('runtime_stopped')
                    for value in runtime_results.values()), runtime_results
            else:
                assert altered and not any(status in {'running', 'completed', 'succeeded'} for status in states), states
                if case == 'cancel':
                    assert current.get('status') == 'cancelled', current.get('status')
                    assert all(status == 'cancelled' for status in states), states
                elif case in ('scan_loss', 'scan_invalid', 'fleet_scan_loss'):
                    assert all(status == 'failed' for status in states), states
                    assert current.get('status') == 'failed', current.get('status')
                    reason = 'laser_scan_invalid' if case == 'scan_invalid' else 'laser_scan_stale'
                    assert len(runtime_results) == len(team) and all(value.get('reason_code') == reason
                        and value.get('runtime_stopped') and value.get('resource_release_safe')
                        for value in runtime_results.values()), runtime_results
                elif case == 'runtime_crash':
                    assert current.get('status') == 'lost' and all(status == 'lost' for status in states), states
                error = None
            outcome = dict(case=case, status='passed', mission_status=current.get('status'),
                           task_statuses=states, final_measurements=final, leader_goal_error_m=error)
            if case == 'sealed_success':
                from datetime import datetime
                approvals, requests, timings = [], [], {}
                for entry in entries:
                    saved = json.loads((case_dir / (entry.robot_id + '-task.json')).read_text())
                    approval = next(event for event in saved['events'] if event['type'] == 'authorization.approved')
                    requested = next(event for event in saved['events'] if event['type'] == 'authorization.requested')
                    approvals.append(datetime.fromisoformat(approval['timestamp']))
                    requests.append(datetime.fromisoformat(requested['timestamp']))
                    timings[entry.robot_id] = approval['payload']['authorization_timing']
                outcome['confirmation_timing'] = accepted['confirmation_timing']
                outcome['authorization_timings'] = timings
                outcome['joint_authorization_wait_seconds'] = (max(approvals) - max(requests)).total_seconds()
            outcome['runtime_reason_codes'] = {identity: value.get('reason_code') for identity, value in runtime_results.items()}
            outcome['evaluation'] = {identity: {name: value.get(name) for name in (
                'formation_achieved', 'navigation_goal_reached', 'formation_process_passed', 'runtime_stopped',
                'formation_distance_m', 'formation_distance_error_m', 'formation_lateral_error_m',
                'formation_distance_rmse_m', 'formation_in_tolerance_ratio',
                'formation_max_excursion_seconds', 'evaluation_status')}
                for identity, value in runtime_results.items()}
            with telemetry_lock:
                samples = list(telemetry['samples'])
                outcome.update(avoidance_feedback_ticks=list(telemetry['avoidance']), formation_hold_ticks=telemetry['holds'])
                telemetry['operation'] = None
            (case_dir / 'samples.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in samples))
            assert len(samples) >= 5
            if fleet:
                outcome.update(selected=selected, commands=telemetry['commands'])
                vehicle = backend.binding.vehicle
                for _, identity, v, w in twists:
                    if case == 'fleet_handover':
                        max_f = max(vehicle.leader.forward, vehicle.follower.forward)
                        max_r = max(vehicle.leader.reverse, vehicle.follower.reverse)
                        max_w = max(vehicle.leader.yaw_rate, vehicle.follower.yaw_rate)
                        assert -max_r <= v <= max_f and abs(w) <= max_w, (identity, v, w)
                    else:
                        limits = vehicle.leader if identity == selected[0] else vehicle.follower
                        angular_limit = .6 if vehicle.legacy_abc else limits.yaw_rate
                        assert -limits.reverse <= v <= limits.forward and abs(w) <= angular_limit, (identity, v, w)
                travel = [s for s in samples if any(r['linear'] > .025 for r in s['robots'])]
                outcome.update(peak_speed_m_s=[max(s['robots'][i]['linear'] for s in samples)
                    for i in range(len(team))], travel_span_s=travel[-1]['ros_time']-travel[0]['ros_time'])
                if case == 'fleet_three' and not vehicle.legacy_abc:
                    # Same 87.5% / 75% of the configured forward limit as the v5 thresholds (.35/.30 of .40).
                    assert max(v for _, r, v, _ in twists if r == selected[0]) > .875*vehicle.leader.forward
                    assert outcome['peak_speed_m_s'][0] > .75*vehicle.leader.forward
                if case == 'fleet_reverse':
                    if args.ppo_source and raw_binding.get('leader_handover') and case_handovers:
                        assert min(v for _, r, v, _ in twists if r == final_order[0]) < -.10
                    else:
                        assert all(min(v for _, r, v, _ in twists if r == robot) < -.12 for robot in selected)
                        assert all(final[i]['x'] < baseline[i]['x']-.45 for i in range(len(team)))
                if args.ppo_source:
                    assert observer.poll() is None
                    decisions = [x for x in records if x['status'] == 'advisory']
                    if success_case and decisions:
                        outcome['timing'] = measured_timing(frames, decisions, target['reference_goal'],
                                                            vehicle, PROFILE['yaw_tolerance'])
                    assert len(team) == 3 or (not frames and not records)
                    measured_frames = {f['stamp']: f for f in frames if f['valid']}
                    outcome['ppo_valid_frames'] = len(measured_frames)
                    if case in ('fleet_three', 'fleet_handover'):
                        assert any(all(v > .025 for v in f['linear_speeds']) for f in measured_frames.values())
                        assert decisions and max(x['history_frames'] for x in decisions) >= (5 if case == 'fleet_three' else 1), records[-1:]
                        assert any(all(c['route_available'] for c in x['candidates']) for x in decisions)
                        if case == 'fleet_three':
                            assert status_advice and any(
                                all(x[k] == v for k, v in status_advice.items()) for x in decisions), status_advice
                            assert coordinator_probe is not None
                            assert coordinator_probe['deployment_dependencies']['robot_pytorch_required'] is False
                            assert coordinator_probe['route_planning_timing']['route_planning_s'] > 0
                            outcome['ppo_status_advice'] = status_advice
                            outcome['coordinator_probe'] = coordinator_probe
                        assert not backend.status(operation).get('leader_advice')
                    if case == 'fleet_handover':
                        assert any(f['handover_locked'] for f in measured_frames.values())
                        assert not frames[-1]['handover_locked']
                        assert frames[-1]['leader_id'] == final_order[0] and frames[-1]['handover_epoch'] >= 1
                        outcome['handover'] = dict(final_leader=final_order[0], final_role_order=final_order,
                            handover_proposals=len(case_handovers), final_epoch=frames[-1]['handover_epoch'])
                    for record in decisions:
                        assert record['vehicle_profile'] == vehicle_name
                        assert 50_000 <= record['model_parameters'] <= 80_000
                        assert record['timing']['route_planning_s'] > 0
                        assert record['timing']['grid_feature_s'] > 0
                        assert record['timing']['inference_s'] > 0
                        assert all(math.isclose(x, y, rel_tol=1e-6) for x, y in zip(record['limits'][:3],
                            (vehicle.leader.forward, vehicle.leader.reverse, vehicle.leader.yaw_rate)))
                        frame = measured_frames[record['stamp']]
                        assert frame['sender'] == frame['leader_id']
                        if case != 'fleet_handover' and not case_handovers:
                            assert frame['leader_id'] == selected[0] and record['leader_id'] == selected[0]
                        else:
                            assert frame['leader_id'] in selected and record['leader_id'] == frame['leader_id']
                        assert frame['robot_ids'] == selected and frame['goal_digest'] == record['goal_digest']
                        assert frame['leader_relative_slots'] == record['leader_relative_slots']
                        if case == 'fleet_reverse':
                            assert record['leader_relative_slots']
                        assert all(len(frame[key]) == 3 for key in ('poses', 'linear_speeds', 'yaw_rates'))
                        assert math.isclose(frame['stage_elapsed_s'] + record['stage_remaining_s'], 180.)
                        assert record['robot_ids'] == selected
                        assert record['input_shapes']['robot_path_occupancy'] == [3, 2, 64, 17]
                        assert [c['robot_id'] for c in record['candidates']] == selected
                        for candidate in record['candidates']:
                            if candidate['route_available']:
                                assert candidate['planning_status'] == 'planned'
                                assert candidate['slots'][candidate['robot_id']] == [0., 0.]
                                assert set(candidate['slots']) == set(selected)
                                assert candidate['path_xy'] and candidate['duration_s'] >= 0.
                            elif candidate['robot_id'] != record['leader_id']:
                                assert not candidate['allowed'] and candidate['probability'] == 0.
                        assert record['suggested_leader_id'] in {
                            c['robot_id'] for c in record['candidates'] if c['allowed']}
                    outcome.update(ppo_decisions=len(decisions), ppo_skipped=len(records)-len(decisions),
                                   ppo_max_s=max((x['computation_s'] for x in decisions), default=None))
                assert all(telemetry['commands'][r] > 0 for r in selected)
                for index, entry in enumerate(entries):
                    if entry not in team:
                        assert telemetry['commands'][entry.robot_id] == 0
                        assert all(math.hypot(s['robots'][index]['x'] - baseline[index]['x'],
                                              s['robots'][index]['y'] - baseline[index]['y']) < .01 for s in samples)
            outcome['minimum_robot_separation_m'] = min(math.hypot(a['x']-b['x'], a['y']-b['y'])
                for item in samples for a, b in combinations(item['robots'], 2))
            assert outcome['minimum_robot_separation_m'] > .34
            if args.obstacles:
                clearance = min(math.hypot(robot['x'] + 1.2, robot['y'] + .5) - .15 - .16
                                for item in samples for robot in item['robots'])
                outcome['minimum_obstacle_clearance_m'] = clearance
                assert clearance > .035, clearance
            if case == 'obstacle_success':
                deviations = [max(abs(item['robots'][i]['y'] + .5) for item in samples) for i in range(2)]
                assert all(value > .25 for value in deviations), deviations
                assert all(value > 0 for value in outcome['avoidance_feedback_ticks'])
                # Full traversal is established by final poses past the obstacle
                # and a measured recovered 0.6m column, not by a turn command.
                assert final[1]['x'] > -.5
                axle_error = math.hypot(final[1]['x'] - final[0]['x'] + .6 * math.cos(final[0]['yaw']),
                                        final[1]['y'] - final[0]['y'] + .6 * math.sin(final[0]['yaw']))
                heading_error = abs(math.atan2(math.sin(final[1]['yaw'] - final[0]['yaw']),
                                               math.cos(final[1]['yaw'] - final[0]['yaw'])))
                outcome.update(maximum_lateral_deviation_m=deviations, final_axle_error_m=axle_error,
                               final_relative_heading_error_rad=heading_error)
            if case in ('scan_loss', 'scan_invalid', 'fleet_scan_loss'):
                stops = [item for item in samples if item['wall_time'] >= interrupted_at and
                         all(robot['linear'] < .008 and robot['angular'] < .03 for robot in item['robots'])]
                assert stops and stops[0]['wall_time'] - interrupted_at < 2.5
                outcome['physical_stop_latency_s'] = stops[0]['wall_time'] - interrupted_at
            summary['cases'].append(outcome)
            emit('case_finished', **outcome)
        summary['status'] = 'passed'
    except BaseException as exc:
        summary.update(status='failed', error_type=type(exc).__name__, error=str(exc)[:3000])
        if 'telemetry' in locals():
            with telemetry_lock:
                partial = dict(operation=telemetry['operation'], samples=list(telemetry['samples']),
                               avoidance=telemetry['avoidance'], holds=telemetry['holds'])
            (output / 'partial-telemetry.json').write_text(json.dumps(partial))
        (output / 'failure.txt').write_text(traceback.format_exc())
        emit('verification_failed', error_type=type(exc).__name__, error=str(exc)[:500])
    finally:
        for gateway in mission_servers:
            gateway.stop()
        cleanup = []
        for name, process in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGINT)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
            cleanup.append(dict(name=name, pid=process.pid, returncode=process.returncode))
        for log in logs:
            log.close()
        summary['cleanup'] = cleanup
        (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        emit('finished', status=summary['status'], output_dir=str(output))
    return 0 if summary['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
