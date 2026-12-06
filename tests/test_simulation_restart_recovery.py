from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.gateway.control import operator_from_payload
from fireclaw_core.infra.runtime_state import (
    ResourceAdmissionRecoveryError,
    SqliteAuthoritativeRuntimeStore,
    SqliteResourceLeaseManager,
)
from fireclaw_core.policy.deployment import DeploymentProfile, SandboxProfile
from fireclaw_core.ros import simulation_restart as ros_restart


ROBOT = "simulation-robot"
SERVICE = "fireclaw.safety.stop-evidence.startup-test"


def _instance(*, started=None, runtime_id="gazebo-generation-2"):
    now = datetime.now(timezone.utc)
    return {
        "schema_version": 1, "deployment_mode": "simulation", "robot_id": ROBOT,
        "runtime_id": runtime_id,
        "started_at": (started or now - timedelta(seconds=30)).isoformat(),
        "observed_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=10)).isoformat(),
    }


def _stop_report():
    now = datetime.now(timezone.utc)
    return {
        "status": "stopped", "robot_id": ROBOT,
        "observed_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=15)).isoformat(),
        "gateway_active_task_ids": [], "active_leases": [],
    }


class StopWitness:
    provider_id = "startup-test"

    def __init__(self):
        self.status = "stopped"
        self.calls = 0
        self.after_collect = lambda: None

    def collect_stop_evidence(self, *, robot_id, reason=None):
        self.calls += 1
        report = {
            **_stop_report(), "provider_id": self.provider_id,
            "deployment_mode": "simulation", "dry_run": False,
            "status": self.status,
            "details": {"stop_reasserted": True, "stationary_samples": 3},
        }
        self.after_collect()
        return report


def _setup(tmp_path, *, operator=False, old_lease=False):
    config = GatewayConfig(
        host="127.0.0.1", port=0, adapter="mock-ros1", robot_id=ROBOT,
        dry_run=False,
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied-memory.jsonl"),
        memory_path=str(tmp_path / "memory.jsonl"),
        event_path=str(tmp_path / "events.jsonl"),
        task_queue_path=str(tmp_path / "tasks.jsonl"),
        runtime_state_path=str(tmp_path / "runtime.sqlite3"),
        plugin_configs={"fireclaw.navigation.move-base": {"enabled": False}},
        deployment_profile=DeploymentProfile(
            mode="simulation", role="robot_agent",
            sandbox=SandboxProfile(workspace_root=tmp_path, allowed_workspace_roots=(tmp_path,)),
        ),
    )
    store = SqliteAuthoritativeRuntimeStore(config.runtime_state_path)
    leases = SqliteResourceLeaseManager(store)
    now = datetime.now(timezone.utc)
    if old_lease:
        leases.acquire(
            robot_id=ROBOT, resource_names=("robot_motion",), owner_id="task-old",
            operation_id="task-old:step:1", ttl_seconds=600,
        )
        with store.transaction() as connection:
            connection.execute(
                "UPDATE resource_leases SET acquired_at = ?",
                ((now - timedelta(seconds=120)).isoformat(),),
            )
    leases.close_admission(
        reason="physical_runtime_stop_unconfirmed",
        task_id="emergency-old" if operator else "task-old",
        closed_at=(now - timedelta(seconds=60)).isoformat(),
        source="operator_emergency" if operator else "runtime_failure",
    )
    witness = StopWitness()
    gateway = FireClawGateway(config, plugin_services={SERVICE: witness})
    gateway.robot.simulation_runtime_instance = _instance
    return gateway, witness


def _recover(manager, frozen, **overrides):
    kwargs = dict(
        robot_id=ROBOT, runtime_mode="simulation", expected_revision=frozen["revision"],
        runtime_instance=_instance(), stop_evidence=_stop_report(),
        recovered_at=datetime.now(timezone.utc).isoformat(),
    )
    kwargs.update(overrides)
    return manager.recover_simulation_admission(**kwargs)


def test_new_simulator_retires_old_leases_atomically_and_supersedes_manual_request(tmp_path):
    gateway, witness = _setup(tmp_path, old_lease=True)
    now = datetime.now(timezone.utc)
    manager = gateway.resource_leases
    manager.create_recovery_request({
        "request_id": "recovery-old", "robot_id": ROBOT,
        "requested_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "confirmation_phrase": "old exact phrase",
    })

    assert gateway._simulation_recovery.attempt() is True
    state = gateway.state()
    assert state["emergency_stop"]["active"] is False
    assert state["resource_admission"]["admission"]["closed"] is False
    assert witness.calls == 1
    assert manager.active(robot_id=ROBOT) == []
    assert manager.recovery_request("recovery-old")["status"] == "superseded"
    events = gateway.events.latest_events(limit=20)
    recovery = next(e for e in events if e["type"] == "resource_admission.recovered")
    assert recovery["payload"]["recovery_mode"] == "simulation_restart"
    assert recovery["payload"]["retired_leases"][0]["owner_id"] == "task-old"
    new = manager.acquire(
        robot_id=ROBOT, resource_names=("robot_motion",), owner_id="task-new",
        operation_id="task-new:step:1", ttl_seconds=30,
    )
    assert new[0].generation == 2
    assert manager.release(robot_id=ROBOT, owner_id="task-old", operation_id="task-old:step:1") == 0
    reopened = FireClawGateway(gateway.config, plugin_services={SERVICE: witness})
    assert reopened.resource_leases.admission_state()["closed"] is False


