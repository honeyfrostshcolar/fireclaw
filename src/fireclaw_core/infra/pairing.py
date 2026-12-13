"""Local vehicle identity and single-use, certificate-bound SPAKE2 pairing."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from spake2 import SPAKE2_A, SPAKE2_B

from fireclaw_core.infra.user_setup import _atomic_replace_json, _safe_child

CODE_TTL = 300
MAX_ATTEMPTS = 5
_CONTEXT = b"FireClaw/vehicle-observer/v1"
_REJECTED = "配对未通过，请核对车辆和配对码。过期或尝试次数用完时，请在车端按 R 换码。"


def private_write(path: Path, data: bytes) -> None:
    """Publish a complete local file without exposing intermediate contents."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _certificate(name: str, key: ec.EllipticCurvePrivateKey, days: int) -> x509.CertificateBuilder:
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .serial_number(x509.random_serial_number()).public_key(key.public_key())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))


@dataclass(frozen=True)
class VehicleIdentity:
    """Only the public trust anchor leaves the vehicle."""

    ca: bytes = field(repr=False)

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.ca).hexdigest()

    @property
    def name(self) -> str:
        return "FireClaw-" + self.fingerprint[:10].upper()

    @property
    def context(self) -> bytes:
        return _CONTEXT + bytes.fromhex(self.fingerprint)


def prepare_identity(home: Path, addresses: list[str]) -> VehicleIdentity:
    """Keep a per-install authority, issue a server cert for current LAN addresses."""
    path = _safe_child(home, "identity.json")
    if not path.exists():
        if _safe_child(home, "station.json").exists():
            raise ValueError("车端身份文件缺失，已暂停连接。请恢复车端数据目录。")
        root_key = ec.generate_private_key(ec.SECP256R1())
        name = "FireClaw-" + secrets.token_hex(12)
        root = (_certificate(name, root_key, 3650)
                .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.KeyUsage(False, False, False, False, False, True, True,
                                              False, False), critical=True)
                .sign(root_key, hashes.SHA256()))
        _atomic_replace_json(path, {"key": _pem(root_key).decode("ascii"),
                                    "ca": root.public_bytes(serialization.Encoding.PEM).decode("ascii")})
    record = json.loads(path.read_text(encoding="ascii"))
    if (not isinstance(record, dict) or not isinstance(record.get("ca"), str)
            or not isinstance(record.get("key"), str)):
        raise ValueError("车端身份记录无效。")
    root = x509.load_pem_x509_certificate(record["ca"].encode("ascii"))
    root_key = serialization.load_pem_private_key(record["key"].encode("ascii"), password=None)
    if not isinstance(root_key, ec.EllipticCurvePrivateKey) or root_key.public_key() != root.public_key():
        raise ValueError("车端身份校验失败。")
    identity = VehicleIdentity(root.public_bytes(serialization.Encoding.DER))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (_certificate(identity.name, key, 365).issuer_name(root.subject)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
                           critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(IPv4Address(ip)) for ip in addresses]), critical=False)
            .sign(root_key, hashes.SHA256()))
    private_write(_safe_child(home, "server.key"), _pem(key))
    private_write(_safe_child(home, "server.pem"), cert.public_bytes(serialization.Encoding.PEM))
    return identity


def _finish(exchange, message: str, role: bytes) -> bytes:
    try:
        peer = base64.b64decode(message, validate=True)
        if len(peer) != 33 or peer[:1] != role:
            raise ValueError
        return exchange.finish(peer)
    except Exception as exc:
        # The library has multiple error classes for invalid group elements.
        raise ValueError(_REJECTED) from exc


def _derive(key: bytes, purpose: bytes) -> str:
    return hmac.digest(key, _CONTEXT + b"/" + purpose, "sha256").hex()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class PairingWindow:
    """One active station. A replacement is committed only after key confirmation."""

    def __init__(self, home: Path, identity: VehicleIdentity, *, clock=time.monotonic) -> None:
        self.identity = identity
        self._clock = clock
        self._file = _safe_child(home, "station.json")
        self._lock = threading.Lock()
        self._token_hash = ""
        self._code = ""
        self._pending: dict[str, tuple[str, str]] = {}
        self._expires = 0.0
        self._remaining = 0
        self.pairing_revision = 0
        if self._file.exists():
            record = json.loads(self._file.read_text(encoding="ascii"))
            if (not isinstance(record, dict) or record.get("vehicle") != identity.fingerprint
                    or not isinstance(record.get("token_hash"), str)
                    or not re.fullmatch("[0-9a-f]{64}", record["token_hash"])):
                raise ValueError("车端配对记录无效。")
            self._token_hash = record["token_hash"]

    @property
    def paired(self) -> bool:
        return bool(self._token_hash)

    def accepts(self, header: str) -> bool:
        if not re.fullmatch(r"Bearer [a-f0-9]{64}", header):
            return False
        return hmac.compare_digest(self._token_hash, _hash(header[7:]))

    def renew(self) -> str:
        with self._lock:
            self._pending.clear()
            self._code = f"{secrets.randbelow(1000000):06d}"
            self._remaining = MAX_ATTEMPTS
            self._expires = self._clock() + CODE_TTL
            return self._code

    @property
    def available(self) -> bool:
        return bool(self._code and self._remaining and self._clock() < self._expires)

    def start(self, message: str) -> dict[str, str]:
        with self._lock:
            if not self.available:
                raise ValueError(_REJECTED)
            self._remaining -= 1
            exchange = SPAKE2_B(self._code.encode(), idA=_CONTEXT, idB=self.identity.context)
            reply = exchange.start()
            key = _finish(exchange, message, b"A")
            ticket = secrets.token_hex(16)
            self._pending[ticket] = (_derive(key, b"station"), _hash(_derive(key, b"read-token")))
            return {"ticket": ticket, "reply": base64.b64encode(reply).decode("ascii"),
                    "proof": _derive(key, b"vehicle")}

    def confirm(self, ticket: str, proof: str) -> None:
        with self._lock:
            item = self._pending.pop(ticket, None)
            if (not item or self._clock() >= self._expires or not proof.isascii()
                    or not hmac.compare_digest(item[0], proof)):
                raise ValueError(_REJECTED)
            _atomic_replace_json(self._file, {"vehicle": self.identity.fingerprint, "token_hash": item[1]})
            self._token_hash = item[1]
            self._pending.clear()
            self._code = ""
            self.pairing_revision += 1


def authenticate(identity: VehicleIdentity, code: str,
                 post: Callable[[str, dict[str, str]], dict[str, str]]) -> str:
    """Check both proofs. The short code and the resulting bearer never go in pairing messages."""
    if not re.fullmatch("[0-9]{6}", code):
        raise ValueError("请输入车端显示的 6 位数字。")
    exchange = SPAKE2_A(code.encode(), idA=_CONTEXT, idB=identity.context)
    request = base64.b64encode(exchange.start()).decode("ascii")
    response = post("/pair/start", {"message": request})
    key = _finish(exchange, response.get("reply", ""), b"B")
    proof = response.get("proof", "")
    if not proof.isascii() or not hmac.compare_digest(proof, _derive(key, b"vehicle")):
        raise ValueError(_REJECTED)
    confirmation = {"ticket": response.get("ticket", ""), "proof": _derive(key, b"station")}
    if post("/pair/confirm", confirmation) != {"status": "paired"}:
        raise ValueError(_REJECTED)
    return _derive(key, b"read-token")
