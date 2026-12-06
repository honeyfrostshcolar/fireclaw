from __future__ import annotations

from pathlib import Path

import pytest

from fireclaw_core.memory.replication_config import load_replication_security


def replication_config(tmp_path):
    return {
        "mission_peer_id": "mission-gateway", "auto_create_local_keys": True,
        "peers": [
            {"peer_id": "mission-gateway", "key_id": "mission-v1", "key_file": str(tmp_path / "keys/mission.key")},
            {"peer_id": "robot-1", "key_id": "robot-v1", "key_file": str(tmp_path / "keys/robot.key")},
        ],
    }


def test_same_host_keys_are_stable_private_and_injected_for_both_roles(tmp_path):
    config = replication_config(tmp_path)
    mission = load_replication_security(config, role="mission", runtime_mode="simulation", local_only=True)
    robot = load_replication_security(config, role="robot", runtime_mode="simulation", robot_id="robot-1", local_only=True)
    for item in config["peers"]:
        path = Path(item["key_file"])
        assert path.stat().st_mode & 0o777 == 0o600
        secret = path.read_bytes()
        assert len(secret) == 32
        assert mission.key_provider.verification_key(item["peer_id"], item["key_id"]) == secret
        assert robot.key_provider.verification_key(item["peer_id"], item["key_id"]) == secret
    assert mission.robot_policies["robot-1"] == robot.peer_policies["mission-gateway"]
    assert mission.identity.peer_id == "mission-gateway"
    assert robot.identity.peer_id == "robot-1"
    with pytest.raises(KeyError):
        robot.key_provider.signing_key("mission-v1")
    second = load_replication_security(config, role="mission", runtime_mode="simulation", local_only=True)
    assert mission.key_provider.signing_key("mission-v1") == second.key_provider.signing_key("mission-v1")


@pytest.mark.parametrize("mode,local", [("real", True), ("replay", True), ("simulation", False)])
def test_auto_provisioning_cannot_expand_to_real_or_remote(tmp_path, mode, local):
    with pytest.raises(ValueError, match="same-host loopback simulation"):
        load_replication_security(replication_config(tmp_path), role="mission", runtime_mode=mode, local_only=local)
    assert not (tmp_path / "keys").exists()


def test_preprovisioned_environment_keys_work_for_real_without_local_generation(tmp_path, monkeypatch):
    config = replication_config(tmp_path)
    config["auto_create_local_keys"] = False
    for index, peer in enumerate(config["peers"]):
        peer.pop("key_file")
        peer["key_env"] = f"FIRECLAW_TEST_PEER_{index}"
        monkeypatch.setenv(peer["key_env"], "unit-test-only-key-material-" + str(index) * 32)
    security = load_replication_security(config, role="mission", runtime_mode="real")
    assert security.robot_policies["robot-1"].allowed_runtime_modes == {"real"}
    assert security.robot_policies["robot-1"].allowed_sensitivities == {"standard"}
    assert not (tmp_path / "keys").exists()


@pytest.mark.parametrize("failure", ["short", "permissions", "symlink", "unknown", "missing_identity", "duplicate"])
def test_invalid_keys_and_configuration_fail_closed(tmp_path, failure):
    config = replication_config(tmp_path)
    load_replication_security(config, role="mission", runtime_mode="simulation", local_only=True)
    path = Path(config["peers"][0]["key_file"])
    if failure == "short":
        path.write_bytes(b"short")
    elif failure == "permissions":
        path.chmod(0o644)
    elif failure == "symlink":
        alias = tmp_path / "alias.key"
        alias.symlink_to(path)
        config["peers"][0]["key_file"] = str(alias)
    elif failure == "unknown":
        config["unsafe_unsigned"] = True
    elif failure == "missing_identity":
        config["mission_peer_id"] = "not-configured"
    elif failure == "duplicate":
        config["peers"][1]["key_id"] = config["peers"][0]["key_id"]
    with pytest.raises((ValueError, OSError)):
        load_replication_security(config, role="mission", runtime_mode="simulation", local_only=True)


