import json
from threading import Barrier
from types import SimpleNamespace

from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.mission.console_timing import ConsoleTimingRecorder
from fireclaw_core.mission.interactive import _consume_planning_stream
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry


def test_terminal_planning_result_closes_stream_without_waiting_for_eof():
    closed = []

    def events():
        try:
            yield {'event_type': 'planning.result', 'payload': {'status': 'preview_ready'}}
            raise AssertionError('Waiting past a terminal result can delay the confirmation prompt')
        finally:
            closed.append('stream')

    monitor = SimpleNamespace(start=lambda: None, handle_event=lambda event: None,
                              stop=lambda: closed.append('monitor'))
    assert _consume_planning_stream(events(), monitor=monitor) == {'status': 'preview_ready'}
    assert closed == ['stream', 'monitor']


def test_console_timing_records_separate_send_receipt_and_server_stages(tmp_path, monkeypatch):
    client = MissionGatewayClient('http://127.0.0.1:8766')
    path = tmp_path / 'timing.jsonl'
    client.set_timing_sink(ConsoleTimingRecorder(path))
    response = {'status': 'accepted', 'mission_id': 'm', 'confirmation_timing': {
        'server_received_at': '2026-11-05T04:00:00+00:00', 'total_ms': 3.0,
        'stages_ms': {'readiness_recheck': 2.5}, 'plan_token': 'must-never-be-recorded'}}
    monkeypatch.setattr(client, '_post', lambda route, body: response)
    preview = {'artifact_id': 'a', 'plan_token': 'secret-one-use-token', 'plan_digest': 'sha256:d',
               'status_version': 1, 'session_id': 's', 'robot_ids': ['r']}
    assert client.confirm_plan(preview, operator_confirmed=True) == response
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row['event'] for row in rows] == ['confirmation_request_sent', 'confirmation_response_received']
    assert rows[-1]['server_timing']['stages_ms'] == {'readiness_recheck': 2.5}
    assert 'token' not in path.read_text()


def test_timing_sink_failure_never_blocks_authorized_submission(monkeypatch):
    client = MissionGatewayClient('http://127.0.0.1:8766')

    def fail(event):
        raise OSError('timing disk unavailable')

    client.set_timing_sink(fail)
    monkeypatch.setattr(client, '_post', lambda route, body: {'status': 'accepted'})
    preview = dict(artifact_id='a', plan_token='t', plan_digest='d', status_version=1,
                   session_id='s', robot_ids=['r'])
    assert client.confirm_plan(preview, operator_confirmed=True)['status'] == 'accepted'


def test_robot_trace_reads_are_parallel_while_registry_updates_remain_ordered(tmp_path):
    barrier = Barrier(2)

    class Client:
        def get_task_trace(self, entry, task_id):
            barrier.wait(timeout=1)
            return {'status': 'awaiting_confirmation', 'events': [], 'task_id': task_id}

    entries = [RobotRegistryEntry(robot_id=name, base_url='http://127.0.0.1:8765') for name in ['r1', 'r2']]
    ledger = JsonlMissionRegistry(tmp_path / 'missions.jsonl')
    ledger.create_mission(mission_id='m', session_id='s', command='run', created_at='now')
    for entry in entries:
        ledger.record_subtask(mission_id='m', robot_id=entry.robot_id, task_id='t-' + entry.robot_id,
                              command='run', status='running', created_at='now')
    agent = MissionAgent(registry=RobotRegistry(entries), mission_registry=ledger, subagent_client=Client())
    trace = agent.mission_trace('m')
    assert [task['robot_id'] for task in trace['subtasks']] == ['r1', 'r2']
    assert all(task['status'] == 'awaiting_confirmation' for task in trace['subtasks'])
