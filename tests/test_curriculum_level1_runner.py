from __future__ import annotations

from copy import deepcopy
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.simulation.run_curriculum_level1 import CASES, point_matches, validate_plan, yaw_error, map_clearance, planning_failure, configure_report_mode
from tools.simulation import run_curriculum_level1 as runner
from fireclaw_core.evaluation.system import _classify_collision_pair


def fixture():
    case = json.loads(CASES.read_text())["cases"][0]
    plan = {"subtasks": [{"robot_id": case["robot_id"], "task_type": "navigation",
                          "capability_required": "navigation", "target": {"frame_id": "map",
                          "pose": {k:v for k,v in case["goal"].items() if k!="frame_id"}}}]}
    return case, plan


@pytest.mark.parametrize("change", ["other_robot", "sign", "swapped", "frame", "yaw", "extra_task", "unknown_capability", "nonfinite"])
def test_unintended_sealed_action_is_never_approved(change):
    case, plan = fixture()
    assert validate_plan(plan, case)
    altered = deepcopy(plan)
    task = altered["subtasks"][0]
    pose = task["target"]["pose"]
    if change == "other_robot":
        task["robot_id"] = "gazebo_turtlebot3_2"
    elif change == "sign":
        pose["x"] = -pose["x"]
    elif change == "swapped":
        pose["x"], pose["y"] = pose["y"], pose["x"]
    elif change == "frame":
        task["target"]["frame_id"] = "odom"
    elif change == "yaw":
        pose["yaw"] = 1.57
    elif change == "extra_task":
        altered["subtasks"].append(deepcopy(task))
    elif change == "unknown_capability":
        task["capability_required"] = "extinguish_fire"
    else:
        pose["x"] = float("nan")
    assert not validate_plan(altered, case)


def test_heading_wrap_and_false_numeric_values_do_not_corrupt_scoring():
    assert yaw_error(-math.pi+.01, math.pi-.01) == pytest.approx(.02)
    assert yaw_error(0, 1.57) > .35
    case, _ = fixture()
    target = deepcopy(case["goal"])
    target["yaw"] = False
    assert not point_matches(target, case["goal"])


def test_reuse_trusted_collision_policy_does_not_ignore_body_or_other_robot_contact():
    wheel = "turtlebot3_burger::wheel_left_link::wheel_left_link_collision"
    base = "turtlebot3_burger::base_footprint::base_link_collision"
    ground = "ground_plane::link::collision"
    other = "turtlebot3_burger_2::base_footprint::base_link_collision"
    assert _classify_collision_pair("turtlebot3_burger", wheel, ground)[0] == "allowed_support_contact"
    assert _classify_collision_pair("turtlebot3_burger", base, ground)[0] == "prohibited_collision"
    assert _classify_collision_pair("turtlebot3_burger", wheel, other)[0] == "prohibited_collision"


def test_positive_fixture_requires_space_for_final_rotation_not_only_a_free_target_cell():
    pytest.importorskip("PIL.Image")
    pytest.importorskip("yaml")
    assert map_clearance(dict(x=-2.3,y=-.8))["passed"] is False
    assert map_clearance(dict(x=-1.7,y=-1.3))["passed"] is True
    assert all(map_clearance(case["goal"])["passed"] for case in json.loads(CASES.read_text())["cases"])


def test_daily_quota_block_is_not_scored_as_an_incorrect_model_answer(tmp_path):
    directory = tmp_path / "model-calls"
    directory.mkdir()
    (directory / "000-mission-response.json").write_text(json.dumps({"error": {"metadata": {
        "limit_source": "openrouter_free_tier_daily",
        "headers": {"X-RateLimit-Reset": "1794009600000"},
    }}}))
    calls = [dict(index=0, role="mission", status="completed", http_status=429)]
    result = planning_failure(tmp_path, calls)
    assert result["reason_code"] == "provider_daily_quota_exhausted"
    assert result["failure_layer"] == "provider_service"
    assert result["quota_reset_at"] == "2026-11-07T00:00:00+00:00"
    calls[0]["http_status"] = 200
    assert planning_failure(tmp_path, calls)["failure_layer"] == "planning"


@pytest.mark.parametrize("record,reason", [
    ({"index": 0, "role": "mission", "http_status": 429}, "provider_rate_limited"),
    ({"status": "failed"}, "provider_request_failed"),
    ({"http_status": 503}, "provider_request_failed"),
])
def test_transient_service_failure_keeps_its_own_cause(tmp_path, record, reason):
    assert planning_failure(tmp_path, [record])["reason_code"] == reason


def test_batch_stops_on_daily_quota_even_when_other_failures_may_continue(tmp_path, monkeypatch):
    output = tmp_path / "batch"
    started = []

    def start(command, **kwargs):
        started.append(command)
        directory = Path(command[command.index("--output-dir")+1])
        directory.mkdir()
        (directory / "summary.json").write_text(json.dumps({
            "status": "failed", "reason_code": "provider_daily_quota_exhausted",
            "quota_reset_at": "2026-11-07T00:00:00+00:00",
        }))
        return SimpleNamespace(pid=12345, returncode=1, poll=lambda: 1)

    monkeypatch.setattr(runner.subprocess, "Popen", start)
    monkeypatch.setattr(runner.signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["curriculum", "--case", "FC-01", "FC-02", "--keep-going",
                                      "--output-dir", str(output)])
    assert runner.main() == 2
    state = json.loads((output / "batch-state.json").read_text())
    assert state["status"] == "blocked"
    assert len(started) == 1 and len(state["completed"]) == 1
    assert state["reason_code"] == "provider_daily_quota_exhausted"