def test_gateway_restart_in_same_simulator_keeps_freeze_even_if_stopped(tmp_path):
    gateway, witness = _setup(tmp_path)
    gateway.robot.simulation_runtime_instance = lambda: _instance(
        started=datetime.now(timezone.utc) - timedelta(minutes=5)
    )
    gateway._simulation_recovery.start()
    assert gateway.resource_leases.admission_state()["closed"] is True
    assert gateway._simulation_recovery.state["reason_code"] == "simulation_runtime_not_restarted"
    assert witness.calls == 0


@pytest.mark.parametrize("operator", [False, True])
def test_operator_stop_remains_sticky_when_runtime_later_reports_lost(tmp_path, operator):
    gateway, _ = _setup(tmp_path, operator=operator)
    if not operator:
        stopped = gateway.emergency_stop(reason="operator stop", operator=operator_from_payload(
            {"operator_id": "test-admin", "role": "admin"}
        ))
        assert stopped["status"] == "emergency_stopped"
    original = gateway.resource_leases.admission_state()
    gateway.resource_leases.close_admission(
        reason="physical_runtime_stop_unconfirmed", task_id="task-later",
        closed_at=datetime.now(timezone.utc).isoformat(),
    )
    frozen = gateway.resource_leases.admission_snapshot()
    assert frozen["source"] == "operator_emergency"
    assert frozen["task_id"] == original["task_id"]
    with pytest.raises(ResourceAdmissionRecoveryError) as caught:
        _recover(gateway.resource_leases, frozen)
    assert caught.value.code == "freeze_requires_manual_recovery"
    restarted = FireClawGateway(gateway.config)
    restarted.robot.simulation_runtime_instance = _instance
    restarted._simulation_recovery.start()
    assert restarted.resource_leases.admission_state()["closed"] is True


@pytest.mark.parametrize("mode", ["real", "dry_run"])
def test_automatic_recovery_is_disabled_outside_live_simulation(tmp_path, mode):
    gateway, witness = _setup(tmp_path)
    gateway.config = replace(
        gateway.config,
        dry_run=mode == "dry_run",
        deployment_profile=replace(gateway.config.deployment_profile, mode="real" if mode == "real" else "simulation"),
    )
    gateway.robot.simulation_runtime_instance = lambda: pytest.fail("must not query runtime")
    gateway._simulation_recovery.start()
    assert gateway.resource_leases.admission_state()["closed"] is True
    assert witness.calls == 0
    with pytest.raises(ResourceAdmissionRecoveryError, match="simulation"):
        _recover(gateway.resource_leases, gateway.resource_leases.admission_snapshot(), runtime_mode=mode)


def test_stop_evidence_is_retried_when_simulator_sensors_become_ready(tmp_path):
    gateway, witness = _setup(tmp_path)
    witness.status = "unknown"
    assert gateway._simulation_recovery.attempt() is False
    assert gateway.resource_leases.admission_state()["closed"] is True
    witness.status = "stopped"
    assert gateway._simulation_recovery.attempt() is True
    assert gateway.resource_leases.admission_state()["closed"] is False


def test_operator_stop_during_collection_cannot_be_cleared_by_automatic_recovery(tmp_path):
    gateway, witness = _setup(tmp_path)
    witness.after_collect = lambda: gateway.emergency_stop(
        reason="operator during recovery", operator=operator_from_payload(
            {"operator_id": "test-admin", "role": "admin"}
        ),
    )
    assert gateway._simulation_recovery.attempt() is True
    assert gateway.resource_leases.admission_state()["source"] == "operator_emergency"
    assert gateway._emergency_stop.active is True
    assert not any(e["type"] == "resource_admission.recovered" for e in gateway.events.latest_events(limit=20))


