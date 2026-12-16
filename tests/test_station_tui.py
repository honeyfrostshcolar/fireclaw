"""Station chat must be usable before pairing and unable to dispatch missions."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
from threading import Timer
from types import SimpleNamespace

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
import pytest

from fireclaw_core.infra import ai_setup, onboarding, pairing_setup, station_setup
from fireclaw_core.infra.observer_console import sensor_summary
from fireclaw_core.mission.mission_cli import build_parser, main
from fireclaw_core.mission.station_chat import StationChat
from fireclaw_core.mission.tui.station import StationObserver, StationTui

MODEL = ai_setup.Settings("https://api.invalid/v1", "fixture", "private-fixture")


def guide(root):
    return onboarding.Onboarding(build_parser().parse_args(["tui", "--runtime-root", str(root)]))


def save(root):
    ai_setup.credentials(root).set_secret(ai_setup.SECRET, json.dumps(asdict(MODEL)))


def inputs(monkeypatch, *values):
    script = iter(values)
    monkeypatch.setattr("builtins.input", lambda _: next(script))


@pytest.fixture
def requests(monkeypatch):
    requests = []

    def respond(self, **kwargs):
        assert "tools" not in kwargs
        requests.append(kwargs["messages"])
        return SimpleNamespace(content="reply-" + str(len(requests)))

    monkeypatch.setattr(ai_setup.OpenAICompatProvider, "chat_completion", respond)
    return requests


def test_exit_at_pairing_then_resume_directly(tmp_path, monkeypatch, capsys, requests):
    save(tmp_path)
    inputs(monkeypatch, "3", "", "0")
    assert guide(tmp_path).welcome() == 0
    assert not requests and not (tmp_path / "station").exists()
    text = capsys.readouterr().out
    assert "小车已选 2" not in text and "A. 先试 AI" not in text
    monkeypatch.setattr(pairing_setup, "discover", lambda **kw: pytest.fail("automatic discovery"))
    inputs(monkeypatch, "hello", "next", "/quit")
    assert guide(tmp_path).resume() == 0
    output = capsys.readouterr().out
    assert "fixture" in output and "尚未配对" in output and "上位机 1/3" not in output
    assert [msg["content"] for msg in requests[-1][1:]] == ["hello", "reply-1", "next"]
    inputs(monkeypatch, "continue", "/quit")
    assert guide(tmp_path).resume() == 0
    assert "已恢复最近 2 轮" in capsys.readouterr().out
    assert [m["content"] for m in requests[-1][1:]] == ["hello", "reply-1", "next", "reply-2", "continue"]


def test_saved_model_alone_is_enough_and_no_startup_call(tmp_path, monkeypatch, requests, capsys):
    save(tmp_path)
    inputs(monkeypatch, "/status", "/help", "/quit")
    assert guide(tmp_path).resume() == 0
    assert "fixture" in capsys.readouterr().out
    assert not requests


def test_local_controls_never_sent_to_model(tmp_path, monkeypatch, requests, capsys):
    save(tmp_path)
    plans = []
    monkeypatch.setattr(ai_setup, "preview_lines", lambda settings, command: plans.append(command) or ["dry run"])
    inputs(monkeypatch, "/bogus", "/status", "/plan", "/help", "/plan rescue", "/memory",
           "private-fixture", "sk-dummycredential", "/model bad", "go", "/quit")
    assert guide(tmp_path).resume() == 0
    assert plans == ["rescue"]
    assert len(requests) == 1 and [m["content"] for m in requests[0][1:]] == ["go"]
    assert "private-fixture" not in capsys.readouterr().out
    assert StationChat(MODEL, tmp_path).turns() == [("go", "reply-1")]
    for path in (tmp_path / "station-chat").rglob("*"):
        if path.is_file():
            assert path.stat().st_mode & 0o777 == 0o600
            content = path.read_text()
            assert "private-fixture" not in content and "dry run" not in content


def test_history_is_bounded_and_partitioned(tmp_path, requests):
    chat = StationChat(MODEL, tmp_path)
    for i in range(9):
        chat.ask(str(i))
    assert len(requests[-1]) == 14 and requests[-1][1]["content"] == "2"
    chat.new()
    assert not StationChat(MODEL, tmp_path).turns()
    chat.ask("fresh")
    assert len(requests[-1]) == 2
    assert not chat.resume("../../escape")
    assert chat.resume("default")
    assert len(StationChat(MODEL, tmp_path).turns()) == 9
    for changed in (replace(MODEL, model="different"), replace(MODEL, api_key="different"),
                    replace(MODEL, base_url="https://second.invalid/v1")):
        assert StationChat(changed, tmp_path).turns() == []
    assert StationChat(MODEL, None).turns() == []


def test_new_and_reopen_by_list_index(tmp_path, requests, monkeypatch, capsys):
    save(tmp_path)
    inputs(monkeypatch, "first", "/new", "second", "/history", "/resume 2", "third", "/quit")
    assert guide(tmp_path).resume() == 0
    assert [m["content"] for m in requests[-1][1:]] == ["first", "reply-1", "third"]
    assert "/resume" in capsys.readouterr().out


def test_unauthorized_leaves_history_unchanged(tmp_path, monkeypatch, capsys):
    save(tmp_path)

    def denied(*args, **kwargs):
        raise ai_setup.ProviderAPIError(401, "private-fixture")

    monkeypatch.setattr(ai_setup, "complete", denied)
    inputs(monkeypatch, "test", "/model", "1", "bad", "y", "0", "/quit")
    assert guide(tmp_path).resume() == 0
    output = capsys.readouterr().out
    assert output.count("HTTP 401") == 2 and "private-fixture" not in output
    assert not StationChat(MODEL, tmp_path).turns()
    assert guide(tmp_path).saved_ai() == MODEL


def test_model_change_reuses_key_and_forget_keeps_pairing_role(tmp_path, requests, monkeypatch):
    save(tmp_path)
    onboarding.remember_role(tmp_path, "station", local_only=True)
    inputs(monkeypatch, "before", "/model", "1", "other", "y", "y", "after", "/quit")
    assert guide(tmp_path).resume() == 0
    assert guide(tmp_path).saved_ai() == replace(MODEL, model="other")
    assert len(requests[-1]) == 2 and "before" not in str(requests[-1])
    inputs(monkeypatch, "/model", "3", "y", "unconfigured", "/quit")
    assert guide(tmp_path).resume() == 0
    assert guide(tmp_path).saved_ai() is None and guide(tmp_path).saved_role() == "station"
    assert len(requests) == 3


def test_explicit_tui_without_setup(monkeypatch, tmp_path, capsys, requests):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    inputs(monkeypatch, "/status", "hello", "/quit")
    assert main(["tui", "--plain", "--runtime-root", str(tmp_path)]) == 0
    assert "请先输入 /model" in capsys.readouterr().out
    assert not requests and not list(tmp_path.iterdir())


def test_paired_status_stays_out_of_context(tmp_path, monkeypatch, requests, capsys):
    save(tmp_path)
    current = guide(tmp_path)
    current.local = True
    current.connection.parent.mkdir()
    current.connection.write_text("{}")
    monkeypatch.setattr(station_setup, "station_record", lambda root: {"observer": True, "profile_sha256": "test"})
    calls = []

    def connect(root, **kw):
        calls.append(kw)
        return SimpleNamespace(robot=SimpleNamespace(robot_id="private-device"), profile_sha256="test",
                               verify=lambda: {"sensor_status": {"readings": {}, "pending": {}}})

    connect_real = station_setup.load_station_connection
    monkeypatch.setattr(station_setup, "load_station_connection", connect)
    inputs(monkeypatch, "/status", "chat", "/quit")
    assert current.station_home(plain=True) == 0
    assert "private-device" in capsys.readouterr().out and "private-device" not in str(requests)
    assert calls and all(kw == dict(observer_only=True, local_only=True) for kw in calls)
    monkeypatch.setattr(station_setup, "station_record", lambda root: {"observer": False, "profile_path": "/ignored"})
    assert not StationObserver(current).enabled
    with pytest.raises(ValueError):
        connect_real(tmp_path, observer_only=True)


def test_offline_and_old_sensor_snapshot(tmp_path, monkeypatch):
    current = guide(tmp_path)
    current.connection.parent.mkdir()
    current.connection.write_text("{}")
    monkeypatch.setattr(station_setup, "station_record", lambda root: {"observer": True})
    monkeypatch.setattr(station_setup, "load_station_connection", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
    observer = StationObserver(current)
    observer.refresh()
    assert observer.snapshot[0] == "连接中断"
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    _, hint, rows = sensor_summary({"observed_at": stamp, "readings": {"lidar": {}}, "pending": {}})
    assert "过期" in hint and not rows


def test_real_screen_title_and_secret_filter(tmp_path, requests):
    chat = StationChat(MODEL, tmp_path)
    observer = StationObserver(guide(tmp_path))
    with create_pipe_input() as pipe:
        tui = StationTui("fixture", observer, chat, input=pipe, output=DummyOutput())
        header = "".join(text for _, text in tui._header_fragments())
        assert "fixture" in header and "尚未配对" in header and "Gateway" not in header
        tui.start()
        try:
            Timer(0.2, pipe.send_text, (MODEL.api_key + "\rhello\r",)).start()
            assert tui.prompt() == "hello"
            assert "private-fixture" not in str(tui.transcript(100))
            assert list(tui._operator_history.get_strings()) == ["hello"]
        finally:
            tui.stop()


def test_lab_screen_interrupt_clears_typed_text_and_leaves_session(tmp_path, requests, monkeypatch):
    from fireclaw_core.mission import lab_contract, station_lab
    from fireclaw_core.mission.tui.station import StationConsole

    calls = []

    def call(action):
        calls.append(action)
        if action == "join":
            return {"robot_id": "1", "label": "TEST", "protocol": lab_contract.PROTOCOL}
        return {"phase": "ready"}

    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(station_lab, "sys", SimpleNamespace(stdin=tty, stdout=tty))
    monkeypatch.setattr(station_setup, "load_station_connection", lambda *args, **kwargs: object())
    monkeypatch.setattr(station_lab, "StationLabClient", lambda _: SimpleNamespace(call=call))
    console = StationConsole(guide(tmp_path), StationChat(MODEL, tmp_path), plain=True)
    with create_pipe_input() as pipe:
        tui = StationTui("fixture", console.observer, console.chat, input=pipe, output=DummyOutput())
        console.tui = tui
        tui.start()
        fallback = Timer(4, pipe.send_text, ("/back\r",))
        try:
            fallback.start()
            Timer(.2, pipe.send_text, ("未提交的任务\x03",)).start()
            assert console.command("/lab") is None
            assert calls == ["join", "status", "leave"]
            assert not tui.lab_active and not requests and not tui.buffer.text
            assert not list(tui._operator_history.get_strings())
            assert "已中断实验" in str(tui.transcript(100))
        finally:
            fallback.cancel()
            tui.stop()