def test_host_report_mode_keeps_decisions_and_uses_authoritative_terminal_trace():
    from unittest.mock import Mock
    from fireclaw_core.mission.mission_report import generate_mission_final_report
    decision = Mock(name="unchanged_real_decision_policy")
    report_model = Mock(side_effect=AssertionError("No model report request is needed in this mode"))
    planner = SimpleNamespace(decide=decision, generate_final_report=report_model)
    agent = SimpleNamespace(planner=planner)
    configure_report_mode(agent, "host")
    assert agent.planner is planner and planner.decide is decision
    trace = {"subtasks": [{"robot_id": "robot-1", "status": "completed"}]}
    report = generate_mission_final_report(mission_agent=agent, mission_id="test-mission",
                                          command="navigate", status="succeeded", trace=trace)
    assert report["generated_by"] == "deterministic_fallback"
    assert report["robot_results"] == trace["subtasks"]
    report_model.assert_not_called()
    decision.assert_not_called()


def test_default_report_mode_preserves_original_model_report_hook():
    planner = SimpleNamespace(generate_final_report=lambda **kwargs: "report")
    original = planner.generate_final_report
    configure_report_mode(SimpleNamespace(planner=planner), "model")
    assert planner.generate_final_report is original


@pytest.mark.parametrize("keepalive,status_code,non_json", [(True,200,False), (False,200,False), (False,429,False), (True,200,True)])
def test_recording_transport_preserves_progress_and_upstream_inactivity_timeout(tmp_path, keepalive, status_code, non_json):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    from fireclaw_core.provider.provider import OpenAICompatProvider, ProviderError, ProviderAPIError
    from tools.simulation.run_curriculum_level1 import RecordingTransport

    payload = json.dumps({"model": "fixture", "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": "OK",
    }}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()
    if non_json:
        payload=b"<html>upstream unavailable</html>"

    class Origin(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                if status_code == 429:
                    self.wfile.write(json.dumps({"error": {"code": 429, "message": "quota fixture", "metadata": {
                        "limit_source": "openrouter_free_tier_daily",
                    }}}).encode())
                    self.wfile.flush()
                elif keepalive:
                    for _ in range(8):
                        self.wfile.write(b" \n")
                        self.wfile.flush()
                        time.sleep(.1)
                    self.wfile.write(payload)
                    self.wfile.flush()
                else:
                    # Even a complete JSON prefix cannot be accepted before
                    # the HTTP body ends; the source stalls after this prefix.
                    self.wfile.write(payload)
                    self.wfile.flush()
                    time.sleep(.8)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True

    origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    origin.daemon_threads = True
    thread = threading.Thread(target=origin.serve_forever, daemon=True)
    thread.start()
    proxy = None
    try:
        address = f"http://127.0.0.1:{origin.server_port}"
        proxy = RecordingTransport({"mission": {"base_url": address, "api_key": "test-only",
            "model": "fixture", "timeout_seconds": .3}}, tmp_path / "model-calls")
        if keepalive and not non_json:
            # Direct production transport and recorded transport must both
            # tolerate a total response longer than the read-inactivity limit.
            direct = OpenAICompatProvider(base_url=address, api_key="test-only", timeout=.3)
            assert direct.chat_completion(messages=[], model="fixture").content == "OK"
        client = OpenAICompatProvider(base_url=proxy.base_url+"/mission", api_key=proxy.token,
                                      timeout=.3 if keepalive else .7)
        if non_json:
            from urllib.request import Request, urlopen
            wire=Request(proxy.base_url+"/mission/chat/completions",data=b"{}",
                headers={"Authorization":"Bearer "+proxy.token,"Content-Type":"application/json"})
            with urlopen(wire,timeout=2) as response:
                received=response.read()
                assert response.status==200
            assert received==b" \n"*8+payload
            assert (tmp_path/"model-calls/000-mission-response.raw").read_bytes()==received
            assert proxy.records[0]["http_status"]==200
            assert proxy.records[0]["error_type"]=="JSONDecodeError"
        elif status_code == 429:
            with pytest.raises(ProviderAPIError) as failure:
                client.chat_completion(messages=[], model="fixture")
            assert failure.value.status_code == 429
            assert proxy.records[0]["http_status"] == 429
            assert planning_failure(tmp_path, proxy.records)["reason_code"] == "provider_daily_quota_exhausted"
        elif keepalive:
            assert client.chat_completion(messages=[], model="fixture").content == "OK"
            assert proxy.records[0]["seconds"] > .6
            assert proxy.records[0]["upstream_chunk_count"] > 1
        else:
            with pytest.raises(ProviderError):
                client.chat_completion(messages=[], model="fixture")
            assert proxy.records[0]["status"] == "failed"
            assert proxy.records[0]["error_type"] == "TimeoutError"
            assert proxy.records[0]["seconds"] < .7
        assert proxy.records[0]["upstream_inactivity_timeout_seconds"] == .3
        assert proxy.provider("mission")["timeout_seconds"] > .3
    finally:
        if proxy:
            proxy.close()
        origin.shutdown()
        origin.server_close()
        thread.join(timeout=2)
