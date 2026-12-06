"""Bounded startup reconciliation for a trusted, newly started simulator."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import threading
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fireclaw_core.infra.runtime_state import ResourceAdmissionRecoveryError
from fireclaw_core.safety.simulation_restart import (
    is_runtime_failure_freeze,
    validate_simulation_restart,
)

if TYPE_CHECKING:
    from fireclaw_core.gateway.gateway import FireClawGateway

logger = logging.getLogger(__name__)


class SimulationStartupRecovery:
    """Only the freeze present at process startup can be recovered here."""

    def __init__(self, gateway: FireClawGateway) -> None:
        self.gateway = gateway
        self.frozen = gateway.resource_leases.admission_snapshot()
        self.state: dict[str, Any] = {"status": "not_required"}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        gateway = self.gateway
        if self._thread is not None or self.state["status"] == "recovered":
            return
        if (
            gateway.config.deployment_profile.mode != "simulation"
            or gateway.config.embodied_runtime_mode == "real"
            or gateway.config.dry_run
            or not is_runtime_failure_freeze(self.frozen)
            or not callable(getattr(gateway.robot, "simulation_runtime_instance", None))
        ):
            return
        if gateway.resource_leases.has_unrecovered_operator_stop():
            self.state = {"status": "blocked", "reason_code": "freeze_requires_manual_recovery"}
            return
        self._stop.clear()
        if self.attempt():
            return
        self._thread = threading.Thread(
            target=self._run, name="fireclaw-simulation-recovery", daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                raise RuntimeError("simulation_recovery_shutdown_timeout")
        self._thread = None

    def _run(self) -> None:
        deadline = time.monotonic() + 60
        while not self._stop.wait(1):
            if time.monotonic() >= deadline:
                self.state = {**self.state, "status": "blocked"}
                logger.warning("Simulation startup recovery blocked: %s", self.state)
                return
            if self.attempt():
                return

    def attempt(self) -> bool:
        """Return True when finished; transient startup evidence is retried."""

        gateway = self.gateway
        try:
            if self._stop.is_set():
                return True
            current = gateway.resource_leases.admission_snapshot()
            if current != self.frozen:
                self.state = {"status": "blocked", "reason_code": "resource_admission_changed"}
                return True
            instance = gateway.robot.simulation_runtime_instance()
            started = validate_simulation_restart(
                instance, robot_id=gateway.config.robot_id, admission=current,
                now=datetime.now(timezone.utc),
            )
            robot = gateway.robot.get_robot_state()
            if not robot.online or robot.pose is None:
                raise ValueError("simulation_robot_not_ready")
            evidence = gateway._collect_stop_evidence(
                reason="new simulation runtime startup",
                previous_runtime_ended_at=started,
            )
            if evidence["status"] != "stopped":
                self.state = {
                    "status": "waiting", "reason_code": "trusted_stop_evidence_unavailable",
                    "blockers": evidence["blockers"],
                }
                return False
            # Stop evidence is meaningful only within the same simulator
            # instance; a second restart during collection invalidates it.
            checked = gateway.robot.simulation_runtime_instance()
            validate_simulation_restart(
                checked, robot_id=gateway.config.robot_id, admission=current,
                now=datetime.now(timezone.utc),
            )
            if checked["runtime_id"] != instance["runtime_id"]:
                raise ValueError("simulation_process_changed")
            from fireclaw_core.gateway.gateway import EmergencyStopState

            with gateway._task_lock:
                if self._stop.is_set() or gateway._task_controls:
                    raise ValueError("gateway_tasks_still_active")
                recovered_at = datetime.now(timezone.utc).isoformat()
                recovery_id = f"simulation-recovery-{uuid4().hex}"
                with gateway.runtime_state.transaction():
                    recovered = gateway.resource_leases.recover_simulation_admission(
                        robot_id=gateway.config.robot_id,
                        runtime_mode=gateway.config.deployment_profile.mode,
                        expected_revision=self.frozen["revision"],
                        runtime_instance=checked, stop_evidence=evidence,
                        recovered_at=recovered_at,
                    )
                    gateway._append_event(
                        task_id=recovery_id, session_id=gateway.config.default_session_id,
                        type="resource_admission.recovered",
                        payload={
                            "status": "recovered", "robot_id": gateway.config.robot_id,
                            "recovery_mode": "simulation_restart",
                            "confirmed_at": recovered_at, **recovered,
                            "runtime_instance": checked, "stop_evidence": evidence,
                        },
                    )
                gateway._emergency_stop = EmergencyStopState(active=False)
            self.state = {"status": "recovered", "recovery_mode": "simulation_restart",
                          "runtime_id": checked["runtime_id"]}
            logger.info("新一轮仿真就绪且已停稳，已自动恢复运动准入：%s", gateway.config.robot_id)
            return True
        except (ValueError, ResourceAdmissionRecoveryError) as exc:
            code = exc.code if isinstance(exc, ResourceAdmissionRecoveryError) else str(exc)
            self.state = {"status": "waiting", "reason_code": code}
            if code in {"simulation_runtime_not_restarted", "resource_admission_changed",
                        "freeze_requires_manual_recovery"}:
                self.state["status"] = "blocked"
                return True
        except Exception as exc:
            # Missing ROS processes and startup races never open admission.
            self.state = {"status": "waiting", "reason_code": "simulation_evidence_unavailable",
                          "exception_class": type(exc).__name__}
        return False
