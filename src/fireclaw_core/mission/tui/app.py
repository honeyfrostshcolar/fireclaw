"""Full-screen FireClaw mission console.

FireClaw counterpart of ``openclaw/src/tui/tui.ts``: a retained component
tree ``header / chat log / status / footer / editor`` rendered by
prompt_toolkit.  The chat log is re-laid-out for the current width on every
frame, so resizing the terminal never leaves deformed, hard-wrapped output.

Threading model (differs from OpenClaw because the existing Mission loop is
synchronous): the prompt_toolkit application runs in a background thread and
the existing operator loop keeps running on the main thread.  Ctrl+C while
the Agent is busy is forwarded to the main thread as SIGINT so the existing
"stop local observation; the remote mission keeps running" path is reused
unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText, StyleAndTextTuples
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import AfterInput, BeforeInput, ConditionalProcessor
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.styles import Style

from fireclaw_core.mission.terminal_renderer import sanitize_terminal_text
from fireclaw_core.mission.runtime_identity import EVIDENCE_SCHEMA_VERSION
from fireclaw_core.mission.tui.chat_log import ChatEntry, ChatLog, Line, cell_width, clip_cells
from fireclaw_core.mission.tui.icons import icon
from fireclaw_core.mission.tui.surface import activate_surface, deactivate_surface
from fireclaw_core.mission.tui.theme import build_style_rules, palette

PromptMode = Literal["operator", "answer", "danger"]
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_EXIT_CONFIRM_SECONDS = 2.0
_PROMPT_HINTS: dict[PromptMode, str] = {
    "operator": "输入任务，或 help 查看命令",
    "answer": "输入回答，或 cancel 放弃规划",
    "danger": "输入 y 或 yes 执行，Enter 默认取消",
}
_FRAME_LABELS: dict[PromptMode, str] = {"operator": "操作员", "answer": "回答追问", "danger": "安全确认"}
_EVIDENCE_ID = re.compile(r"sha256:[0-9a-f]{64}")


class TuiStartupError(RuntimeError):
    """The terminal could not start a full-screen session."""


@dataclass
class _PromptRequest:
    label: str
    mode: PromptMode
    done: threading.Event = field(default_factory=threading.Event)
    visible: bool = False
    result: str | None = None
    error: BaseException | None = None


def _main_thread_interrupt() -> None:
    ident = threading.main_thread().ident
    if ident is not None:
        if hasattr(signal, "pthread_kill"):
            signal.pthread_kill(ident, signal.SIGINT)
        else:
            signal.raise_signal(signal.SIGINT)


def supports_tui() -> bool:
    return (
        os.environ.get("FIRECLAW_TUI") != "0"
        and os.environ.get("TERM", "").lower() != "dumb"
        and threading.current_thread() is threading.main_thread()
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )


def _fresh_value(envelope: Any) -> Any:
    if (
        isinstance(envelope, Mapping)
        and envelope.get("schema_version") == EVIDENCE_SCHEMA_VERSION
        and envelope.get("freshness") == "fresh"
        and isinstance(envelope.get("source"), str) and envelope["source"].strip()
        and isinstance(envelope.get("observed_at"), str) and envelope["observed_at"].strip()
        and isinstance(envelope.get("evidence_id"), str) and _EVIDENCE_ID.fullmatch(envelope["evidence_id"])
    ):
        return envelope.get("value")
    return None


def readiness_header(snapshot: dict[str, Any]) -> tuple[str, str]:
    """Summarise the latest Gateway evidence for display in the terminal."""

    identity = _fresh_value(snapshot.get("runtime_identity"))
    identity = identity if isinstance(identity, Mapping) else {}
    runtime = str(identity.get("runtime_mode") or "")
    robot_id = identity.get("robot_id")
    observations = snapshot.get("observations")
    observations = observations if isinstance(observations, Mapping) else {}
    phase = str(_fresh_value(observations.get("admission_phase")) or "").lower()
    safe_state = _fresh_value(observations.get("admission_safe_state"))
    readiness, tone = {
        "ready": ("舰队就绪", "ok"),
        "blocked": ("准入受阻", "bad"),
        "degraded": ("舰队降级", "warn"),
        "offline": ("舰队离线", "bad"),
    }.get(phase, ("就绪状态未知", "warn"))
    if safe_state == "motion_blocked":
        readiness, tone = "运动准入已阻断", "bad"

    mode = {"simulation": "仿真", "real": "真机"}.get(runtime, "模式未知")
    parts = [mode, readiness]
    robot_status = None
    if isinstance(robot_id, str) and robot_id.strip():
        robots = snapshot.get("robot_readiness")
        for robot in robots if isinstance(robots, list) else ():
            if isinstance(robot, Mapping) and robot.get("robot_id") == robot_id:
                value = _fresh_value(robot.get("readiness"))
                if isinstance(value, Mapping):
                    robot_status = value.get("status")
                break
        status_label = {"online": "在线", "offline": "离线", "disabled": "停用"}.get(str(robot_status), "状态未知")
        parts.append(f"{robot_id} {status_label}")
    if robot_status == "offline":
        tone = "bad"
    elif tone == "ok" and (mode == "模式未知" or robot_status != "online" or snapshot.get("status") != "ok"):
        tone = "warn"
    return " · ".join(parts), tone


class _ChatControl(UIControl):
    """Renders exactly the visible slice of the chat log plus a scrollbar."""

    def __init__(self, tui: "FireClawTui") -> None:
        self._tui = tui
        self._last_width = 0
        self._last_total = 0
        self._last_unseen = 0

    def is_focusable(self) -> bool:
        return False

    def create_content(self, width: int, height: int | None) -> UIContent:
        tui = self._tui
        height = max(1, height or 1)
        text_width = max(1, width - 1)
        lines = tui.log.render(text_width)
        total = len(lines)
        max_offset = max(0, total - height)
        with tui._lock:
            if tui._scroll_offset and tui._unseen > self._last_unseen and self._last_width == text_width:
                tui._scroll_offset += max(0, total - self._last_total)
            tui._scroll_offset = min(tui._scroll_offset, max_offset)
            if tui._scroll_offset == 0:
                tui._unseen = 0
            tui._chat_height = height
            start = max(0, total - height - tui._scroll_offset)
            self._last_unseen = tui._unseen
        self._last_width, self._last_total = text_width, total
        visible = lines[start : start + height]

        thumb: range = range(0)
        if total > height:
            size = max(1, round(height * height / total))
            top = round((height - size) * start / max(1, max_offset))
            thumb = range(top, top + size)

        rendered: list[Line] = []
        for row in range(height):
            line = list(visible[row]) if row < len(visible) else []
            used = sum(cell_width(text) for _, text in line)
            if used < text_width:
                line.append(("", " " * (text_width - used)))
            if width > 1 and total > height:
                line.append(("class:scrollbar.button" if row in thumb else "class:scrollbar.background", " "))
            rendered.append(line)

        return UIContent(
            get_line=lambda index: rendered[index] if index < len(rendered) else [],
            line_count=len(rendered),
            cursor_position=Point(0, 0),
            show_cursor=False,
        )

    def mouse_handler(self, mouse_event: Any) -> Any:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self._tui.scroll(3)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self._tui.scroll(-3)
            return None
        return NotImplemented


class FireClawTui:
    """Full-screen operator console; also the active :class:`ChatSurface`."""

    interrupt_notice = "正在停止本地观察；已下发的任务可继续执行。"
    disconnect_notice = "全屏界面已断开；已下发的任务可继续执行。"

    def __init__(
        self,
        *,
        server_url: str = "",
        show_details: bool = False,
        history: Iterable[str] = (),
        input: Input | None = None,
        output: Output | None = None,
        interrupt_main: Callable[[], None] | None = None,
        environ: dict[str, str] | None = None,
        mouse_support: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.log = ChatLog(show_tool_details=show_details)
        self._gateway_host = sanitize_terminal_text(urlparse(server_url).netloc.rsplit("@", 1)[-1])
        self.show_details = show_details
        self._clock = clock
        self._interrupt_main = interrupt_main or _main_thread_interrupt
        self.style = Style.from_dict(build_style_rules(palette(environ)))
        self._lock = threading.RLock()
        self._pending: _PromptRequest | None = None
        self._status_label: str | None = None
        self._status_message = ""
        self._busy_since = self._clock()
        self._scroll_offset = 0
        self._chat_height = 20
        self._unseen = 0
        self._exit_armed_at: float | None = None
        self._header_meta = ("连接 Gateway", "warn")
        self.mission_id: str | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._startup_error: Exception | None = None
        self._closed = False

        self._operator_history = InMemoryHistory()
        self._confirmation_history = InMemoryHistory()
        for item in history:
            if item and item.strip():
                self._operator_history.append_string(item)
        self.buffer = Buffer(
            multiline=False,
            history=self._operator_history,
            read_only=Condition(lambda: self._pending is None or not self._pending.visible),
            name="operator-input",
        )
        self.log.subscribe(self._on_log_change)
        depth = ColorDepth.from_env()
        if depth is None and os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}:
            depth = ColorDepth.DEPTH_24_BIT
        self.app: Application[None] = Application(
            layout=Layout(self._build_root(), focused_element=self._input_window),
            key_bindings=self._build_key_bindings(),
            style=self.style,
            full_screen=True,
            color_depth=depth,
            mouse_support=Condition(lambda: mouse_support),
            terminal_size_polling_interval=0.2,
            input=input,
            output=output,
            erase_when_done=True,
            after_render=self._after_render,
        )

    # ----------------------------------------------------------------- layout
    def _build_root(self) -> HSplit:
        header = Window(FormattedTextControl(self._header_fragments), style="class:header", height=1)
        self._chat_window = Window(_ChatControl(self), wrap_lines=False, always_hide_cursor=True)
        status = Window(FormattedTextControl(self._status_fragments), height=1, style="class:status")
        footer = Window(FormattedTextControl(self._footer_fragments), height=1, style="class:footer")
        self._input_window = Window(
            BufferControl(
                buffer=self.buffer,
                input_processors=[
                    BeforeInput([("class:frame.label", f"{icon('operator')} ")]),
                    ConditionalProcessor(
                        AfterInput(self._placeholder_fragments),
                        filter=Condition(lambda: not self.buffer.text),
                    ),
                ],
            ),
            height=Dimension(min=1, max=4),
            dont_extend_height=True,
            wrap_lines=True,
            style="class:input",
        )
        border = "class:frame.border"
        frame = HSplit(
            [
                VSplit(
                    [
                        Window(char="╭", width=1, height=1, style=border),
                        Window(char="─", width=1, height=1, style=border),
                        Window(
                            FormattedTextControl(self._frame_title),
                            height=1,
                            dont_extend_width=True,
                        ),
                        Window(char="─", height=1, style=border),
                        Window(char="╮", width=1, height=1, style=border),
                    ],
                    height=1,
                ),
                VSplit(
                    [
                        Window(char="│", width=1, style=border),
                        self._input_window,
                        Window(char="│", width=1, style=border),
                    ]
                ),
                VSplit(
                    [
                        Window(char="╰", width=1, height=1, style=border),
                        Window(char="─", height=1, style=border),
                        Window(char="╯", width=1, height=1, style=border),
                    ],
                    height=1,
                ),
            ],
            style=self._frame_style,
        )
        return HSplit([header, self._chat_window, status, footer, frame])

    # ---------------------------------------------------------- fragment fns
    def _header_fragments(self) -> StyleAndTextTuples:
        width = self.app.output.get_size().columns
        fragments: StyleAndTextTuples = [
            ("class:header.bar", " "),
            ("class:header.brand", " FireClaw "),
        ]
        text, tone = self._header_meta
        state = f"{icon('info')} {text} "
        if width >= 58:
            fragments.append(("class:header.sub", "Mission Console "))
        left_width = sum(cell_width(item[1]) for item in fragments)
        host = f"Gateway {self._gateway_host}  " if self._gateway_host else ""
        if width < left_width + cell_width(host + state) + 1:
            host = ""
        state = clip_cells(state, width - left_width - 1)
        gap = max(0, width - left_width - cell_width(host + state))
        fragments.extend([
            ("class:header", " " * gap),
            ("class:header.meta", host),
            (f"class:header.{tone}", state),
        ])
        return fragments

    def _placeholder_fragments(self) -> StyleAndTextTuples:
        pending = self._pending
        hint = _PROMPT_HINTS[pending.mode] if pending is not None else "Ctrl+C 停止本地观察"
        return [("class:input.placeholder", clip_cells(hint, self.app.output.get_size().columns - 5))]

    def _frame_title(self) -> StyleAndTextTuples:
        pending = self._pending
        label = (pending.label or _FRAME_LABELS[pending.mode]) if pending is not None else "等待 Agent"
        width = self.app.output.get_size().columns
        return [("class:frame.label", f" {clip_cells(label, width - 5)} ")]

    def _frame_style(self) -> str:
        pending = self._pending
        if pending is None:
            return "class:input-frame.busy"
        if pending.mode == "danger":
            return "class:input-frame.danger"
        if pending.mode == "answer":
            return "class:input-frame.answer"
        return "class:input-frame"

    def _status_fragments(self) -> StyleAndTextTuples:
        with self._lock:
            label, message = self._status_label, self._status_message
            scrolled, unseen = self._scroll_offset > 0, self._unseen
        fragments: StyleAndTextTuples = [("class:status", " ")]
        if scrolled:
            note = f"{unseen} 条新消息 · End 回到底部" if unseen else "End 回到底部"
            fragments.append(("class:footer.alert", note + "   "))
        if label is not None or self._pending is None:
            now = self._clock()
            frame = _SPINNER[int(now * 10) % len(_SPINNER)]
            fragments += [
                ("class:status.spinner", frame + " "),
                ("class:status.label", label or "Agent 处理中"),
                ("class:status", f" · {message}" if message else f" · {now - self._busy_since:.1f} 秒"),
            ]
        elif self._pending.mode == "danger":
            fragments.append(("class:status.prompt", f"{icon('warning')} 计划尚未下发"))
        elif self.mission_id:
            mission_id = sanitize_terminal_text(self.mission_id).replace("\n", " ")
            fragments.append(("class:status.idle", f"最近任务 {mission_id}"))
        return fragments

    def _footer_fragments(self) -> StyleAndTextTuples:
        if self._exit_armed_at is not None and self._clock() - self._exit_armed_at < _EXIT_CONFIRM_SECONDS:
            return [("class:footer.alert", " 再按一次 Ctrl+C 退出控制台（或输入 quit）")]
        width = self.app.output.get_size().columns
        keys = [
            ("Enter", "发送"),
            ("Ctrl+C", "中断/清空"),
            ("PgUp/PgDn", "翻页"),
            ("Ctrl+D", "退出"),
            ("↑/↓", "历史"),
        ]
        if width < 66:
            keys = [("PgUp/PgDn", "翻页"), ("Ctrl+C", "中断"), ("Ctrl+D", "退出")]
        fragments: StyleAndTextTuples = []
        used = 0
        for key, description in keys:
            gap = "  " if used else " "
            used += cell_width(gap + key + " " + description)
            if used > width:
                break
            fragments += [("class:footer", gap), ("class:footer.key", key), ("class:footer", f" {description}")]
        if self.show_details and used + cell_width("   详情模式") <= width:
            fragments.append(("class:footer", "   详情模式"))
        return fragments

    # ------------------------------------------------------------ key binds
    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _enter(event: Any) -> None:
            self.submit()

        @kb.add(Keys.BracketedPaste)
        def _paste(event: Any) -> None:
            if not self.buffer.read_only():
                text = sanitize_terminal_text(event.data)
                self.buffer.insert_text(" ".join(text.splitlines()))

        @kb.add("c-c")
        def _ctrl_c(event: Any) -> None:
            self.ctrl_c()

        @kb.add("c-d")
        def _ctrl_d(event: Any) -> None:
            if self.buffer.read_only():
                return
            if self.buffer.text:
                self.buffer.delete()
                return
            self._resolve_pending(error=EOFError())

        @kb.add("pageup")
        def _page_up(event: Any) -> None:
            self.scroll(max(1, self._chat_height - 2))

        @kb.add("pagedown")
        def _page_down(event: Any) -> None:
            self.scroll(-max(1, self._chat_height - 2))

        @kb.add("c-end")
        def _bottom(event: Any) -> None:
            self.scroll_to_bottom()

        @kb.add("end", filter=Condition(lambda: self._scroll_offset > 0 and not self.buffer.text))
        def _end(event: Any) -> None:
            self.scroll_to_bottom()

        @kb.add("c-l")
        def _redraw(event: Any) -> None:
            event.app.renderer.clear()

        return kb

    # ---------------------------------------------------------- interaction
    def submit(self) -> None:
        pending = self._pending
        if pending is None or not pending.visible:
            return
        if pending.mode != "danger":
            self.buffer.append_to_history()
        self.scroll_to_bottom()
        self._resolve_pending(result=self.buffer.text)

    def ctrl_c(self) -> None:
        pending = self._pending
        if pending is not None and self.buffer.text:
            self.buffer.reset()
            return
        if pending is None:
            self.notice(self.interrupt_notice)
            self._interrupt_main()
            return
        if pending.mode == "operator":
            now = self._clock()
            if self._exit_armed_at is None or now - self._exit_armed_at >= _EXIT_CONFIRM_SECONDS:
                self._exit_armed_at = now
                self.invalidate()
                return
        self._resolve_pending(error=KeyboardInterrupt())

    def _resolve_pending(self, *, result: str | None = None, error: BaseException | None = None) -> None:
        pending = self._pending
        if pending is None:
            return
        self._pending = None
        self.buffer.reset()
        self._exit_armed_at = None
        self._busy_since = self._clock()
        pending.result = result
        pending.error = error
        pending.done.set()
        self.invalidate()

    def prompt(self, *, label: str = "", mode: PromptMode = "operator") -> str:
        """Block the calling (Mission) thread until the operator submits."""

        loop = self.app.loop
        if self._closed or loop is None:
            raise EOFError("TUI stopped")
        request = _PromptRequest(label=sanitize_terminal_text(label).replace("\n", " "), mode=mode)

        def show_prompt() -> None:
            if request.done.is_set():
                return
            self.buffer.history = self._confirmation_history if mode == "danger" else self._operator_history
            self.buffer.reset()
            self._pending = request
            self.invalidate()

        def dismiss_prompt() -> None:
            if self._pending is request:
                self._resolve_pending(error=EOFError())

        try:
            loop.call_soon_threadsafe(show_prompt)
        except RuntimeError as exc:
            raise EOFError("TUI stopped") from exc
        try:
            while not request.done.is_set():
                try:
                    request.done.wait(0.1)
                except KeyboardInterrupt:
                    # A SIGINT aimed at a just-finished background operation
                    # must not quit the console from the idle prompt.  Safety
                    # prompts treat it as cancellation (fail-safe direction).
                    if mode != "operator":
                        raise
                if not self.app.is_running and not request.done.is_set():
                    raise EOFError("TUI stopped")
        finally:
            request.done.set()
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(dismiss_prompt)
        if request.error is not None:
            raise request.error
        text = request.result or ""
        if text.strip():
            tag = "" if mode == "operator" else (request.label or _FRAME_LABELS[mode])
            self.add_entry(ChatEntry.make("user", "", [text], label=tag))
        return text

    def scroll(self, delta: int) -> None:
        with self._lock:
            self._scroll_offset = max(0, self._scroll_offset + delta)
            if self._scroll_offset == 0:
                self._unseen = 0
        self.invalidate()

    def scroll_to_bottom(self) -> None:
        with self._lock:
            self._scroll_offset = 0
            self._unseen = 0
        self.invalidate()

    # ------------------------------------------------------- surface API
    def add_entry(self, entry: ChatEntry) -> None:
        self.log.add(entry)

    def set_status(self, label: str | None, message: str = "") -> None:
        with self._lock:
            self._status_label = label
            self._status_message = message if label is not None else ""
        self.invalidate()

    def notice(self, text: str) -> None:
        self.add_entry(ChatEntry.make("notice", text))

    def set_mission(self, mission_id: str | None) -> None:
        self.mission_id = mission_id
        self.invalidate()

    def update_readiness(self, snapshot: dict[str, Any]) -> None:
        if isinstance(snapshot, dict):
            self._header_meta = readiness_header(snapshot)
            self.invalidate()

    def set_header_unavailable(self, reason: str = "就绪状态不可用") -> None:
        self._header_meta = (reason, "bad")
        self.invalidate()

    def _on_log_change(self) -> None:
        with self._lock:
            if self._scroll_offset > 0:
                self._unseen += 1
        self.invalidate()

    def invalidate(self) -> None:
        if self._started.is_set() and not self._closed:
            try:
                self.app.invalidate()
            except Exception:  # pragma: no cover - app may be shutting down
                pass

    # -------------------------------------------------------- lifecycle
    def _after_render(self, app: Application[None]) -> None:
        if self._pending is not None:
            # A key batch received during planning cannot submit into the next
            # prompt, even when the response arrives before that batch ends.
            self._pending.visible = self._input_window in app.layout.visible_windows
        self._started.set()

    async def _animate_status(self) -> None:
        while True:
            await asyncio.sleep(0.15)
            if self._exit_armed_at is not None and self._clock() - self._exit_armed_at >= _EXIT_CONFIRM_SECONDS:
                self._exit_armed_at = None
                self.invalidate()
            elif self._pending is None or self._status_label is not None:
                self.invalidate()

    def start(self, timeout: float = 5.0) -> None:
        def pre_run() -> None:
            if self._closed:
                self.app.exit()
            else:
                self.app.create_background_task(self._animate_status())

        def run() -> None:
            try:
                self.app.run(handle_sigint=False, pre_run=pre_run, set_exception_handler=False)
            except Exception as exc:
                if not self._started.is_set():
                    self._startup_error = exc
                elif not isinstance(exc, EOFError):
                    self.notice(self.disconnect_notice)
            finally:
                with contextlib.suppress(OSError):
                    self.app.renderer.reset()
                self._started.set()

        self._thread = threading.Thread(target=run, name="fireclaw-tui", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout) or self._startup_error is not None:
            self.stop()
            raise TuiStartupError("Full-screen terminal did not start") from self._startup_error

    def stop(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        loop = getattr(self.app, "loop", None)
        if self.app.is_running and loop is not None:
            def _exit() -> None:
                if self.app.future is not None and not self.app.future.done():
                    self.app.exit()

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_exit)
        if self._thread is not None:
            self._thread.join(timeout)

    def transcript(self, width: int, *, max_lines: int = 400) -> list[Line]:
        lines = self.log.render(width)
        if len(lines) > max_lines:
            hidden = len(lines) - max_lines + 1
            notice = clip_cells(f"{icon('ellipsis')} 已省略更早的 {hidden} 行", width)
            lines = [[("class:notice", notice)], *lines[hidden:]]
        return lines


class _SurfaceWriter:
    """File-like object turning legacy ``print`` output into chat entries."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, tui: FireClawTui) -> None:
        self._tui = tui
        self._partial: dict[int, str] = {}
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:
            thread_id = threading.get_ident()
            data = self._partial.pop(thread_id, "") + text
            *complete, tail = data.split("\n")
            if tail:
                self._partial[thread_id] = tail
            self._add_lines(complete)
        return len(text)

    def flush(self) -> None:
        with self._lock:
            self._add_lines(self._partial.values())
            self._partial.clear()

    def _add_lines(self, lines: Iterable[str]) -> None:
        for line in lines:
            clean = sanitize_terminal_text(line)
            if clean:
                self._tui.add_entry(ChatEntry.make("system", "", [clean]))

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("TUI surface writer has no file descriptor")

    def writable(self) -> bool:
        return True


