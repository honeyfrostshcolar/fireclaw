"""Large reports remain readable without increasing transport byte limits."""
from copy import deepcopy
import json

import pytest

from fireclaw_core.agent.robot_registry import RobotRegistry
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_gateway import (
    MissionGateway, MissionGatewayConfig, _mission_report_summary_projection,
)
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient


def large_report():
    return dict(mission_id="large", status="lost", generated_by="llm",
        summary="相机已观察红色障碍；返程状态失联，无法确认停止。",
        needs_attention=True, next_operator_action="核对现场状态",
        robot_results=[dict(task_id="task-1", robot_id="robot-1", status="lost",
            result=dict(status="lost", runtime_stopped=None),
            robot_trace=dict(state=dict(actions=[dict(skill_name="capture_scene", status="succeeded",
                output=dict(event_id="image-event", image_sha256="a"*64, position_status="unknown"))]),
                events=[dict(type="action.feedback", payload=dict(debug="x"*10000)) for _ in range(500)]))])


def test_large_report_projection_preserves_outcomes_evidence_and_original():
    original = large_report()
    saved = deepcopy(original)
    assert len(json.dumps(original).encode()) > 4*1024*1024
    report = _mission_report_summary_projection(original)
    assert len(json.dumps(report, indent=2).encode()) < 128*1024
    assert report["status"] == "lost" and report["needs_attention"] is True
    assert report["summary"] == original["summary"]
    task = report["robot_results"][0]
    assert task["status"] == "lost" and task["result"]["runtime_stopped"] is None
    assert task["actions"][0]["output"]["event_id"] == "image-event"
    assert task["actions"][0]["output"]["image_sha256"] == "a"*64
    assert task["needs_attention"] is True
    assert report["robot_results_coverage"]["included_tasks"] == 1
    assert report["details_complete"] is False
    assert report["robot_results_source"] == "/missions/large/trace"
    assert original == saved


@pytest.mark.parametrize("status", ["pending", "not_found"])
def test_unready_reports_keep_original_protocol(status):
    report = dict(mission_id="pending", status=status, report_pending=True)
    assert _mission_report_summary_projection(report) == report


def test_default_client_reads_large_report_over_actual_bounded_http(monkeypatch):
    registry = RobotRegistry([])
    agent = MissionAgent(registry=registry, subagent_client=None)
    gateway = MissionGateway(MissionGatewayConfig(port=0), mission_agent=agent, registry=registry)
    original = large_report()
    monkeypatch.setattr(gateway, "get_mission_report", lambda _mission_id: original)
    gateway.start()
    try:
        client = MissionGatewayClient(gateway.base_url)
        report = client.get_mission_report("large")
        assert report["status"] == "lost" and report["generated_by"] == "llm"
        assert report["summary"] == original["summary"]
        assert report["robot_results"][0]["result"]["runtime_stopped"] is None
        assert gateway.get_mission_report("large") is original
        paths = []
        monkeypatch.setattr(client, "_get", lambda path: paths.append(path))
        client.get_mission_report("large", view="full")
        assert paths == ["/missions/large/report"]
        with pytest.raises(ValueError, match="view"):
            client.get_mission_report("large", view="unknown")
        assert len(paths) == 1
    finally:
        gateway.stop()
