"""Offline final-report delivery; no ROS, listeners or model inference."""

from contextlib import nullcontext
import threading

import pytest

from fireclaw_core.mission import interactive
from fireclaw_core.mission.report_delivery import MissionReportDelivery


def _report(mission_id="mission-1", **extra):
    return {"mission_id": mission_id, "status": "completed", "summary": "已完成真实导航。",
            "generated_by": "llm", **extra}


def _delivery(fetch, **kwargs):
    published, notices = [], []
    delivery = MissionReportDelivery(fetch, lambda mid, report: published.append((mid, report)),
                                     notices.append, **kwargs)
    return delivery, published, notices


def test_terminal_returns_to_input_before_report_fetch_then_delivers_late_report(capsys):
    calls = []
    def fetch(mid):
        calls.append(mid)
        return _report(mid)
    delivery = MissionReportDelivery(fetch, lambda mid, report: interactive._display_final_report(
        mid, report, style=interactive._Style(enabled=False)), lambda _: None)
    class Client:
        def stream_mission_events(self, *args, **kwargs):
            yield {"event_type": "mission.completed", "payload": {"report_pending": True}}
    interactive._follow_mission_stream(Client(), "mission-1", report_delivery=delivery,
                                       style=interactive._Style(enabled=False))
    before = capsys.readouterr().out
    assert "[完成] 已完成" in before and "现在可以继续输入" in before
    report_title = "任务报告 · mission-1"
    assert report_title not in before and calls == []
    delivery.poll_once()
    after = capsys.readouterr().out
    assert report_title in after and "已完成真实导航" in after
    delivery.poll_once()
    assert calls == ["mission-1"] and capsys.readouterr().out == ""


def test_status_snapshot_terminal_also_schedules_report():
    delivery, published, _ = _delivery(lambda mid: _report(mid))
    class Client:
        def stream_mission_events(self, *args, **kwargs):
            return iter(())
        def get_mission_run_status(self, mid):
            return {"run_status": "succeeded"}
    interactive._follow_mission_stream(Client(), "mission-1", report_delivery=delivery)
    assert published == []
    delivery.poll_once()
    assert published[0][0] == "mission-1"


def test_submit_path_forwards_session_report_delivery_without_resubmission():
    submissions = []
    delivery, published, _ = _delivery(lambda mid: _report(mid))
    class Client:
        def preview_mission(self, command):
            return {"status": "preview_ready", "steps": [], "robot_ids": ["robot-1"]}
        def confirm_plan(self, preview, *, operator_confirmed):
            assert operator_confirmed
            submissions.append(preview)
            return {"status": "accepted", "mission_id": "mission-1"}
        def stream_mission_events(self, *args, **kwargs):
            yield {"event_type": "mission.completed", "payload": {"report_pending": True}}
    assert interactive._submit_and_follow(Client(), "导航任务", confirm_fn=lambda _: True,
        report_delivery=delivery, style=interactive._Style(enabled=False)) == "mission-1"
    assert published == []
    delivery.poll_once()
    assert len(published) == len(submissions) == 1


def test_ready_snapshot_is_displayed_without_background_fetch():
    delivery, published, _ = _delivery(lambda _: pytest.fail("Already have the report"))
    class Client:
        def stream_mission_events(self, *args, **kwargs):
            return iter(())
        def get_mission_run_status(self, mid):
            return {"run_status": "succeeded", "run": {"final_report": _report(mid)}}
    interactive._follow_mission_stream(Client(), "mission-1", report_delivery=delivery)
    delivery.poll_once()
    assert len(published) == 1


def test_early_ready_replay_and_repeated_follow_are_deduplicated():
    delivery, published, _ = _delivery(lambda _: pytest.fail("Already delivered"))
    class Client:
        def stream_mission_events(self, *args, **kwargs):
            yield {"event_type": "mission.report_ready", "payload": _report()}
            yield {"event_type": "mission.final_report_ready", "payload": _report()}
            yield {"event_type": "mission.completed", "payload": {}}
    for _ in range(2):
        interactive._follow_mission_stream(Client(), "mission-1", report_delivery=delivery)
    delivery.poll_once()
    assert len(published) == 1


