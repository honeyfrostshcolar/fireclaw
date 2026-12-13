"""First-use pairing and re-opening a certificate-bound, read-only station."""

from __future__ import annotations

from contextlib import contextmanager
from getpass import GetPassWarning, getpass
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import select
import ssl
import sys
import threading
import time
from typing import Any, Callable, TextIO
import warnings

from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.evaluation.artifacts import sha256_file
from fireclaw_core.gateway.transport import GatewayTlsClientConfig
from fireclaw_core.infra.pairing import VehicleIdentity, private_write
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.infra.station_setup import (
    StationConnection, _station_home, save_verified_connection,
)
from fireclaw_core.infra.user_setup import (
    _atomic_replace_json, _auto_vehicle_setup, _ensure_private_directory,
    _private_child_directory, _safe_child,
)
from fireclaw_core.infra.vehicle_link import Offer, VehicleLink, discover, redeem


def _connection(home: Path, profile: Path, offer: Offer, token: str) -> StationConnection:
    ca = _safe_child(profile.parent, "vehicle-ca.pem")
    if not ca.is_file() or ca.read_text("ascii") != ssl.DER_cert_to_PEM_cert(offer.identity.ca):
        raise ValueError("车端证书缺失或已更改。请重新配对。")
    return StationConnection(
        home=home, profile_path=profile, profile_sha256=sha256_file(profile), runtime_mode="real",
        robot=RobotRegistryEntry(offer.identity.name, offer.url, ("status",)),
        tls=GatewayTlsClientConfig(ca_file=str(ca)), token=token, observer=True,
    )


def _save(home: Path, offer: Offer, token: str) -> StationConnection:
    _ensure_private_directory(home)
    paired = _private_child_directory(home, "paired")
    folder = _private_child_directory(paired, offer.identity.fingerprint)
    ca = _safe_child(folder, "vehicle-ca.pem")
    private_write(ca, ssl.DER_cert_to_PEM_cert(offer.identity.ca).encode("ascii"))
    profile = _safe_child(folder, f"{offer.address}-{offer.port}.json")
    _atomic_replace_json(profile, {
        "kind": "vehicle_observer", "address": offer.address, "port": offer.port,
        "vehicle": offer.identity.fingerprint, "read_only": True,
    })
    return save_verified_connection(_connection(home, profile, offer, token))


def reopen_observer(home: Path, path: Path, expected_hash: str, token: str | None) -> StationConnection:
    """Only the previously pinned vehicle may receive the saved credential."""
    if not token:
        raise ValueError("配对凭据缺失，请重新配对。")
    record = json.loads(path.read_text("utf-8"))
    if (not isinstance(record, dict) or record.get("kind") != "vehicle_observer"
            or record.get("read_only") is not True or not isinstance(record.get("address"), str)
            or type(record.get("port")) is not int or not 1024 <= record["port"] <= 65535):
        raise ValueError("连接配置无效，请重新配对。")
    ca = _safe_child(path.parent, "vehicle-ca.pem")
    identity = VehicleIdentity(ssl.PEM_cert_to_DER_cert(ca.read_text("ascii")))
    if (record.get("vehicle") != identity.fingerprint or sha256_file(path) != expected_hash
            or path.parent != home / "paired" / identity.fingerprint):
        raise ValueError("已保存的车端身份不匹配，请重新配对。")
    offer = Offer(identity, str(IPv4Address(record["address"])), record["port"], False)
    current = _connection(home, path, offer, token)
    try:
        current.verify()
        return current
    except (ValueError, OSError):
        for candidate in discover(address=offer.address if IPv4Address(offer.address).is_loopback else None):
            if candidate.identity == identity and candidate.url != offer.url:
                return _save(home, candidate, token)
        raise ValueError("无法连接已配对的小车。请打开车端窗口并检查网络。换车或换码后请运行 "
                         "./fireclaw setup 选择 3 重新配对。") from None


def _code(out: TextIO) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            return getpass("请输入车端显示的 6 位配对码（输入隐藏，回车返回）\n", stream=out).strip()
        except GetPassWarning:
            raise ValueError("当前无法隐藏配对码。请打开终端重试。") from None


