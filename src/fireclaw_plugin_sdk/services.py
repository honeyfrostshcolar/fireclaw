"""Host-neutral contracts for owned Gateway services and RGB observations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class GatewayServiceSpec:
    """Explicit opt-in to Gateway start/stop, never started at registration.

    Event handlers must be non-blocking: signal an owned worker, not perform
    inference or robot actions on the Gateway event publisher thread.
    """

    start: Callable[[], None]
    stop: Callable[[], None]
    on_robot_event: Callable[[Mapping[str, Any]], None] | None = None


@dataclass(frozen=True)
class ObservationHost:
    """Trusted host bridge; Plugins never receive credentials or set scope.

    ``complete`` sends a bounded multimodal message using the configured
    provider. ``record`` takes a host-bound task scope, a validated payload
    and the image acquisition timestamp, returning its durable event ID.
    Neither callback grants physical execution authority.
    """

    robot_id: str
    model: str
    evidence_dir: Path
    complete: Callable[[list[dict[str, Any]], int], str]
    record: Callable[[Mapping[str, str], dict[str, Any], str], str | None]
    runtime_mode: str = "simulation"
    # The host enforces this total per-completion deadline. Plugins use it
    # to bound acquisition, an existing protocol repair, and owned shutdown.
    completion_timeout_seconds: float = 30.0
