"""Single-cell glyphs shared by the full-screen TUI and the plain console.

Emoji (especially those carrying VS16, such as ``🛡️``) have terminal- and
font-dependent cell widths, which breaks alignment and makes reflow drift.
Every glyph here has Unicode East Asian Width ``N`` so it occupies exactly one
cell in common terminals, including CJK locales.
"""

from __future__ import annotations

__all__ = ["ICONS", "icon"]

ICONS: dict[str, str] = {
    "operator": "❯",
    "agent": "▸",
    "robot": "▹",
    "thought": "∙",
    "tool_called": "▹",
    "tool_ran": "✓",
    "tool_explored": "↳",
    "tool_failed": "✗",
    "success": "✓",
    "error": "✗",
    "warning": "!",
    "question": "?",
    "info": "◦",
    "report": "▪",
    "plan": "▪",
    "safety": "▪",
    "timing": "∙",
    "reconnect": "↻",
    "ellipsis": "⋯",
}


def icon(name: str) -> str:
    return ICONS.get(name, ICONS["info"])
