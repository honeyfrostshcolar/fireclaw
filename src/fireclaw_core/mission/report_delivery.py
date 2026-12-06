"""Session-owned delivery of reports that finish after physical execution.

Like OpenClaw's run coordinator, track final output independently by run ID;
an old completion must not replace the state of a newer foreground run.
Only existing, read-only report retrieval is used. Nothing here replans,
regenerates a report, or issues a robot action.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import threading
import time
from typing import Any


class MissionReportDelivery:
    """One bounded poller per console, not one detached thread per Mission.

    The owning console supplies a separate short-timeout GET client. It must
    stop delivery before tearing down the input/output context on exit.
    """

    def __init__(
        self,
        fetch: Callable[[str], dict[str, Any]],
        publish: Callable[[str, dict[str, Any]], None],
        notice: Callable[[str], None],
        *,
        poll_seconds: float = 1.0,
        max_wait_seconds: float = 180.0,
        max_pending: int = 32,
        max_delivered: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.fetch = fetch
        self.publish = publish
        self.notice = notice
        self.poll_seconds = poll_seconds
        self.max_wait_seconds = max_wait_seconds
        self.max_pending = max_pending
        self.max_delivered = max_delivered
        self.clock = clock
        self._pending: dict[str, float] = {}
        self._delivered: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(
                    target=self._run, name="fireclaw-report-delivery", daemon=True,
                )
                self._thread.start()

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            self._pending.clear()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def __enter__(self) -> MissionReportDelivery:
        self.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def watch(self, mission_id: str) -> bool:
        """Register without waiting on either HTTP or the report generator."""
        with self._lock:
            if self._stop.is_set() or mission_id in self._delivered or mission_id in self._pending:
                return False
            if len(self._pending) >= self.max_pending:
                self.notice(f"待取报告数量已达上限；请稍后输入 report {mission_id} 查询。")
                return False
            self._pending[mission_id] = self.clock() + self.max_wait_seconds
        self._wake.set()
        return True

    def deliver(self, mission_id: str, report: Any, *, repeat: bool = False) -> bool:
        """Accept a complete report from GET, event replay or a run snapshot."""
        if not isinstance(report, dict) or report.get("mission_id") != mission_id:
            return False
        if report.get("status") not in {
            "ready", "succeeded", "completed", "failed", "cancelled", "blocked",
            "escalated", "timed_out", "lost",
        }:
            return False
        if not isinstance(report.get("summary"), str) or not report["summary"].strip():
            return False
        with self._lock:
            if self._stop.is_set():
                return False
            if repeat or mission_id not in self._delivered:
                self.publish(mission_id, report)
            self._delivered[mission_id] = None
            self._delivered.move_to_end(mission_id)
            while len(self._delivered) > self.max_delivered:
                self._delivered.popitem(last=False)
            self._pending.pop(mission_id, None)
        return True

    def poll_once(self) -> None:
        """A deterministic step; tests use fake GETs/clocks, never networking."""
        with self._lock:
            pending = tuple(self._pending.items())
        for mission_id, deadline in pending:
            with self._lock:
                if self._stop.is_set():
                    return
                if mission_id not in self._pending:
                    continue
                if self.clock() >= deadline:
                    self._pending.pop(mission_id, None)
                    self.notice(
                        f"任务 {mission_id} 的最终报告暂未取到；不影响执行终态。"
                        f"可输入 report {mission_id} 重试查询。"
                    )
                    continue
            try:
                report = self.fetch(mission_id)
                self.deliver(mission_id, report)
            except Exception:
                # A lost connection is not a robot/report-generation failure.
                # Retry only the idempotent GET, within the local wait budget.
                continue

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.poll_seconds)
            self._wake.clear()
            if not self._stop.is_set():
                self.poll_once()
