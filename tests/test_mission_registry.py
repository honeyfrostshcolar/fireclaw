from fireclaw_core.mission.mission_registry import JsonlMissionRegistry, MissionRecord, MissionSubtaskRecord


def seed_registry(path, command='original'):
    registry = JsonlMissionRegistry(path)
    registry.create_mission(mission_id='m', session_id='s', command=command, created_at='2026-11-05')
    registry.record_subtask(mission_id='m', robot_id='r', task_id='t', command='run',
                            status='accepted', created_at='2026-11-05')
    return registry


def test_projection_reads_no_history_when_authority_is_unchanged(tmp_path, monkeypatch):
    registry = seed_registry(tmp_path / 'missions.jsonl')
    assert registry.get_mission('m').command == 'original'
    monkeypatch.setattr(registry, '_read_delta', lambda: (_ for _ in ()).throw(AssertionError('history reread')))
    assert registry.mission_trace('m')['status'] == 'running'


def test_external_append_is_seen_without_redecoding_history(tmp_path, monkeypatch):
    import json
    path = tmp_path / 'missions.jsonl'
    registry = seed_registry(path)
    assert registry.get_mission('m').subtasks[0].status == 'accepted'
    external = JsonlMissionRegistry(path)
    external.update_subtask(mission_id='m', robot_id='r', task_id='t',
                            status='completed', updated_at='later', result={'nested': ['safe']})
    actual = json.loads
    decoded = []

    def tracked(value, *args, **kwargs):
        decoded.append(value)
        return actual(value, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', tracked)
    assert registry.get_mission('m').subtasks[0].status == 'completed'
    assert len(decoded) == 1
    detached = registry.get_mission('m')
    detached.subtasks[0].result['nested'].append('caller mutation')
    detached.subtasks.clear()
    assert registry.get_mission('m').subtasks[0].result == {'nested': ['safe']}


def test_prefix_edit_followed_by_append_rebuilds_projection(tmp_path):
    path = tmp_path / 'missions.jsonl'
    registry = seed_registry(path)
    assert registry.get_mission('m').command == 'original'
    path.write_bytes(path.read_bytes().replace(b'original', b'modified') + b'{}\n')
    assert registry.get_mission('m').command == 'modified'


def test_replacement_truncation_and_deletion_invalidate_projection(tmp_path):
    import os
    path = tmp_path / 'missions.jsonl'
    registry = seed_registry(path)
    assert registry.get_mission('m') is not None
    replacement = seed_registry(tmp_path / 'replacement.jsonl', command='replacement')
    os.replace(replacement.path, path)
    assert registry.get_mission('m').command == 'replacement'
    path.write_text('')
    assert registry.get_mission('m') is None
    path.unlink()
    assert registry.list_missions() == []


def test_malformed_append_never_returns_old_success(tmp_path):
    import pytest
    path = tmp_path / 'missions.jsonl'
    registry = seed_registry(path)
    assert registry.get_mission('m') is not None
    with path.open('ab') as handle:
        handle.write(b'{broken\n')
    with pytest.raises(ValueError):
        registry.get_mission('m')


def test_mission_registry_creates_mission_and_records_subtask(tmp_path):
    registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")

    mission = registry.create_mission(
        mission_id="mission-1",
        session_id="operator-a",
        command="搜索二楼和三楼",
        created_at="2026-06-08T01:00:00+00:00",
    )
    registry.record_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        command="去二楼搜索",
        status="accepted",
        created_at="2026-06-08T01:00:01+00:00",
    )

    loaded = registry.get_mission("mission-1")

    assert mission == MissionRecord(
        mission_id="mission-1",
        session_id="operator-a",
        command="搜索二楼和三楼",
        status="created",
        created_at="2026-06-08T01:00:00+00:00",
        updated_at="2026-06-08T01:00:00+00:00",
        subtasks=[],
    )
    assert loaded.subtasks == [
        MissionSubtaskRecord(
            robot_id="robot-1",
            task_id="task-1",
            command="去二楼搜索",
            status="accepted",
            created_at="2026-06-08T01:00:01+00:00",
            updated_at="2026-06-08T01:00:01+00:00",
        )
    ]


def test_mission_registry_updates_subtask_status_and_projects_trace(tmp_path):
    registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    registry.create_mission(
        mission_id="mission-1",
        session_id="operator-a",
        command="搜索二楼和三楼",
        created_at="2026-06-08T01:00:00+00:00",
    )
    registry.record_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        command="去二楼搜索",
        status="accepted",
        created_at="2026-06-08T01:00:01+00:00",
    )
    registry.record_subtask(
        mission_id="mission-1",
        robot_id="robot-2",
        task_id="task-2",
        command="去三楼搜索",
        status="accepted",
        created_at="2026-06-08T01:00:02+00:00",
    )
    registry.update_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        status="succeeded",
        updated_at="2026-06-08T01:00:03+00:00",
        result={"status": "succeeded"},
    )

    trace = registry.mission_trace("mission-1")

    assert trace["mission_id"] == "mission-1"
    assert trace["status"] == "running"
    assert trace["subtask_count"] == 2
    assert trace["completed_subtask_count"] == 1
    assert trace["subtasks"][0]["status"] == "completed"
    assert trace["subtasks"][0]["result"] == {"status": "succeeded"}


def test_mission_registry_marks_mission_failed_when_any_subtask_fails(tmp_path):
    registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    registry.create_mission(
        mission_id="mission-1",
        session_id="operator-a",
        command="搜索二楼",
        created_at="2026-06-08T01:00:00+00:00",
    )
    registry.record_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        command="去二楼搜索",
        status="accepted",
        created_at="2026-06-08T01:00:01+00:00",
    )
    registry.update_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        status="failed",
        updated_at="2026-06-08T01:00:02+00:00",
        error="blocked",
    )

    assert registry.mission_trace("mission-1")["status"] == "failed"


def test_mission_registry_projects_robot_escalation_without_success(tmp_path):
    registry = JsonlMissionRegistry(tmp_path / "missions.jsonl")
    registry.create_mission(
        mission_id="mission-1",
        session_id="operator-a",
        command="搜索受困人员",
        created_at="2026-06-08T01:00:00+00:00",
    )
    registry.record_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        command="搜索受困人员",
        status="accepted",
        created_at="2026-06-08T01:00:01+00:00",
    )
    registry.update_subtask(
        mission_id="mission-1",
        robot_id="robot-1",
        task_id="task-1",
        status="escalated",
        updated_at="2026-06-08T01:00:02+00:00",
        result={"status": "escalated", "message": "需要操作员确认"},
    )

    trace = registry.mission_trace("mission-1")

    assert trace["status"] == "escalated"
    assert trace["completed_subtask_count"] == 1
    assert trace["subtasks"][0]["status"] == "escalated"
