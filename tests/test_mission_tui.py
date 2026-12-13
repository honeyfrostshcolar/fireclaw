from __future__ import annotations

import io
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from fireclaw_core.mission import interactive, mission_cli
from fireclaw_core.mission.runtime_identity import evidence_envelope
from fireclaw_core.mission.terminal_renderer import TerminalAgentRenderer
from fireclaw_core.mission.tui.app import FireClawTui, readiness_header, run_tui_session
from fireclaw_core.mission.tui.chat_log import ChatEntry, ChatLog, cell_width, plain_text, render_entry
from fireclaw_core.mission.tui.surface import activate_surface, active_surface, deactivate_surface


def test_chat_reflows_the_same_cjk_message_at_each_width():
    message = "二楼东侧走廊实测信息持续更新，继续检查人员是否安全。" * 4
    entry = ChatEntry.make("final", "观测结果", [message])
    log = ChatLog()
    log.add(entry)
    wide = log.render(110)

    for width in (43, 19, 8, 2):
        narrow = log.render(width)
        assert len(narrow) > len(wide)
        assert all(cell_width(plain_text(line)) <= width for line in narrow)
        content = "".join(text for line in narrow for style, text in line if style == "class:body")
        assert content == message
    assert log.render(110) == wide
    assert log.entries() == [entry]


@pytest.mark.parametrize(
    ("phase", "failed", "color"),
    [("called", False, "pending"), ("ran", False, "success"), ("ran", True, "error")],
)
def test_tool_card_fits_narrow_width_and_verbose_reveals_remaining_lines(phase, failed, color):
    details = [f"观测结果 {idx}" for idx in range(20)]
    entry = ChatEntry.make("tool", "inspect_state", details, tool_phase=phase, failed=failed)
    compact = render_entry(entry, 25)
    expanded = render_entry(entry, 25, show_tool_details=True)
    assert all(cell_width(plain_text(line)) <= 25 for line in compact + expanded)
    assert f"class:tool.{color}" in compact[0][0][0]
    assert "还有" in plain_text(compact[-1])
    assert "观测结果 19" in plain_text(expanded[-1])
    assert len(expanded) > len(compact)


def test_renderer_routes_complete_entries_and_status_to_the_surface():
    stream = io.StringIO()
    renderer = TerminalAgentRenderer(stream=stream)
    renderer.render_primary_status("兼容输出", (value for value in ["单次迭代文本"]))
    assert "单次迭代文本" in stream.getvalue()
    stream.seek(0)
    stream.truncate()

    with create_pipe_input() as pipe:
        tui = FireClawTui(input=pipe, output=DummyOutput())
        activate_surface(tui)
        try:
            renderer.render_thought("状态检查中")
            renderer.render_tool_call("inspect_state", phase="ran", output="\x1b[2J观测结果")
            renderer.render_primary_status("计划预览", ["待确认"])
            renderer.render_final_response("已完成", tone="success")
            with renderer.status("正在准备") as status:
                renderer.update_status(status, "正在检查", label="规划")
                assert tui._status_label == "规划"
                assert tui._status_message == "正在检查"
            assert tui._status_label is None
        finally:
            deactivate_surface(tui)
    assert stream.getvalue() == ""
    assert [entry.kind for entry in tui.log.entries()] == ["thought", "tool", "status", "final"]
    assert tui.log.entries()[1].lines == ("Output: 观测结果",)


def test_readiness_header_uses_gateway_evidence_and_marks_stale_robot_state():
    def evidence(value, freshness="fresh"):
        return evidence_envelope(
            value, source="test", observed_at="2026-12-07T09:00:00+00:00", freshness=freshness,
        )

    snapshot = {
        "status": "ok",
        "runtime_identity": evidence({"runtime_mode": "simulation", "robot_id": "sim-1"}),
        "observations": {"admission_phase": evidence("ready")},
        "robot_readiness": [{"robot_id": "sim-1", "readiness": evidence({"status": "online"})}],
        "runtime_mode": "real",
        "phase": "offline",
    }
    assert readiness_header(snapshot) == ("仿真 · 舰队就绪 · sim-1 在线", "ok")
    snapshot["robot_readiness"][0]["readiness"] = evidence({"status": "online"}, freshness="stale")
    assert readiness_header(snapshot) == ("仿真 · 舰队就绪 · sim-1 状态未知", "warn")
    snapshot["observations"]["admission_safe_state"] = evidence("motion_blocked")
    assert readiness_header(snapshot) == ("仿真 · 运动准入已阻断 · sim-1 状态未知", "bad")
    assert readiness_header({"runtime_mode": "real", "phase": "ready"}) == ("模式未知 · 就绪状态未知", "warn")


