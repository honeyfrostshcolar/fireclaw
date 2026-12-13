"""Active chat-surface registry.

When the full-screen TUI is running, semantic renderer calls must become chat
entries instead of bytes written to the terminal.  The registry is process
global on purpose: Mission producers (planning monitor, execution monitor,
report poller thread) create short-lived renderers from several threads, and
all of them must reach the single on-screen surface.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from fireclaw_core.mission.tui.chat_log import ChatEntry

__all__ = ["ChatSurface", "StatusHandle", "activate_surface", "active_surface", "deactivate_surface"]


class ChatSurface(Protocol):
    def add_entry(self, entry: ChatEntry) -> None: ...

    def set_status(self, label: str | None, message: str = "") -> None: ...


class StatusHandle:
    """Drop-in for ``rich.status.Status`` that drives the TUI status bar."""

    def __init__(self, surface: ChatSurface, label: str, message: str) -> None:
        self._surface = surface
        self.label = label
        self.message = message
        self._active = False

    def start(self) -> None:
        self._active = True
        self._surface.set_status(self.label, self.message)

    def set(self, label: str, message: str) -> None:
        self.label = label
        self.message = message
        if self._active:
            self._surface.set_status(label, message)

    def update(self, renderable: Any = None, **_: Any) -> None:
        if renderable is not None:
            self.set(self.label, str(renderable))

    def stop(self) -> None:
        if self._active:
            self._active = False
            self._surface.set_status(None)

    def __enter__(self) -> "StatusHandle":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


_lock = threading.Lock()
_surface: ChatSurface | None = None


def activate_surface(surface: ChatSurface) -> None:
    global _surface
    with _lock:
        _surface = surface


def deactivate_surface(surface: ChatSurface | None = None) -> None:
    global _surface
    with _lock:
        if surface is None or _surface is surface:
            _surface = None


def active_surface() -> ChatSurface | None:
    with _lock:
        return _surface
