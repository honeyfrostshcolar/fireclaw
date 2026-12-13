"""Fire-rescue colour theme for the FireClaw mission TUI.

Mirrors ``openclaw/src/tui/theme/theme.ts``: one dark and one light palette,
selected by an explicit environment variable or by ``COLORFGBG``.  The hues
are shifted to a red/orange firefighting identity while keeping success and
error states distinguishable for operators.
"""

from __future__ import annotations

import os
from typing import Mapping

__all__ = ["DARK_PALETTE", "LIGHT_PALETTE", "is_light_background", "palette", "build_style_rules"]

DARK_PALETTE: dict[str, str] = {
    "text": "#EDE4DF",
    "dim": "#8C7F78",
    "accent": "#FF6B35",
    "accent_soft": "#FFA552",
    "border": "#5A3E33",
    "header_bg": "#2A1712",
    "user_bg": "#33231C",
    "user_text": "#FFF3EC",
    "system_text": "#B7A69E",
    "tool_pending_bg": "#2A201B",
    "tool_success_bg": "#1C2A21",
    "tool_error_bg": "#3A1C1C",
    "tool_title": "#FFA552",
    "tool_output": "#E3D6CF",
    "success": "#6FCF97",
    "warning": "#F5B841",
    "error": "#FF5A5F",
    "danger_bg": "#4A1A17",
}

LIGHT_PALETTE: dict[str, str] = {
    "text": "#1F1A17",
    "dim": "#6E625C",
    "accent": "#C2410C",
    "accent_soft": "#B45309",
    "border": "#C9A99A",
    "header_bg": "#FBE7DD",
    "user_bg": "#F6ECE6",
    "user_text": "#1F1A17",
    "system_text": "#5B4F49",
    "tool_pending_bg": "#FFF4EC",
    "tool_success_bg": "#ECFDF3",
    "tool_error_bg": "#FEF0F0",
    "tool_title": "#B45309",
    "tool_output": "#3B302B",
    "success": "#047857",
    "warning": "#B45309",
    "error": "#DC2626",
    "danger_bg": "#FDE2DE",
}

_XTERM_LEVELS = (0, 95, 135, 175, 215, 255)


def _luminance(r: int, g: int, b: int) -> float:
    def channel(value: int) -> float:
        normalized = value / 255
        return normalized / 12.92 if normalized <= 0.03928 else ((normalized + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def is_light_background(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    explicit = str(env.get("FIRECLAW_THEME") or "").strip().lower()
    if explicit in {"light", "dark"}:
        return explicit == "light"
    colorfgbg = str(env.get("COLORFGBG") or "")
    if not colorfgbg or len(colorfgbg) > 64:
        return False
    try:
        bg = int(colorfgbg.rsplit(";", 1)[-1])
    except ValueError:
        return False
    if not 0 <= bg <= 255:
        return False
    if bg <= 15:
        return bg in {7, 15}
    if bg >= 232:
        return bg >= 244
    cube = bg - 16
    rgb = (
        _XTERM_LEVELS[cube // 36],
        _XTERM_LEVELS[(cube // 6) % 6],
        _XTERM_LEVELS[cube % 6],
    )
    return _luminance(*rgb) > 0.18


def palette(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    return dict(LIGHT_PALETTE if is_light_background(environ) else DARK_PALETTE)


def build_style_rules(colors: Mapping[str, str]) -> dict[str, str]:
    """prompt_toolkit style rules keyed by the class names used in the TUI."""

    c = colors
    return {
        "": f"{c['text']}",
        "header": f"bg:{c['header_bg']} {c['text']}",
        "header.brand": f"bg:{c['header_bg']} {c['accent']} bold",
        "header.sub": f"bg:{c['header_bg']} {c['accent_soft']}",
        "header.meta": f"bg:{c['header_bg']} {c['dim']}",
        "header.ok": f"bg:{c['header_bg']} {c['success']}",
        "header.warn": f"bg:{c['header_bg']} {c['warning']}",
        "header.bad": f"bg:{c['header_bg']} {c['error']}",
        "header.bar": f"bg:{c['accent']}",
        "dim": c["dim"],
        "system": c["system_text"],
        "notice": f"{c['dim']} italic",
        "user": f"bg:{c['user_bg']} {c['user_text']}",
        "user.icon": f"bg:{c['user_bg']} {c['accent']} bold",
        "thought": c["dim"],
        "thought.icon": c["accent_soft"],
        "tone.primary": f"{c['accent']} bold",
        "tone.success": f"{c['success']} bold",
        "tone.warning": f"{c['warning']} bold",
        "tone.error": f"{c['error']} bold",
        "bar.primary": f"bg:{c['accent']}",
        "bar.success": f"bg:{c['success']}",
        "bar.warning": f"bg:{c['warning']}",
        "bar.error": f"bg:{c['error']}",
        "body": c["text"],
        "tool.pending": f"bg:{c['tool_pending_bg']} {c['tool_output']}",
        "tool.success": f"bg:{c['tool_success_bg']} {c['tool_output']}",
        "tool.error": f"bg:{c['tool_error_bg']} {c['tool_output']}",
        "tool.title": f"{c['tool_title']} bold",
        "tool.title-error": f"{c['error']} bold",
        "tool.title-ok": f"{c['success']} bold",
        "tool.detail": c["dim"],
        "status": c["dim"],
        "status.spinner": f"{c['accent']} bold",
        "status.label": f"{c['accent_soft']} bold",
        "status.idle": c["system_text"],
        "status.prompt": f"{c['warning']} bold",
        "footer": c["dim"],
        "footer.key": f"{c['accent_soft']}",
        "footer.alert": f"{c['warning']} bold",
        "frame.border": c["border"],
        "frame.label": f"{c['accent']} bold",
        "input-frame frame.border": c["accent"],
        "input-frame.answer frame.border": c["warning"],
        "input-frame.answer frame.label": f"{c['warning']} bold",
        "input-frame.danger frame.border": c["error"],
        "input-frame.danger frame.label": f"{c['error']} bold",
        "input-frame.danger input": f"bg:{c['danger_bg']} {c['text']}",
        "input-frame.busy frame.border": c["border"],
        "input-frame.busy frame.label": f"{c['dim']}",
        "input": c["text"],
        "input.placeholder": f"{c['dim']} italic",
        "scrollbar.background": f"bg:{c['user_bg']}",
        "scrollbar.button": f"bg:{c['accent_soft']}",
    }