@contextlib.contextmanager
def _redirected_streams(tui: FireClawTui) -> Iterator[None]:
    out = _SurfaceWriter(tui)
    err = _SurfaceWriter(tui)
    real = (sys.__stdout__, sys.__stderr__, sys.stdout, sys.stderr)
    swapped: list[tuple[logging.StreamHandler, Any]] = []
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) in real:
            swapped.append((handler, handler.setStream(err)))
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):  # type: ignore[type-var]
            yield
    finally:
        out.flush()
        err.flush()
        for handler, previous in swapped:
            if previous is not None:
                handler.setStream(previous)


def run_tui_session(
    body: Callable[[], None],
    *,
    server_url: str,
    show_details: bool,
    history: Iterable[str] = (),
    readiness_fetch: Callable[[], dict[str, Any]] | None = None,
    contexts: Iterable[Any] = (),
    tui: FireClawTui | None = None,
) -> FireClawTui:
    """Run ``body`` (the Mission operator loop) inside the full-screen TUI."""

    if tui is None:
        try:
            tui = FireClawTui(
                server_url=server_url,
                show_details=show_details,
                history=history,
                mouse_support=os.environ.get("FIRECLAW_TUI_MOUSE") != "0",
            )
        except (OSError, ValueError) as exc:
            raise TuiStartupError("Could not open the terminal") from exc
    tui.add_entry(
        ChatEntry.make(
            "status",
            "任务提交",
            ["输入任务指令。计划预览生成后，在安全确认框中确认下发。"],
        )
    )
    stop_readiness = threading.Event()
    readiness_thread = None

    tui.start()
    activate_surface(tui)
    try:
        with _redirected_streams(tui), contextlib.ExitStack() as stack:
            for ctx in contexts:
                stack.enter_context(ctx)
            if readiness_fetch is not None:
                readiness_thread = threading.Thread(
                    target=_poll_readiness,
                    args=(tui, readiness_fetch, stop_readiness),
                    name="fireclaw-tui-readiness",
                    daemon=True,
                )
                readiness_thread.start()
            while True:
                try:
                    body()
                    break
                except KeyboardInterrupt:
                    # A late SIGINT landed between operations; keep the
                    # console alive instead of tearing down the session.
                    tui.notice("已中断当前操作；输入 follow 可重新接入最近任务。")
    finally:
        stop_readiness.set()
        deactivate_surface(tui)
        tui.stop()
        _print_transcript(tui)
        if readiness_thread is not None:
            readiness_thread.join(timeout=2.0)
    return tui


def _poll_readiness(
    tui: FireClawTui, fetch: Callable[[], dict[str, Any]], stop: threading.Event,
) -> None:
    while not stop.is_set():
        try:
            snapshot = fetch()
        except Exception:
            if not stop.is_set():
                tui.set_header_unavailable()
        else:
            if not stop.is_set():
                tui.update_readiness(snapshot)
        stop.wait(5.0)


def _print_transcript(tui: FireClawTui) -> None:
    output = tui.app.output
    with contextlib.suppress(OSError, ValueError):
        width = max(1, output.get_size().columns - 1)
        heading = clip_cells("FireClaw 会话记录", width)
        fragments: StyleAndTextTuples = [("class:dim", heading + "\n")]
        for line in tui.transcript(width):
            fragments.extend(line)
            fragments.append(("", "\n"))
        print_formatted_text(
            FormattedText(fragments), style=tui.style, color_depth=tui.app.color_depth, output=output, end="",
        )
