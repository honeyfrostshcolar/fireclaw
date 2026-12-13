"""Retained chat model and width-aware rendering for the mission TUI.

This is the FireClaw counterpart of ``openclaw/src/tui/components/chat-log.ts``
plus ``tool-execution.ts``: entries keep semantic content only and are laid
out again for the *current* terminal width on every frame.  Nothing is
pre-wrapped at insertion time, so resizing the terminal reflows the whole
conversation instead of leaving hard-wrapped fragments behind.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

from prompt_toolkit.utils import get_cwidth

from fireclaw_core.mission.terminal_renderer import sanitize_terminal_text
from fireclaw_core.mission.tui.icons import icon

__all__ = [
    "ChatEntry",
    "ChatLog",
    "Fragment",
    "Line",
    "cell_width",
    "clip_cells",
    "plain_text",
    "render_entries",
    "render_entry",
    "wrap_cells",
]

EntryKind = Literal["user", "final", "status", "thought", "tool", "system", "notice"]
Tone = Literal["primary", "success", "warning", "error"]
Fragment = tuple[str, str]
Line = list[Fragment]

TOOL_PREVIEW_LINES = 10
_COMPACT_KINDS = {"thought", "system", "tool", "notice"}
_TOOL_PHASE_LABELS = {"called": "Called", "ran": "Ran", "explored": "Explored"}
_ids = itertools.count(1)


@dataclass(frozen=True)
class ChatEntry:
    kind: EntryKind
    title: str = ""
    lines: tuple[str, ...] = ()
    tone: Tone = "primary"
    tool_phase: str | None = None
    failed: bool = False
    label: str = ""
    entry_id: int = field(default_factory=lambda: next(_ids), compare=False)

    @classmethod
    def make(
        cls,
        kind: EntryKind,
        title: object = "",
        lines: Iterable[object] = (),
        *,
        tone: Tone = "primary",
        tool_phase: str | None = None,
        failed: bool = False,
        label: str = "",
    ) -> "ChatEntry":
        clean_lines: list[str] = []
        for value in lines:
            text = sanitize_terminal_text(value)
            clean_lines.extend(text.splitlines() or [""])
        return cls(
            kind=kind,
            title=sanitize_terminal_text(title).replace("\n", " "),
            lines=tuple(clean_lines),
            tone=tone,
            tool_phase=tool_phase,
            failed=failed,
            label=sanitize_terminal_text(label).replace("\n", " "),
        )


def cell_width(text: str) -> int:
    return get_cwidth(text)


def clip_cells(text: str, width: int) -> str:
    """Fit a single line with an ellipsis when it overflows."""

    if width <= 0:
        return ""
    if cell_width(text) <= width:
        return text
    marker = icon("ellipsis")
    used = cell_width(marker)
    for index, character in enumerate(text):
        used += get_cwidth(character)
        if used > width:
            return text[:index].rstrip() + marker
    return marker


def wrap_cells(text: str, width: int) -> list[str]:
    """Wrap by terminal cells; prefer spaces for Latin text, split CJK freely."""

    width = max(1, width)
    text = text.replace("\t", "    ")
    if text == "":
        return [""]
    result: list[str] = []
    remaining = text
    while cell_width(remaining) > width:
        used = 0
        cut = 0
        for index, character in enumerate(remaining):
            char_width = get_cwidth(character)
            if used + char_width > width:
                break
            used += char_width
            cut = index + 1
        if cut == 0:
            # A double-width character cannot fit in a one-column terminal.
            result.append(icon("ellipsis"))
            remaining = remaining[1:]
            continue
        space = remaining.rfind(" ", 0, cut + 1)
        if space >= max(1, cut // 2) and remaining[:cut].isascii():
            cut = space
        part = remaining[:cut].rstrip()
        result.append(part or remaining[:cut])
        remaining = remaining[cut:].lstrip(" ")
    if remaining or not result:
        result.append(remaining)
    return result


def _pad(line: Line, width: int, style: str) -> Line:
    used = sum(cell_width(text) for _, text in line)
    if used < width:
        line = [*line, (style, " " * (width - used))]
    return line


def _hanging(
    first_prefix: Fragment,
    text: str,
    text_style: str,
    width: int,
    *,
    rest_prefix: Fragment | None = None,
) -> list[Line]:
    rest_prefix = rest_prefix or (first_prefix[0], " " * cell_width(first_prefix[1]))
    if width - cell_width(first_prefix[1]) < 2:
        first_prefix = rest_prefix = ("", "")
    available = max(1, width - cell_width(first_prefix[1]))
    lines: list[Line] = []
    for index, chunk in enumerate(wrap_cells(text, available)):
        prefix = first_prefix if index == 0 else rest_prefix
        lines.append([prefix, (text_style, chunk)])
    return lines


def _tone_icon(tone: str) -> str:
    return {
        "success": icon("success"),
        "warning": icon("warning"),
        "error": icon("error"),
    }.get(tone, icon("agent"))


def render_entry(entry: ChatEntry, width: int, *, show_tool_details: bool = False) -> list[Line]:
    width = max(1, width)
    kind = entry.kind
    if kind == "user":
        style = "class:user"
        lines: list[Line] = [_pad([], width, style)]
        label = f"[{entry.label}] " if entry.label else ""
        body = list(entry.lines) or [""]
        first = True
        for raw in body:
            text = (label + raw) if first else raw
            for line in _hanging(
                ("class:user.icon", f" {icon('operator')} " if first else "   "),
                text,
                style,
                max(1, width - 1),
                rest_prefix=("class:user", "   "),
            ):
                lines.append(_pad(line, width, style))
                first = False
        lines.append(_pad([], width, style))
        return lines

    if kind == "final":
        tone_style = f"class:tone.{entry.tone}"
        title = entry.title or (entry.lines[0] if entry.lines else "")
        body = entry.lines if entry.title else entry.lines[1:]
        lines = _hanging((tone_style, f"{_tone_icon(entry.tone)} "), title, tone_style, width)
        for raw in body:
            lines.extend(_hanging(("", "  "), raw, "class:body", width))
        return lines

    if kind == "status":
        bar = [(f"class:bar.{entry.tone}", " ")] if width > 1 else []
        tone_style = f"class:tone.{entry.tone}"
        lines = []
        for chunk_line in _hanging(("", "  "), entry.title, tone_style, width - len(bar)):
            lines.append([*bar, *chunk_line])
        for raw in entry.lines:
            for chunk_line in _hanging(("", "  "), raw, "class:body", width - len(bar)):
                lines.append([*bar, *chunk_line])
        return lines

    if kind == "thought":
        label = entry.title or "Thought"
        header_text = label
        message = entry.lines[0] if entry.lines else ""
        lines = []
        prefix = ("class:thought.icon", f"{icon('thought')} ")
        if message:
            header_text = f"{label} · {message}"
        lines.extend(_hanging(prefix, header_text, "class:thought", width))
        for raw in entry.lines[1:]:
            lines.extend(_hanging(("", "    "), raw, "class:thought", width))
        return lines

    if kind == "tool":
        state = "error" if entry.failed else ("pending" if entry.tool_phase == "called" else "success")
        bg = f"class:tool.{state}"
        glyph = {
            "error": icon("tool_failed"),
            "pending": icon("tool_called"),
        }.get(state, icon("tool_explored") if entry.tool_phase == "explored" else icon("tool_ran"))
        title_style = {
            "error": f"{bg} class:tool.title-error",
            "success": f"{bg} class:tool.title-ok",
        }.get(state, f"{bg} class:tool.title")
        phase_label = _TOOL_PHASE_LABELS.get(entry.tool_phase or "", (entry.tool_phase or "Tool").title())
        title = f"{phase_label} {entry.title or 'tool'}"
        inner = max(1, width - 1)
        lines = []
        for line in _hanging((title_style, f" {glyph} "), title, title_style, inner):
            lines.append(_pad(line, width, bg))
        body_lines: list[tuple[str, str]] = []
        if entry.lines:
            body_lines.append((f"{bg}", entry.lines[0]))
            body_lines.extend((f"{bg} class:tool.detail", raw) for raw in entry.lines[1:])
        rendered_body: list[Line] = []
        for style, raw in body_lines:
            for line in _hanging((bg, "   "), raw, style, inner):
                rendered_body.append(_pad(line, width, bg))
        if not show_tool_details and len(rendered_body) > TOOL_PREVIEW_LINES:
            hidden = len(rendered_body) - (TOOL_PREVIEW_LINES - 1)
            rendered_body = rendered_body[: TOOL_PREVIEW_LINES - 1]
            summary = f"   {icon('ellipsis')} 还有 {hidden} 行（--verbose 查看全部）"
            rendered_body.append(
                _pad([(f"{bg} class:tool.detail", clip_cells(summary, width))], width, bg)
            )
        lines.extend(rendered_body)
        return lines

    if kind == "notice":
        lines = []
        for raw in (entry.title, *entry.lines):
            if raw:
                lines.extend(_hanging(("class:notice", f"{icon('info')} "), raw, "class:notice", width))
        return lines

    # system: plain console output captured from legacy ``print`` paths.
    lines = []
    for raw in (entry.title, *entry.lines) if entry.title else entry.lines:
        lines.extend(_hanging(("", "  "), raw, "class:system", width))
    return lines


def _needs_gap(previous: ChatEntry | None, entry: ChatEntry) -> bool:
    if previous is None:
        return False
    return not (entry.kind == previous.kind and entry.kind in _COMPACT_KINDS)


def render_entries(
    entries: Iterable[ChatEntry], width: int, *, show_tool_details: bool = False,
) -> list[Line]:
    lines: list[Line] = []
    previous: ChatEntry | None = None
    for entry in entries:
        if _needs_gap(previous, entry):
            lines.append([])
        lines.extend(render_entry(entry, width, show_tool_details=show_tool_details))
        previous = entry
    return lines


def plain_text(line: Line) -> str:
    return "".join(text for _, text in line)


class ChatLog:
    """Thread-safe append-only log with per-width render caching."""

    def __init__(self, *, max_entries: int = 1500, show_tool_details: bool = False) -> None:
        self._entries: list[ChatEntry] = []
        self._lock = threading.RLock()
        self._max_entries = max(10, max_entries)
        self._listeners: list[Callable[[], None]] = []
        self._cache_width: int | None = None
        self._cache: dict[int, list[Line]] = {}
        self._show_tool_details = show_tool_details

    def subscribe(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def add(self, entry: ChatEntry) -> ChatEntry:
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                dropped = self._entries[: len(self._entries) - self._max_entries]
                del self._entries[: len(dropped)]
                for item in dropped:
                    self._cache.pop(item.entry_id, None)
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # pragma: no cover - UI refresh must never break producers
                pass
        return entry

    def entries(self) -> list[ChatEntry]:
        with self._lock:
            return list(self._entries)

    def render(self, width: int) -> list[Line]:
        with self._lock:
            entries = list(self._entries)
            if self._cache_width != width:
                self._cache_width = width
                self._cache = {}
            lines: list[Line] = []
            previous: ChatEntry | None = None
            for entry in entries:
                if _needs_gap(previous, entry):
                    lines.append([])
                cached = self._cache.get(entry.entry_id)
                if cached is None:
                    cached = render_entry(entry, width, show_tool_details=self._show_tool_details)
                    self._cache[entry.entry_id] = cached
                lines.extend(cached)
                previous = entry
            return lines