@pytest.mark.parametrize("report", [None, {}, _report("other-mission"),
    _report(status="pending"), _report(status="not_found"), _report(status="error"),
    _report(summary=""), _report(summary=None)])
def test_missing_wrong_run_and_incomplete_reports_never_render(report):
    delivery, published, _ = _delivery(lambda _: report)
    delivery.watch("mission-1")
    delivery.poll_once()
    assert published == []


def test_temporary_disconnect_retries_only_get_and_preserves_run_ownership():
    calls = []
    def fetch(mid):
        calls.append(mid)
        if len(calls) == 1:
            raise TimeoutError("temporary disconnect")
        return _report(mid)
    delivery, published, notices = _delivery(fetch)
    assert delivery.watch("mission-1")
    assert not delivery.watch("mission-1")
    delivery.poll_once()
    assert published == [] and notices == []
    delivery.poll_once()
    assert [mid for mid, _ in published] == ["mission-1"] and calls == ["mission-1", "mission-1"]
    delivery.watch("mission-2")
    delivery.poll_once()
    assert [mid for mid, _ in published] == ["mission-1", "mission-2"]


def test_pending_budget_expiry_has_one_honest_notice_and_manual_retry_is_allowed():
    now = [0.0]
    calls = []
    delivery, published, notices = _delivery(
        lambda mid: calls.append(mid) or {"mission_id": mid, "status": "pending"},
        max_wait_seconds=5, clock=lambda: now[0],
    )
    delivery.watch("mission-1")
    delivery.poll_once()
    now[0] = 6
    delivery.poll_once()
    delivery.poll_once()
    assert len(notices) == 1 and "暂未取到" in notices[0] and "report mission-1" in notices[0]
    assert published == [] and calls == ["mission-1"]
    assert delivery.watch("mission-1")


def test_pending_and_delivered_tables_are_bounded():
    delivery, published, notices = _delivery(lambda mid: _report(mid), max_pending=1, max_delivered=2)
    assert delivery.watch("mission-1")
    assert not delivery.watch("mission-2") and len(notices) == 1
    delivery.poll_once()
    assert not delivery.watch("mission-1")
    for mid in ("mission-2", "mission-3"):
        delivery.watch(mid)
        delivery.poll_once()
    assert len(delivery._pending) == 0 and len(delivery._delivered) == 2
    assert len(published) == 3


def test_session_close_stops_owned_poller_and_suppresses_late_output():
    started, release = threading.Event(), threading.Event()
    def fetch(mid):
        started.set()
        assert release.wait(2)
        return _report(mid)
    delivery, published, notices = _delivery(fetch, poll_seconds=0.01)
    closer = None
    try:
        delivery.start()
        delivery.watch("mission-1")
        assert started.wait(1)
        closer = threading.Thread(target=delivery.close)
        closer.start()
        assert delivery._stop.wait(1)
        release.set()
        closer.join(1)
        assert not closer.is_alive() and not delivery._thread.is_alive()
        assert published == [] and notices == []
        assert not delivery.watch("mission-2")
    finally:
        release.set()
        if closer is not None:
            closer.join(2)
        delivery.close()


def test_poller_delivers_while_operator_is_entering_the_next_command(monkeypatch):
    ready, displayed = threading.Event(), threading.Event()
    published, submitted = [], []
    def publish(mid, report):
        published.append(mid)
        displayed.set()
    delivery = MissionReportDelivery(
        lambda mid: _report(mid) if ready.is_set() else {"mission_id": mid, "status": "pending"},
        publish, lambda _: None, poll_seconds=0.01,
    )
    class Client:
        def stream_mission_events(self, *args, **kwargs):
            yield {"event_type": "mission.completed", "payload": {"report_pending": True}}
    prompts = iter(["follow mission-1", "继续下一次对话", "quit"])
    def prompt(_):
        value = next(prompts)
        if value == "继续下一次对话":
            ready.set()
            assert displayed.wait(1), "Report must appear before next input is submitted"
        return value
    monkeypatch.setattr(interactive, "_operator_prompt", prompt)
    monkeypatch.setattr(interactive, "_save_console_history", lambda: None)
    monkeypatch.setattr(interactive, "_submit_and_follow", lambda c, text, **kw: submitted.append(text))
    with delivery:
        interactive._run_operator_loop(Client(), None, delivery,
            style=interactive._Style(enabled=False), show_details=False)
    assert published == ["mission-1"] and submitted == ["继续下一次对话"]
    assert not delivery._thread.is_alive()