def _wait_until(condition, description: str, timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Timed out waiting for {description}"
        time.sleep(0.01)


def test_operator_flow_discards_busy_input_and_requires_fresh_confirmation(monkeypatch, tmp_path):
    planning = threading.Event()
    release_plan = threading.Event()
    interrupted = threading.Event()
    submitted, followed, commands = [], [], []
    preview = {"status": "preview_ready", "artifact_id": "sealed-1", "steps": [], "robot_ids": ["sim-1"]}

    class Gateway:
        def __init__(self, _url, **_kwargs):
            pass

        def get_readiness(self):
            return {}

        def preview_mission(self, command):
            commands.append(command)
            if len(commands) == 1:
                planning.set()
                assert release_plan.wait(3)
            return preview

        def confirm_plan(self, plan, *, operator_confirmed):
            submitted.append((plan, operator_confirmed))
            return {"mission_id": "mission-1", "status": "accepted"}

        def stream_mission_events(self, mission_id, *, after_sequence):
            followed.append((mission_id, after_sequence))
            yield {"event_type": "mission.completed", "sequence": 1, "payload": {}}

        def get_mission_report(self, mission_id):
            return {"mission_id": mission_id, "status": "completed", "summary": "巡查演练已完成。"}

    monkeypatch.setattr(interactive, "MissionGatewayClient", Gateway)
    monkeypatch.setattr(interactive, "supports_tui", lambda: True)
    monkeypatch.setattr(interactive, "_console_input", interactive.ConsoleInput(tmp_path / "history"))
    with create_pipe_input() as pipe, ThreadPoolExecutor(max_workers=1) as worker:
        tui = FireClawTui(
            input=pipe, output=DummyOutput(), history=("yes",), interrupt_main=interrupted.set,
        )
        monkeypatch.setattr(interactive, "run_tui_session", lambda body, **opts: run_tui_session(body, tui=tui, **opts))
        session = worker.submit(mission_cli.main, ["mission"])

        def wait_prompt(mode, *, after=None):
            def visible():
                request = tui._pending
                return request is not None and request is not after and request.mode == mode and request.visible

            _wait_until(visible, mode)
            return tui._pending

        try:
            wait_prompt("operator")
            pipe.send_text("查看二楼走廊\r")
            assert planning.wait(3)
            pipe.send_text("yes\r\x03")
            assert interrupted.wait(3)
            release_plan.set()
            wait_prompt("danger")
            assert tui.buffer.text == ""
            pipe.send_text("\x1b[A\r")  # History must not supply an old confirmation.
            wait_prompt("operator")
            assert not submitted

            pipe.send_text("查看一楼走廊\r")
            wait_prompt("danger")
            pipe.send_text("yes\r")
            operator_prompt = wait_prompt("operator")
            assert submitted == [(preview, True)]
            assert followed == [("mission-1", 0)]
            pipe.send_text("report\r")
            _wait_until(lambda: any("任务报告 · mission-1" in item.title for item in tui.log.entries()), "report")
            wait_prompt("operator", after=operator_prompt)
            pipe.send_text("\x04")
            assert session.result(timeout=4) == 0
        finally:
            release_plan.set()
            tui.stop()
    assert active_surface() is None
    assert commands == ["查看二楼走廊", "查看一楼走廊"]


def test_plain_flag_keeps_the_scrollback_path(monkeypatch, capsys):
    class Gateway:
        def __init__(self, *args, **kwargs):
            pass

        def get_mission_report(self, _mission_id):
            pytest.fail("No mission was started")

    monkeypatch.setattr(interactive, "MissionGatewayClient", Gateway)
    monkeypatch.setattr(interactive, "supports_tui", lambda: True)
    monkeypatch.setattr(interactive, "_console_input", interactive.ConsoleInput())
    monkeypatch.setattr(interactive, "_operator_prompt", lambda _label: "quit")
    monkeypatch.setattr(interactive, "run_tui_session", lambda *_args, **_kwargs: pytest.fail("Entered full-screen mode"))
    assert mission_cli.main(["mission", "--plain"]) == 0
    assert "FireClaw 具身智能任务控制台" in capsys.readouterr().out


def test_follow_resumes_the_new_mission_after_interrupting_local_observation(monkeypatch):
    followed = []

    class Gateway:
        def preview_mission(self, _command):
            return {"status": "preview_ready", "steps": []}

        def confirm_plan(self, _plan, *, operator_confirmed):
            assert operator_confirmed
            return {"mission_id": "mission-recent", "status": "accepted"}

    def follow(_client, mission_id, **_kwargs):
        followed.append(mission_id)
        if len(followed) == 1:
            raise KeyboardInterrupt

    prompts = iter(["查看西侧走廊", "yes", "follow", "quit"])
    monkeypatch.setattr(interactive, "_operator_prompt", lambda *_args, **_kwargs: next(prompts))
    monkeypatch.setattr(interactive, "_follow_mission_stream", follow)
    monkeypatch.setattr(interactive, "_save_console_history", lambda: None)
    interactive._run_operator_loop(Gateway(), None, None, style=interactive._Style(False), show_details=False)
    assert followed == ["mission-recent", "mission-recent"]


@pytest.mark.skipif(os.name != "posix", reason="PTY resize requires a POSIX terminal")
def test_real_terminal_resize_reflows_dialogue_and_preserves_draft(tmp_path):
    import fcntl
    import pty
    import select
    import struct
    import subprocess
    import termios

    answer = "西侧走廊连续观测始终保留中文信息高位标记终止"
    script = f'''
from fireclaw_core.mission import interactive, mission_cli

class Gateway:
    def __init__(self, *args, **kwargs):
        pass

    def get_readiness(self):
        return {{}}

    def preview_mission(self, command):
        assert command == "查看西侧走廊"
        return {{"status": "answered", "message": {answer!r}}}

    def get_mission_report(self, mission_id):
        raise AssertionError("No mission was submitted")

interactive.MissionGatewayClient = Gateway
raise SystemExit(mission_cli.main(["mission"]))
'''
    master, slave = pty.openpty()

    def resize(columns, rows):
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    resize(108, 25)
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "TERM": "xterm-256color",
        "PROMPT_TOOLKIT_NO_CPR": "1",
        "FIRECLAW_TUI": "1",
        "NO_COLOR": "1",
    }
    for variable in ("COLUMNS", "LINES"):
        env.pop(variable, None)
    process = subprocess.Popen(
        [sys.executable, "-c", script], cwd=tmp_path, stdin=slave, stdout=slave, stderr=slave, env=env,
    )
    os.close(slave)
    output = bytearray()

    def wait_for(*parts, start=0):
        expected = tuple(part.encode() for part in parts)
        deadline = time.monotonic() + 5
        while not all(part in output[start:] for part in expected) and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    output.extend(os.read(master, 65536))
                except OSError:
                    break
        assert all(part in output[start:] for part in expected), output[start:].decode(errors="replace")

    try:
        wait_for("\x1b[?1049h", "操作员")
        os.write(master, "查看西侧走廊\r".encode())
        wait_for(answer)
        os.write(master, "未提交草稿".encode())
        wait_for("未提交草稿")
        start = len(output)
        resize(38, 18)
        # The 37-column chat leaves two cells for the response's indent.
        wait_for(answer[:17], answer[17:], "未提交草稿", start=start)
        assert answer.encode() not in output[start:]
        start = len(output)
        resize(96, 24)
        wait_for(answer, "未提交草稿", start=start)
        os.write(master, b"\x03quit\r")
        wait_for("\x1b[?1049l", "FireClaw 会话记录", start=start)
        assert process.wait(timeout=5) == 0
        assert output.index(b"\x1b[?1049l") < output.index("FireClaw 会话记录".encode())
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
