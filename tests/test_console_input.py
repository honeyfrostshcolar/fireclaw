"""Tests for the readline-backed operator console input."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fireclaw_core.mission.console_input import ConsoleInput


class _FakeReadline:
    def __init__(self) -> None:
        self.history: list[str] = []
        self.loaded_from: str | None = None
        self.saved_to: str | None = None
        self.length: int | None = None

    def read_history_file(self, path: str) -> None:
        self.loaded_from = path

    def write_history_file(self, path: str) -> None:
        self.saved_to = path

    def add_history(self, text: str) -> None:
        self.history.append(text)

    def set_history_length(self, length: int) -> None:
        self.length = length

    def get_current_history_length(self) -> int:
        return len(self.history)

    def get_history_item(self, index: int) -> str:
        return self.history[index - 1]


def test_console_input_records_nonempty_lines(monkeypatch, tmp_path: Path) -> None:
    fake = _FakeReadline()
    monkeypatch.setattr(
        "fireclaw_core.mission.console_input._load_readline",
        lambda: fake,
    )
    console = ConsoleInput(history_path=tmp_path / ".cli-history")

    assert console.history_enabled is True
    assert fake.loaded_from == str(tmp_path / ".cli-history")

    console.add("导航到 (0.63, 0.54)")
    console.add("   ")
    assert fake.history == ["导航到 (0.63, 0.54)"]

    console.save()
    assert fake.saved_to == str(tmp_path / ".cli-history")


def test_console_input_degrades_without_readline(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "fireclaw_core.mission.console_input._load_readline",
        lambda: None,
    )
    console = ConsoleInput(history_path=tmp_path / "h")
    assert console.history_enabled is False
    # Must not raise without readline.
    console.add("x")
    console.save()


def test_console_input_survives_missing_history_file(monkeypatch, tmp_path) -> None:
    fake = _FakeReadline()

    def raise_oserror(_path: str) -> None:
        raise OSError("missing")

    fake.read_history_file = raise_oserror  # type: ignore[method-assign]
    monkeypatch.setattr(
        "fireclaw_core.mission.console_input._load_readline",
        lambda: fake,
    )
    console = ConsoleInput(history_path=tmp_path / "nope")
    assert console.history_enabled is True


@pytest.mark.parametrize(("tty", "term"), [(False, "xterm-256color"), (True, "dumb")])
def test_background_output_preserves_plain_input_for_pipes_and_basic_terminals(monkeypatch, tty, term):
    monkeypatch.setenv("TERM", term)
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    monkeypatch.setattr("builtins.input", lambda _: "管道输入")
    monkeypatch.setattr("fireclaw_core.mission.console_input._load_readline", lambda: None)
    console = ConsoleInput()
    with console.background_output():
        assert console.prompt("> ") == "管道输入"
        assert console._prompt_session is None


def test_interactive_background_editor_keeps_existing_history(monkeypatch):
    from contextlib import nullcontext
    import prompt_toolkit
    import prompt_toolkit.patch_stdout

    fake = _FakeReadline()
    fake.history = ["之前的中文任务"]
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("fireclaw_core.mission.console_input._load_readline", lambda: fake)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    sessions = []
    def session(**kwargs):
        sessions.append(kwargs)
        return SimpleNamespace(prompt=lambda _: "新的中文任务")
    monkeypatch.setattr(prompt_toolkit, "PromptSession", session)
    monkeypatch.setattr(prompt_toolkit.patch_stdout, "patch_stdout", lambda **_: nullcontext())
    console = ConsoleInput()
    with console.background_output():
        assert console.prompt("> ") == "新的中文任务"
    assert console._prompt_session is None
    assert sessions[0]["history"].get_strings() == ["之前的中文任务"]
    assert fake.history == ["之前的中文任务", "新的中文任务"]


def test_background_report_preserves_partial_chinese_input_in_real_terminal():
    import os
    import select
    import subprocess
    import sys
    import time

    if sys.platform == "win32":
        pytest.skip("PTY verification requires a POSIX terminal")
    import pty

    master, slave = pty.openpty()
    trigger_read, trigger_write = os.pipe()
    script = '''
import os, sys, threading
from fireclaw_core.mission.console_input import ConsoleInput
from fireclaw_core.mission.interactive import _display_final_report, _Style

console = ConsoleInput()
def report():
    os.read(int(sys.argv[1]), 1)
    _display_final_report("mission-pty", {
        "summary": "后台任务报告已返回。", "status": "completed",
    }, style=_Style(enabled=False))
with console.background_output():
    worker = threading.Thread(target=report)
    worker.start()
    value = console.prompt("operator> ")
    worker.join(2)
print("INPUT_RESULT:" + value, flush=True)
'''
    env = {**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    process = subprocess.Popen([sys.executable, "-c", script, str(trigger_read)],
        stdin=slave, stdout=slave, stderr=slave, pass_fds=(trigger_read,), env=env)
    os.close(slave)
    os.close(trigger_read)
    captured = bytearray()
    def wait_for(text):
        expected = text.encode()
        deadline = time.monotonic() + 6
        while expected not in captured and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    captured.extend(os.read(master, 65536))
                except OSError:
                    break
        assert expected in captured, bytes(captured).decode(errors="replace")
    try:
        wait_for("operator>")
        os.write(master, "准备查看".encode())
        wait_for("准备查看")
        os.write(trigger_write, b"1")
        # This must appear while Enter has NOT been pressed yet.
        wait_for("后台任务报告已返回")
        os.write(master, "下一条\n".encode())
        wait_for("INPUT_RESULT:准备查看下一条")
        assert process.wait(timeout=3) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=3)
        os.close(master)
        os.close(trigger_write)
