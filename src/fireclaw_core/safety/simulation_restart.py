"""Host-owned policy for recovering an interrupted simulation generation."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any


def is_runtime_failure_freeze(admission: Mapping[str, Any]) -> bool:
    """Recognize legacy runtime freezes without treating an operator stop as one."""

    return (
        admission.get("closed") is True
        and admission.get("reason") == "physical_runtime_stop_unconfirmed"
        and admission.get("source") in {None, "runtime_failure"}
        and bool(admission.get("task_id"))
        and not str(admission["task_id"]).startswith("emergency-")
    )


def validate_simulation_restart(
    instance: Mapping[str, Any],
    *,
    robot_id: str,
    admission: Mapping[str, Any],
    now: datetime,
) -> datetime:
    """Return the new runtime's start boundary after validating trusted evidence.

    Only a host adapter supplies this evidence. It is never an LLM argument or
    a public recovery request payload. A new Gateway PID or reset ROS clock is
    insufficient: the simulation process must have started after the freeze.
    """

    if not is_runtime_failure_freeze(admission):
        raise ValueError("freeze_requires_manual_recovery")
    if (
        instance.get("schema_version") != 1
        or instance.get("deployment_mode") != "simulation"
        or instance.get("robot_id") != robot_id
        or not isinstance(instance.get("runtime_id"), str)
        or not 1 <= len(instance["runtime_id"]) <= 256
    ):
        raise ValueError("simulation_instance_invalid")
    try:
        started = datetime.fromisoformat(str(instance["started_at"]))
        observed = datetime.fromisoformat(str(instance["observed_at"]))
        expires = datetime.fromisoformat(str(instance["expires_at"]))
        closed = datetime.fromisoformat(str(admission["closed_at"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("simulation_instance_timestamp_invalid") from exc
    if any(item.tzinfo is None for item in (started, observed, expires, closed, now)):
        raise ValueError("simulation_instance_timestamp_invalid")
    if not (started <= observed <= now < expires):
        raise ValueError("simulation_instance_evidence_stale")
    if not 0 < (expires - observed).total_seconds() <= 15:
        raise ValueError("simulation_instance_evidence_stale")
    if started <= closed:
        raise ValueError("simulation_runtime_not_restarted")
    return started