def test_new_runtime_lease_is_not_retired(tmp_path):
    gateway, _ = _setup(tmp_path, old_lease=True)
    with gateway.runtime_state.transaction() as connection:
        connection.execute(
            "UPDATE resource_leases SET acquired_at = ?",
            (datetime.now(timezone.utc).isoformat(),),
        )
    assert gateway._simulation_recovery.attempt() is False
    frozen = gateway.resource_leases.admission_snapshot()
    with pytest.raises(ResourceAdmissionRecoveryError, match="new runtime"):
        _recover(gateway.resource_leases, frozen)
    assert gateway.resource_leases.admission_state()["closed"] is True
    assert len(gateway.resource_leases.active(robot_id=ROBOT)) == 1


def test_restart_during_stop_evidence_collection_invalidates_evidence(tmp_path):
    gateway, _ = _setup(tmp_path)
    instances = iter([_instance(), _instance(runtime_id="gazebo-generation-3")])
    gateway.robot.simulation_runtime_instance = lambda: next(instances)
    assert gateway._simulation_recovery.attempt() is False
    assert gateway._simulation_recovery.state["reason_code"] == "simulation_process_changed"
    assert gateway.resource_leases.admission_state()["closed"] is True


def test_shutdown_during_collection_does_not_open_admission(tmp_path):
    gateway, witness = _setup(tmp_path)
    witness.after_collect = gateway._simulation_recovery._stop.set
    gateway._simulation_recovery.attempt()
    assert gateway.resource_leases.admission_state()["closed"] is True


