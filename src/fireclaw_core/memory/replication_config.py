"""Startup wiring for the existing authenticated memory replication protocol.

Secrets are supplied by environment or owner-only files, never model context.
Optional local key provisioning is strictly for same-host simulation.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from typing import Any, Mapping

from fireclaw_core.memory.replication_security import (
    ReplicationClientSecurity,
    ReplicationNonceCache,
    ReplicationPeerPolicy,
    ReplicationServerSecurity,
    ReplicationSigningIdentity,
)


class ConfiguredReplicationKeys:
    def __init__(self, identity: ReplicationSigningIdentity, keys: Mapping[tuple[str, str], bytes]) -> None:
        self._identity = identity
        self._keys = dict(keys)

    def signing_key(self, key_id: str) -> bytes:
        if key_id != self._identity.key_id:
            raise KeyError("Unknown replication signing key")
        return self.verification_key(self._identity.peer_id, key_id)

    def verification_key(self, peer_id: str, key_id: str) -> bytes:
        return self._keys[(peer_id, key_id)]


def _key_file(path: Path, *, create: bool) -> bytes:
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent = path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            raise ValueError("Replication key directory must not be writable by other users")
        # Publish a completely written key atomically without replacing any
        # existing key, even if Mission and Robot start concurrently.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(secrets.token_bytes(32))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError("Replication key file must be an owner-only regular file")
        secret = os.read(descriptor, 4097)
    finally:
        os.close(descriptor)
    if not 32 <= len(secret) <= 4096:
        raise ValueError("Replication keys must contain 32 to 4096 bytes")
    return secret


def load_replication_security(
    config: dict[str, Any] | None, *, role: str, runtime_mode: str | None,
    robot_id: str | None = None, local_only: bool = False,
) -> ReplicationClientSecurity | ReplicationServerSecurity | None:
    if config is None:
        return None
    if not isinstance(config, dict):
        raise ValueError("memory_replication must be a table")
    if not config:
        return None
    if set(config) - {"mission_peer_id", "peers", "auto_create_local_keys"}:
        raise ValueError("Unknown memory_replication configuration field")
    if runtime_mode not in {"real", "simulation", "replay"} or role not in {"mission", "robot"}:
        raise ValueError("Replication requires an explicit role and embodied runtime mode")
    create = config.get("auto_create_local_keys", False)
    if not isinstance(create, bool):
        raise ValueError("auto_create_local_keys must be boolean")
    if create and (runtime_mode != "simulation" or not local_only):
        raise ValueError("Automatic replication keys require same-host loopback simulation")
    mission_id = config.get("mission_peer_id", "mission-gateway")
    peers = config.get("peers")
    if not isinstance(peers, list) or not 2 <= len(peers) <= 33:
        raise ValueError("memory_replication.peers requires a Mission and 1 to 32 Robot peers")
    identities: dict[str, ReplicationSigningIdentity] = {}
    keys: dict[tuple[str, str], bytes] = {}
    key_ids: set[str] = set()
    for peer in peers:
        if not isinstance(peer, dict) or set(peer) - {"peer_id", "key_id", "key_file", "key_env"}:
            raise ValueError("Invalid replication peer configuration")
        peer_id, key_id = peer.get("peer_id"), peer.get("key_id")
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)
               for value in (peer_id, key_id)):
            raise ValueError("Invalid replication peer or key identity")
        if peer_id in identities or key_id in key_ids:
            raise ValueError("Replication peer and key identities must be unique")
        if bool(peer.get("key_file")) == bool(peer.get("key_env")):
            raise ValueError("Each replication peer requires exactly one key_file or key_env")
        if peer.get("key_file"):
            secret = _key_file(Path(peer["key_file"]), create=create)
        else:
            value = os.environ.get(peer["key_env"], "")
            secret = value.encode("utf-8")
            if not 32 <= len(secret) <= 4096:
                raise ValueError("Replication key environment variable is missing or invalid")
        identities[peer_id] = ReplicationSigningIdentity(peer_id, key_id)
        key_ids.add(key_id)
        keys[(peer_id, key_id)] = secret
    if mission_id not in identities or (role == "robot" and robot_id not in identities):
        raise ValueError("Replication identity is not configured")
    robot_ids = set(identities) - {mission_id}
    if not robot_ids or mission_id == robot_id:
        raise ValueError("Mission and Robot replication identities must be distinct")

    def policy(target: str) -> ReplicationPeerPolicy:
        return ReplicationPeerPolicy(
            policy_id=f"memory:{mission_id}:{target}:{runtime_mode}:standard",
            peer_id=mission_id, allowed_robot_ids=frozenset({target}),
            allowed_runtime_modes=frozenset({runtime_mode}),
            allowed_sensitivities=frozenset({"standard"}),
        )

    identity = identities[mission_id if role == "mission" else robot_id]
    provider = ConfiguredReplicationKeys(identity, keys)
    if role == "mission":
        return ReplicationClientSecurity(
            identity=identity, key_provider=provider,
            robot_policies={target: policy(target) for target in robot_ids},
            nonce_cache=ReplicationNonceCache(),
        )
    return ReplicationServerSecurity(
        identity=identity, key_provider=provider,
        peer_policies={mission_id: policy(robot_id)}, nonce_cache=ReplicationNonceCache(),
    )
