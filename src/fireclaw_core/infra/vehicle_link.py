"""LAN discovery and a read-only HTTPS observer, independent of commissioned control."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import json
from pathlib import Path
import secrets
import socket
import ssl
import struct
import threading
import time
from typing import Any, Callable, Iterator

from fireclaw_core.gateway.network_security import ConnectionBudget
from fireclaw_core.gateway.transport import (
    BoundedThreadingHTTPServer,
    GatewayTlsServerConfig,
    build_gateway_server_ssl_context,
)
from fireclaw_core.infra.pairing import PairingWindow, VehicleIdentity, authenticate, prepare_identity

DISCOVERY_PORT = 37655
STATE_PORT = 37656
_PROTOCOL = "fireclaw-observer-v1"
_LOCAL = tuple(IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
))
_CONNECTION_ERROR = "未能验证车端连接。请确认两端连接同一网络、时间正确，并在车端保持配对窗口打开。"


def local_interfaces() -> list[IPv4Interface]:
    """Only directly attached private IPv4 networks. No route probing or address scan."""
    import fcntl

    interfaces = [IPv4Interface("127.0.0.1/8")]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            request = struct.pack("256s", name.encode()[:15])
            try:
                address, mask = (socket.inet_ntoa(fcntl.ioctl(sock, op, request)[20:24])
                                 for op in (0x8915, 0x891B))  # SIOCGIFADDR, SIOCGIFNETMASK
                interface = IPv4Interface(f"{address}/{mask}")
            except (OSError, ValueError):
                continue
            if not interface.ip.is_loopback and any(interface.network.subnet_of(net) for net in _LOCAL):
                interfaces.append(interface)
    return interfaces


def _local(host: str, interfaces: list[IPv4Interface]) -> bool:
    addr = IPv4Address(host)
    return any(addr in interface.network for interface in interfaces)


@dataclass(frozen=True)
class Offer:
    identity: VehicleIdentity
    address: str
    port: int
    available: bool

    @property
    def url(self) -> str:
        return f"https://{self.address}:{self.port}"


def _parse_offer(data: bytes, source: str, nonce: str) -> Offer | None:
    try:
        item = json.loads(data)
        if (not isinstance(item, dict) or item.get("protocol") != _PROTOCOL
                or item.get("nonce") != nonce or type(item.get("available")) is not bool
                or type(item.get("port")) is not int or not 1024 <= item["port"] <= 65535):
            return None
        ca = base64.b64decode(item["ca"], validate=True)
        if not 200 <= len(ca) <= 800:
            return None
        return Offer(VehicleIdentity(ca), source, item["port"], item["available"])
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def discover(*, address: str | None = None, port: int = DISCOVERY_PORT,
             timeout: float = 1.6) -> list[Offer]:
    interfaces = local_interfaces()
    if address is not None:
        if not _local(address, interfaces):
            raise ValueError("请输入同一局域网内的车端地址。")
        targets = [address]
    else:
        targets = [str(i.ip if i.ip.is_loopback else i.network.broadcast_address)
                   for i in interfaces if i.ip.is_loopback or i.network.prefixlen < 31]
    nonce = secrets.token_hex(16)
    query = f"{_PROTOCOL} {nonce}".encode().ljust(1024)
    found: dict[tuple[str, str], Offer] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        for _ in range(2):
            for target in targets:
                try:
                    sock.sendto(query, (target, port))
                except OSError:
                    continue
            end = time.monotonic() + timeout / 2
            while (left := end - time.monotonic()) > 0 and len(found) < 32:
                sock.settimeout(left)
                try:
                    data, (host, sender) = sock.recvfrom(1536)
                except socket.timeout:
                    break
                if sender != port or (address and host != address) or not _local(host, interfaces):
                    continue
                offer = _parse_offer(data, host, nonce)
                if offer:
                    found[(offer.identity.fingerprint, host)] = offer
    return sorted(found.values(), key=lambda item: (item.identity.name, item.address))


def redeem(offer: Offer, code: str) -> str:
    # The broadcast supplies a candidate root, never credentials. Only persist
    # this exact root after both SPAKE2 proofs bind it to the physical code.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3

    def post(path: str, body: dict[str, str]) -> dict[str, str]:
        conn = HTTPSConnection(offer.address, offer.port, context=context, timeout=8.0)
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("本次配对未通过。请到车端按 R 换码后重试。")
            raw = response.read(1025)
            result = json.loads(raw)
            if (len(raw) > 1024 or not isinstance(result, dict)
                    or not all(isinstance(v, str) for v in result.values())):
                raise ValueError(_CONNECTION_ERROR)
            return result
        finally:
            conn.close()

    try:
        context.load_verify_locations(cadata=offer.identity.ca)
        return authenticate(offer.identity, code, post)
    except (OSError, HTTPException, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(_CONNECTION_ERROR) from exc


class _VehicleServer(BoundedThreadingHTTPServer):
    """Bound admission and socket timeout before doing the TLS handshake."""

    def __init__(self, address, handler, tls, interfaces):
        self.context = build_gateway_server_ssl_context(tls)
        self.interfaces = interfaces
        super().__init__(address, handler,
                         connection_budget=ConnectionBudget(total_limit=12, per_client_limit=4),
                         request_header_timeout_seconds=5.0)

    def verify_request(self, request, client_address):
        return (_local(client_address[0], self.interfaces)
                and super().verify_request(request, client_address))

    def finish_request(self, request, client_address):
        try:
            with self.context.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        except OSError:
            pass  # Incomplete handshakes carry no authenticated application data.


class VehicleLink:
    def __init__(self, home: Path, report: dict[str, Any], *, bind: str = "",
                 port: int = STATE_PORT, discovery_port: int = DISCOVERY_PORT,
                 lab_session: Callable[[dict[str, str]], dict[str, Any]] | None = None) -> None:
        self.interfaces = local_interfaces() if not bind else [IPv4Interface(f"{bind}/32")]
        self.home = home
        self.addresses = [str(i.ip) for i in self.interfaces]
        self.identity = prepare_identity(home, self.addresses)
        self.window = PairingWindow(home, self.identity)
        self.bind = bind
        self.port = port
        self.discovery_port = discovery_port
        self.lab_session = lab_session
        self.update(report)

    def update(self, report: dict[str, Any]) -> None:
        # Replace the entire snapshot. Keep paths, topic names, frames, private
        # environment, detailed matching data and raw ROS messages off the wire.
        self.state = {"robot_state": {
            "robot_id": self.identity.name, "read_only": True, "motion_authorized": False,
            "sensor_status": {key: report.get(key) for key in
                              ("observed_at", "readings", "pending", "reason")},
        }}

    def _announce(self, sock: socket.socket, stop: threading.Event) -> None:
        prefix = (_PROTOCOL + " ").encode()
        while not stop.is_set():
            try:
                data, peer = sock.recvfrom(1025)
                if (len(data) != 1024 or not data.startswith(prefix)
                        or not _local(peer[0], self.interfaces)):
                    continue
                nonce = data[len(prefix):].strip()
                if len(nonce) != 32 or any(c not in b"0123456789abcdef" for c in nonce):
                    continue
                payload = {"protocol": _PROTOCOL, "nonce": nonce.decode(), "port": self.port,
                           "available": self.window.available,
                           "ca": base64.b64encode(self.identity.ca).decode("ascii")}
                sock.sendto(json.dumps(payload).encode(), peer)
            except OSError:
                continue

    def _handler(self):
        link = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status: int, payload: dict | None = None):
                body = json.dumps(payload or {}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path != "/state":
                    return self._reply(404)
                if not link.window.accepts(self.headers.get("Authorization", "")):
                    return self._reply(401)
                self._reply(200, link.state)

            def do_POST(self):
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= size <= 512 or "Transfer-Encoding" in self.headers:
                        return self._reply(413)
                    # Read small bodies before replying. Closing a TLS socket with
                    # unread application data can reset it before the 404 arrives.
                    raw = self.rfile.read(size)
                    lab = self.path == "/lab/v1" and link.lab_session is not None
                    if not lab and self.path not in ("/pair/start", "/pair/confirm"):
                        return self._reply(404)
                    if lab and not link.window.accepts(self.headers.get("Authorization", "")):
                        return self._reply(401)
                    if not lab and link.lab_session is not None and link.window.paired:
                        return self._reply(403)
                    if self.headers.get_content_type() != "application/json":
                        return self._reply(400)
                    body = json.loads(raw)
                    if not isinstance(body, dict) or not all(isinstance(v, str) for v in body.values()):
                        return self._reply(400)
                    if lab:
                        result = link.lab_session(body)
                    elif self.path == "/pair/start":
                        result = link.window.start(body["message"])
                    else:
                        link.window.confirm(body["ticket"], body["proof"])
                        result = {"status": "paired"}
                except (KeyError, ValueError, RecursionError):
                    return self._reply(403)
                self._reply(200, result)

        return Handler

    @contextmanager
    def serving(self) -> Iterator[None]:
        tls = GatewayTlsServerConfig(enabled=True, cert_file=str(self.home / "server.pem"),
                                     key_file=str(self.home / "server.key"))
        with _VehicleServer((self.bind, self.port), self._handler(), tls, self.interfaces) as server, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((self.bind, self.discovery_port))
            sock.settimeout(0.3)
            self.port = server.server_port
            self.discovery_port = sock.getsockname()[1]
            stop = threading.Event()
            discovery = threading.Thread(target=self._announce, args=(sock, stop), daemon=True)
            worker = threading.Thread(target=server.serve_forever, args=(0.2,), daemon=True)
            worker.start()
            discovery.start()
            try:
                yield
            finally:
                stop.set()
                server.shutdown()
                discovery.join(2)
                worker.join(2)