def test_report_command_is_read_only_and_explicitly_redisplays_saved_report(monkeypatch):
    class Client:
        def get_mission_report(self, mid):
            return _report(mid)
    delivery, published, _ = _delivery(Client().get_mission_report)
    delivery.deliver("mission-1", _report())
    prompts = iter(["report mission-1", "report", "quit"])
    monkeypatch.setattr(interactive, "_operator_prompt", lambda _: next(prompts))
    monkeypatch.setattr(interactive, "_save_console_history", lambda: None)
    monkeypatch.setattr(interactive, "_submit_and_follow", lambda *a, **kw: pytest.fail("No planning or dispatch"))
    interactive._run_operator_loop(None, Client(), delivery,
        style=interactive._Style(enabled=False), show_details=False)
    assert len(published) == 2
    assert interactive.parse_builtin_command("report") == ("report", None)
    assert interactive.parse_builtin_command("report mission-1") == ("report", "mission-1")


def test_report_without_id_uses_last_submitted_mission(monkeypatch):
    queried = []
    class Client:
        def get_mission_report(self, mid):
            queried.append(mid)
            return _report(mid)
    delivery, published, _ = _delivery(Client().get_mission_report)
    prompts = iter(["执行导航", "report", "quit"])
    monkeypatch.setattr(interactive, "_operator_prompt", lambda _: next(prompts))
    monkeypatch.setattr(interactive, "_save_console_history", lambda: None)
    monkeypatch.setattr(interactive, "_submit_and_follow", lambda *a, **kw: "mission-1")
    interactive._run_operator_loop(None, Client(), delivery,
        style=interactive._Style(enabled=False), show_details=False)
    assert queried == ["mission-1"] and published[0][0] == "mission-1"


def test_run_interactive_owns_short_timeout_report_client_and_closes_it(monkeypatch):
    clients = []
    class Client:
        def __init__(self, url, **kwargs):
            clients.append(kwargs)
        def get_mission_report(self, mid):
            pytest.fail("No Mission to query")
    class Input:
        def background_output(self):
            return nullcontext()
    monkeypatch.setattr(interactive, "MissionGatewayClient", Client)
    monkeypatch.setattr(interactive, "_get_console_input", lambda: Input())
    monkeypatch.setattr(interactive, "_operator_prompt", lambda _: "quit")
    monkeypatch.setattr(interactive, "_save_console_history", lambda: None)
    interactive.run_interactive(timeout=75, api_token="fixture-token")
    assert [item["timeout"] for item in clients] == [75, 2]
    assert all(item["api_token"] == "fixture-token" for item in clients)
    assert not any(thread.name == "fireclaw-report-delivery" for thread in threading.enumerate())


def test_report_rendering_is_bounded_redacted_and_labels_fallback(capsys):
    secret = "sk-or-v1-" + "a" * 64
    report = _report(summary="真实结果\x1b[2J " + secret,
                     completed=["完成动作"], needs_attention=["检查传感器"],
                     next_operator_action="等待指令", generated_by="deterministic_fallback",
                     hidden_reasoning="never print hidden reasoning", llm_error="never print raw provider error")
    interactive._display_final_report("mission-1", report, style=interactive._Style(enabled=False))
    output = capsys.readouterr().out
    assert "真实结果" in output and "确定性报告" in output and "检查传感器" in output
    assert secret not in output and "\x1b" not in output and "never print" not in output
    interactive._display_final_report("mission-1", _report(summary="x" * 30000),
                                      style=interactive._Style(enabled=False))
    assert len(capsys.readouterr().out) < 10000