def test_absent_configuration_does_not_provision_anything(tmp_path):
    assert load_replication_security(None, role="mission", runtime_mode=None) is None
    assert list(tmp_path.iterdir()) == []


def test_mission_server_assembles_authenticated_replication_without_opening_a_socket(tmp_path, monkeypatch):
    from fireclaw_core.gateway.serve import start_server
    from fireclaw_core.mission.mission_gateway import MissionGateway

    monkeypatch.setattr(MissionGateway, "start", lambda self: None)
    gateway = start_server(
        data_dir=tmp_path / "mission", embodied_runtime_mode="simulation",
        memory_replication=replication_config(tmp_path),
    )
    assert gateway._server is None and gateway._thread is None
    assert gateway.replication_security is not None
    assert gateway.memory_reconciler is not None
    assert gateway.subagent_client.replication_identity == gateway.replication_security.identity
    assert gateway.subagent_client.replication_key_provider is gateway.replication_security.key_provider


def test_robot_gateway_assembles_replication_security_without_starting_runtime(tmp_path):
    from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig

    gateway = FireClawGateway(GatewayConfig(
        adapter="dry-run", robot_id="robot-1", extension_paths=(),
        memory_path=str(tmp_path / "robot-memory.jsonl"),
        embodied_memory_path=str(tmp_path / "robot-embodied.jsonl"), embodied_runtime_mode="simulation",
        memory_replication=replication_config(tmp_path),
    ))
    assert gateway._server is None and gateway._thread is None
    assert gateway.replication_security.identity.peer_id == "robot-1"
    assert gateway.memory_replication_exporter is not None


def test_http_replication_round_trip_uses_startup_security(tmp_path, monkeypatch):
    import json
    from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
    from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
    from fireclaw_core.gateway.serve import start_server
    from fireclaw_core.memory.embodied_memory import EmbodiedMemoryEvent, MemoryEventProvenance
    from fireclaw_core.mission.mission_gateway import MissionGateway

    config = replication_config(tmp_path)
    robot = FireClawGateway(GatewayConfig(
        adapter="dry-run", robot_id="robot-1", extension_paths=(), host="127.0.0.1", port=0,
        api_token="unit-test-gateway-token",
        memory_path=str(tmp_path / "robot-legacy.jsonl"), embodied_memory_path=str(tmp_path / "robot-embodied.jsonl"),
        embodied_runtime_mode="simulation", memory_replication=config,
    ))
    robot.embodied_memory.append_event(EmbodiedMemoryEvent(
        event_id="rgb-capture", mission_id="mission-old", event_type="observation",
        payload={"observation_kind": "rgb_frame", "image": {"sha256": "a" * 64}},
        runtime_mode="simulation", source_type="test-camera", robot_id="robot-1",
        observed_at="2026-10-20T06:00:00+00:00",
        provenance=MemoryEventProvenance(producer_type="robot_adapter", producer_id="test-camera",
                                        evidence_kind="runtime_evidence"),
    ))
    robot.start()
    try:
        data_dir = tmp_path / "mission"
        data_dir.mkdir()
        (data_dir / "robots.json").write_text(json.dumps({"robots": [
            {"robot_id": "robot-1", "base_url": robot.base_url},
        ]}))
        monkeypatch.setattr(MissionGateway, "start", lambda self: None)
        mission = start_server(data_dir=data_dir, embodied_runtime_mode="simulation",
                               memory_replication=config, robot_gateway_api_token="unit-test-gateway-token")
        mission.conversation_history.append(operator_id=DEFAULT_LOCAL_OPERATOR.operator_id, conversation_id="default",
            role="context", mission_id="mission-old", content={"kind": "mission_link", "command": "past camera task"})
        mission.mission_agent.mission_memory.ingest_transcript(mission_id="mission-old", entry_type="plan",
            content={"plan": {"subtasks": [{"robot_id": "robot-1"}]}})
        page = mission._make_task_history_reader(DEFAULT_LOCAL_OPERATOR, "default")("mission-old", view="visual")
        assert page["robot_memory_sync"]["status"] == "synced"
        assert page["records"][0]["record_id"] == "rgb-capture"
        assert mission._server is None
    finally:
        robot.stop()