def pair_station(runtime_root: Path | None, *, input_fn: Callable[[str], str],
                 out: TextIO, local_only: bool = False) -> StationConnection | None:
    address = None
    while True:
        print("正在搜索同一局域网内的消防机器人…", file=out, flush=True)
        offers = discover(address="127.0.0.1" if local_only else address)
        address = None
        for index, offer in enumerate(offers, 1):
            status = "可配对" if offer.available else "需在车端按 R 换码"
            print(f"  {index}. {offer.identity.name}   {offer.address}   {status}", file=out)
        if not offers:
            print("未发现车辆。请在小车上选 2 并保持窗口打开。两端应连接同一局域网。", file=out)
        choice = input_fn("输入车辆序号或车端显示的 IP，回车重新搜索，Q 取消\n").strip()
        if choice.lower() == "q":
            return None
        if not choice:
            continue
        if "." in choice and not local_only:
            try:
                address = str(IPv4Address(choice))
            except ValueError:
                print("无法识别这个地址。", file=out)
            continue
        if not (choice.isdecimal() and len(choice) <= 2 and 1 <= int(choice) <= len(offers)):
            print("请选择列表中的车辆。", file=out)
            continue
        selected = offers[int(choice) - 1]
        if not selected.available:
            print("请在车端输入 R 并回车，等待显示新码。", file=out)
            continue
        code = _code(out)
        if not code:
            continue
        try:
            token = redeem(selected, code)
        except ValueError as exc:
            print(str(exc), file=out, flush=True)
            continue
        station = _save(_station_home(runtime_root), selected, token)
        print("配对成功，已自动保存连接。下次打开会自动重连。", file=out, flush=True)
        return station


@contextmanager
def _exclusive_vehicle(home: Path):
    import fcntl

    handle = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("车端连接窗口已打开，请回到原窗口。") from None
        yield
    finally:
        os.close(handle)


def _refresh(link: VehicleLink, root: Path, stop: threading.Event) -> None:
    while not stop.wait(15):
        try:
            report = _auto_vehicle_setup(root)["vehicle_adaptation"]
        except (OSError, ValueError):
            report = {"reason": "unconfirmed", "readings": {}, "pending": {}}
        if not stop.is_set():
            link.update(report)


def run_vehicle_link(runtime_root: Path | None, report: dict[str, Any], *,
                     out: TextIO, local_only: bool = False) -> None:
    root = resolve_fireclaw_runtime_root(configured=runtime_root)
    _ensure_private_directory(root)
    home = _private_child_directory(root, "vehicle-link")
    with _exclusive_vehicle(home):
        link = VehicleLink(home, report, bind="127.0.0.1" if local_only else "")
        with link.serving():
            from fireclaw_core.infra.onboarding import remember_role

            remember_role(root, "vehicle", local_only=local_only)

            def display_code() -> None:
                print(f"配对码  {link.window.renew()}  （5 分钟有效，仅可使用一次）", file=out, flush=True)

            print(f"\n只读通信服务已启动\n车辆名称  {link.identity.name}", file=out)
            hosts = [ip for ip in link.addresses if ip != "127.0.0.1"]
            print("车端地址  " + ("、".join(hosts) or "仅限本机，请连接局域网后重新打开"), file=out)
            print("\n车端 3/3　等待上位机连接。请勿分享配对码或将窗口截图发给他人。", file=out)
            if link.window.paired:
                print("已保存上位机配对，等待自动重连。", file=out)
            else:
                display_code()
                print("请在上位机选 3，按向导搜索小车，核对名称后输入配对码。", file=out)
            print("保持此窗口打开。输入 R 并回车换码，换配成功会替换旧上位机。"
                  "输入 Q 并回车退出。", file=out, flush=True)
            stop = threading.Event()
            worker = threading.Thread(target=_refresh, args=(link, root, stop), daemon=True)
            worker.start()
            try:
                revision = link.window.pairing_revision
                available = link.window.available
                while True:
                    if revision != link.window.pairing_revision:
                        revision = link.window.pairing_revision
                        print("配对成功。上位机可查看本车状态。", file=out, flush=True)
                    elif available and not link.window.available:
                        print("配对码已过期或尝试次数用完。请按 R 并回车换码。", file=out, flush=True)
                    available = link.window.available
                    if select.select([sys.stdin], [], [], 0.4)[0]:
                        line = sys.stdin.readline()
                        if not line or line.strip().lower() == "q":
                            break
                        if line.strip().lower() == "r":
                            display_code()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                worker.join(0.5)
                print("已关闭只读通信服务。", file=out)