def test_old_nonterminal_task_is_lost_and_not_replayed_on_recovery(tmp_path, monkeypatch):
    gateway, witness = _setup(tmp_path)
    gateway.task_queue.create(
        task_id="task-unfinished", session_id="operator", command="old action",
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    now = datetime.now(timezone.utc)
    authorization = gateway.execution_authorization_authority.issue(
        request_id="authorization-old", operator_id="test-admin", mission_id="mission-old",
        task_id="task-unfinished", robot_id=ROBOT, scope_hash="scope-old",
        authorized_actions=[{"skill_name": "example_motion", "inputs_hash": "old-inputs",
                             "action_hash": "old-action"}],
        issued_at=now.isoformat(), expires_at=(now + timedelta(minutes=5)).isoformat(),
    )
    gateway._append_event(
        task_id="task-unfinished", session_id="operator", type="task.resume_scheduled",
        payload={"execution_authorization": authorization.to_dict()},
    )
    monkeypatch.setattr(FireClawGateway, "_start_task_worker",
                        lambda *args, **kwargs: pytest.fail("old authorized task was replayed"))
    restarted = FireClawGateway(gateway.config, plugin_services={SERVICE: witness})
    restarted.robot.simulation_runtime_instance = _instance
    restarted._simulation_recovery.attempt()
    assert restarted.task_queue.get("task-unfinished").status == "lost"
    assert restarted._task_controls == {}
    assert restarted.resource_leases.admission_state()["closed"] is False


def test_active_gateway_task_blocks_startup_recovery(tmp_path):
    gateway, _ = _setup(tmp_path, old_lease=True)
    gateway._task_controls["task-active"] = object()
    assert gateway._simulation_recovery.attempt() is False
    assert "gateway_tasks_still_active" in gateway._simulation_recovery.state["blockers"]
    assert gateway.resource_leases.admission_state()["closed"] is True
    assert gateway.resource_leases.active(robot_id=ROBOT)


def test_legacy_explicit_stop_without_source_does_not_become_auto_recoverable(tmp_path):
    gateway, _ = _setup(tmp_path, operator=True)
    previous = gateway.resource_leases.admission_state()
    previous.pop("source")
    gateway.runtime_state.set_flag("resource_admission", previous)
    frozen = gateway.resource_leases.admission_snapshot()
    with pytest.raises(ResourceAdmissionRecoveryError, match="manual"):
        _recover(gateway.resource_leases, frozen)
    assert gateway.resource_leases.admission_state()["closed"] is True


@pytest.mark.parametrize("manually_recovered", [False, True])
def test_legacy_overwritten_operator_stop_is_recognized_from_committed_audit(tmp_path, manually_recovered):
    gateway, _ = _setup(tmp_path)
    previous = gateway.resource_leases.admission_state()
    previous.pop("source")
    gateway.runtime_state.set_flag("resource_admission", previous)
    gateway._append_event(
        task_id="emergency-legacy", session_id="operator", type="emergency_stop.activated",
        payload={"status": "emergency_stopped"},
    )
    if manually_recovered:
        gateway._append_event(
            task_id="recovery-legacy", session_id="operator", type="resource_admission.recovered",
            payload={"status": "recovered"},
        )
    frozen = gateway.resource_leases.admission_snapshot()
    if manually_recovered:
        assert _recover(gateway.resource_leases, frozen)["admission"]["closed"] is False
    else:
        with pytest.raises(ResourceAdmissionRecoveryError, match="manual recovery"):
            _recover(gateway.resource_leases, frozen)
        gateway._simulation_recovery.frozen = frozen
        gateway.robot.simulation_runtime_instance = lambda: pytest.fail("must preserve operator stop")
        gateway._simulation_recovery.start()
        assert gateway.resource_leases.admission_state()["closed"] is True


@pytest.mark.parametrize("change", [
    {"robot_id": "other-robot"}, {"deployment_mode": "real"},
    {"runtime_id": ""}, {"started_at": "bad"},
    {"observed_at": "2026-01-01T00:00:00+00:00", "expires_at": "2026-01-01T00:00:10+00:00"},
    {"started_at": "2026-01-01T00:00:00"},
])
def test_invalid_instance_evidence_never_opens_admission(tmp_path, change):
    gateway, _ = _setup(tmp_path)
    frozen = gateway.resource_leases.admission_snapshot()
    with pytest.raises(ResourceAdmissionRecoveryError):
        _recover(gateway.resource_leases, frozen, runtime_instance={**_instance(), **change})
    assert gateway.resource_leases.admission_state()["closed"] is True


def test_sqlite_revision_change_rejects_stale_recovery(tmp_path):
    gateway, _ = _setup(tmp_path)
    frozen = gateway.resource_leases.admission_snapshot()
    gateway.resource_leases.close_admission(
        reason="physical_runtime_stop_unconfirmed", task_id="task-new-failure",
        closed_at=datetime.now(timezone.utc).isoformat(),
    )
    with pytest.raises(ResourceAdmissionRecoveryError, match="changed"):
        _recover(gateway.resource_leases, frozen)
    assert gateway.resource_leases.admission_state()["task_id"] == "task-new-failure"


def test_unexpired_provider_evidence_cannot_be_reused_after_expiry(tmp_path):
    gateway, _ = _setup(tmp_path)
    report = _stop_report()
    report["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with pytest.raises(ResourceAdmissionRecoveryError, match="stale"):
        _recover(gateway.resource_leases, gateway.resource_leases.admission_snapshot(), stop_evidence=report)
    assert gateway.resource_leases.admission_state()["closed"] is True


def test_process_identity_survives_gateway_restart_and_changes_on_pid_reuse(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    process = proc / "321"
    process.mkdir(parents=True)
    (process / "comm").write_text("gzserver\n")
    (process / "stat").write_text("321 (gzserver) " + " ".join(["0"] * 19 + ["2500"]))
    (proc / "stat").write_text("btime 1700000000\n")
    boot = proc / "sys/kernel/random/boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text("boot-one")
    monkeypatch.setattr(ros_restart.os, "sysconf", lambda name: 100)
    identity, started = ros_restart._process_instance(321, proc_root=proc)
    assert started.timestamp() == 1700000025
    assert ros_restart._process_instance(321, proc_root=proc) == (identity, started)
    boot.write_text("boot-two")
    assert ros_restart._process_instance(321, proc_root=proc)[0] != identity


def test_ros_probe_requires_simulation_clock_and_local_gazebo_clock_owner(monkeypatch):
    class Rpc:
        simulation = True
        owner = "/gazebo"
        pid_calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def getParam(self, caller, key):
            return [1, "", self.simulation]

        def getSystemState(self, caller):
            return [1, "", [[["/clock", [self.owner]]], [], []]]

        def lookupNode(self, caller, name):
            return [1, "", "http://127.0.0.1:9900/"]

        def getPid(self, caller):
            self.pid_calls += 1
            return [1, "node process id", 321]

    rpc = Rpc()
    monkeypatch.setattr(ros_restart.xmlrpc.client, "ServerProxy", lambda *args, **kwargs: rpc)
    monkeypatch.setattr(ros_restart, "_process_instance", lambda pid: (
        "instance", datetime.now(timezone.utc) - timedelta(seconds=30)
    ))
    assert ros_restart.observe_gazebo_instance(robot_id=ROBOT)["runtime_id"] == "instance"
    rpc.simulation = False
    with pytest.raises(ValueError, match="simulation_clock_required"):
        ros_restart.observe_gazebo_instance(robot_id=ROBOT)
    rpc.simulation, rpc.owner = True, "/other_clock"
    with pytest.raises(ValueError, match="clock_owner_unverified"):
        ros_restart.observe_gazebo_instance(robot_id=ROBOT)


def test_remote_ros_slave_is_not_mistaken_for_local_pid():
    assert ros_restart._local_node_uri("http://127.0.0.1:9090/") is True
    assert ros_restart._local_node_uri("http://remote-robot.invalid:9090/") is False
    assert ros_restart._local_node_uri("http://user@localhost:9090/") is False
