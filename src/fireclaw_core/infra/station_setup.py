"""First-run connection to a commissioned Robot Gateway from an operator station."""

from __future__ import annotations

from dataclasses import dataclass, field
from getpass import GetPassWarning, getpass
from ipaddress import IPv4Address
import json
from pathlib import Path
import ssl
from typing import Any, Callable, TextIO
from urllib.error import URLError
from urllib.parse import urlsplit
import warnings

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.config.secrets import SecretManager
from fireclaw_core.evaluation.artifacts import sha256_file
from fireclaw_core.gateway.auth import resolve_gateway_api_token
from fireclaw_core.gateway.config import load_config
from fireclaw_core.gateway.transport import GatewayTlsClientConfig, validate_gateway_url
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.infra.user_setup import _atomic_replace_json, _ensure_private_directory
from fireclaw_core.mission.runtime_identity import build_gateway_runtime_identity
from fireclaw_core.subagent.subagent_client import RobotSubagentClient


_TOKEN_ENV = "FIRECLAW_ROBOT_GATEWAY_TOKEN"
_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class StationConnection:
    home: Path
    profile_path: Path
    profile_sha256: str
    runtime_mode: str
    robot: RobotRegistryEntry
    tls: GatewayTlsClientConfig
    token: str = field(repr=False)
    observer: bool = False

    def verify(self) -> dict[str, Any]:
        """Read the expected vehicle's live identity over the configured TLS channel."""
        try:
            state = RobotSubagentClient(
                timeout_seconds=5.0,
                api_token=self.token,
                tls=self.tls,
                allow_plaintext_loopback=False,
            ).get_state(self.robot)
        except (ssl.SSLError, URLError) as exc:
            if isinstance(getattr(exc, "reason", exc), ssl.SSLError):
                raise ValueError("车端证书校验失败。请核对部署人员提供的证书和连接地址。") from None
            raise ValueError("连不上车端。请检查车端是否在线，以及两端是否在部署人员指定的网络上。") from None
        except OSError:
            raise ValueError("车端连接失败。请检查网络以及配置文件旁的证书文件。") from None
        except ValueError:
            raise ValueError("无法读取车端状态。请核对部署配置和 FireClaw 版本。") from None
        if state.get("http_status") in {401, 403}:
            raise ValueError("车端拒绝了连接凭据。请向部署人员核对访问令牌。")
        robot_state = state.get("robot_state")
        if state.get("http_status") or not isinstance(robot_state, dict):
            raise ValueError("车端没有返回机器人状态。请确认连接地址指向 Robot Gateway。")
        if robot_state.get("robot_id") != self.robot.robot_id:
            raise ValueError(f"车端返回的机器人身份与配置不符。配置要求 {self.robot.robot_id}。")
        if self.observer and (robot_state.get("read_only") is not True
                              or robot_state.get("motion_authorized") is not False):
            raise ValueError("车端未返回只读状态，已停止连接。")
        return robot_state

    def serve_arguments(self, *, port: int) -> list[str]:
        if self.observer:
            raise ValueError("只读连接不能启动任务网关。")
        args = [
            "serve",
            "--config", str(self.profile_path),
            "--runtime-root", str(self.home),
            "--host", "127.0.0.1",
            "--port", str(port),
            "--data-dir", str(self.home / "data"),
            "--robot-profile", str(self.profile_path),
            "--embodied-runtime-mode", self.runtime_mode,
        ]
        for flag, value in (
            ("--robot-gateway-ca-file", self.tls.ca_file),
            ("--robot-gateway-client-cert-file", self.tls.cert_file),
            ("--robot-gateway-client-key-file", self.tls.key_file),
        ):
            if value is not None:
                args.extend((flag, value))
        return args


def configure_station(
    profile_path: Path,
    *,
    runtime_root: Path | None = None,
    token: str,
) -> StationConnection:
    home = _station_home(runtime_root)
    connection = _station_from_profile(home, profile_path, token)
    return save_verified_connection(connection)


def save_verified_connection(connection: StationConnection) -> StationConnection:
    home = connection.home
    connection.verify()
    if sha256_file(connection.profile_path) != connection.profile_sha256:
        raise ValueError("核验期间配置发生变化。请重新运行上位机设置。")
    _ensure_private_directory(home)
    _station_secrets(home, connection.profile_sha256).set_secret(
        _TOKEN_ENV, connection.token
    )
    _atomic_replace_json(
        home / "connection.json",
        {
            "schema_version": _SCHEMA_VERSION,
            "profile_path": str(connection.profile_path),
            "profile_sha256": connection.profile_sha256,
            **({"observer": True} if connection.observer else {}),
        },
    )
    return connection


def station_record(runtime_root: Path | None = None) -> dict[str, Any]:
    """Read the local connection pointer without opening a socket or a secret."""
    home = _station_home(runtime_root)
    state_path = home / "connection.json"
    if state_path.is_symlink() or not state_path.is_file():
        raise ValueError("请先运行 fireclaw setup 并选择上位机。")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != _SCHEMA_VERSION
        or not isinstance(state.get("profile_path"), str)
        or not Path(state["profile_path"]).is_absolute()
        or not isinstance(state.get("profile_sha256"), str)
    ):
        raise ValueError("上位机配置记录无法读取。请重新运行上位机设置。")
    path = Path(state["profile_path"])
    if path.is_symlink() or not path.is_file() or sha256_file(path) != state["profile_sha256"]:
        raise ValueError("上位机配置已移动或变更。请使用部署人员交付的配置重新设置。")
    return state


def forget_observer(runtime_root: Path, expected_sha: str) -> None:
    """Forget only the selected read-only station credential, never a deployment."""
    home = _station_home(runtime_root)
    record = station_record(runtime_root)
    if record.get("observer") is not True or record["profile_sha256"] != expected_sha:
        raise ValueError("配对已更改或当前使用部署配置，请重新检查。")
    profile = Path(record["profile_path"])
    if profile.parent.parent != home / "paired" or profile.parent.is_symlink():
        raise ValueError("配对记录路径无效。")
    store = _station_secrets(home, expected_sha)
    if store.get_secret(_TOKEN_ENV, env_fallback=False) and not store.delete_secret(_TOKEN_ENV):
        raise OSError("Could not remove the station credential")
    if station_record(runtime_root) != record:
        raise ValueError("配对已更改，请重新检查。")
    (home / "connection.json").unlink()


def load_station_connection(
    runtime_root: Path | None = None, *, observer_only: bool = False, local_only: bool = False,
) -> StationConnection:
    home = _station_home(runtime_root)
    state = station_record(runtime_root)
    path = Path(state["profile_path"])
    if (observer_only or local_only) and state.get("observer") is not True:
        raise ValueError("Read-only pairing required")
    if local_only and not IPv4Address(json.loads(path.read_text("utf-8"))["address"]).is_loopback:
        raise ValueError("Loopback pairing required")
    secrets = _station_secrets(home, state["profile_sha256"])
    token = secrets.get_secret(_TOKEN_ENV, env_fallback=False)
    if state.get("observer") is True:
        from fireclaw_core.infra.pairing_setup import reopen_observer

        return reopen_observer(home, path, state["profile_sha256"], token)
    connection = _station_from_profile(home, path, token)
    if connection.profile_sha256 != state["profile_sha256"]:
        raise ValueError("上位机配置已变更。请重新运行上位机设置。")
    connection.verify()
    return connection


def _station_from_profile(
    home: Path,
    path: Path,
    token: str | None,
) -> StationConnection:
    if not isinstance(token, str) or not 1 <= len(token) <= 4096 or any(
        not 33 <= ord(char) <= 126 for char in token
    ):
        raise ValueError("请输入部署人员提供的有效车端访问令牌。")
    authored = path.expanduser()
    if authored.is_symlink() or not authored.is_file():
        raise ValueError("请选择部署人员交付的上位机 Profile 文件。")
    path = authored.resolve(strict=True)
    profile = load_robot_capability_profile(path)
    identity = build_gateway_runtime_identity(path)
    if identity.profile_sha256 is None or identity.runtime_mode is None:
        raise ValueError("该文件缺少上位机所需的 Robot Profile 内容。")
    if not profile.enabled:
        raise ValueError("此机器人已在配置中停用。请联系部署人员。")
    validate_gateway_url(profile.base_url, allow_plaintext_loopback=False)
    url = urlsplit(profile.base_url)
    if url.path or "?" in profile.base_url or "#" in profile.base_url or url.port == 0:
        raise ValueError("车端连接地址应为 HTTPS 主机地址，可附端口。")
    config = load_config(path)
    if config.get("robot_gateway_client_api_token"):
        raise ValueError("请向部署人员索取无明文车端令牌的 Profile。令牌应通过向导单独输入。")
    if config.get("embodied_runtime_mode") not in {None, identity.runtime_mode}:
        raise ValueError("上位机配置的任务运行模式与部署模式不一致。")

    def tls_path(setting: str) -> str | None:
        value = config.get(f"robot_gateway_client_tls_{setting}")
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("上位机配置中的证书路径无效。")
        return str((path.parent / Path(value).expanduser()).resolve(strict=True))

    return StationConnection(
        home=home,
        profile_path=path,
        profile_sha256=identity.profile_sha256,
        runtime_mode=identity.runtime_mode,
        robot=RobotRegistryEntry(
            robot_id=profile.robot_id,
            base_url=profile.base_url,
            capabilities=profile.capabilities,
        ),
        tls=GatewayTlsClientConfig(
            ca_file=tls_path("ca_file"),
            cert_file=tls_path("cert_file"),
            key_file=tls_path("key_file"),
        ),
        token=token,
    )


def _station_home(runtime_root: Path | None) -> Path:
    home = resolve_fireclaw_runtime_root(configured=runtime_root) / "station"
    if home.is_symlink():
        raise ValueError("上位机目录须由当前用户直接管理。")
    return home


def _station_secrets(home: Path, profile_sha: str) -> SecretManager:
    parent = home / "credentials"
    revision = parent / profile_sha
    _ensure_private_directory(parent)
    _ensure_private_directory(revision)
    path = revision / "credentials.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("上位机凭据存储路径无效。")
    return SecretManager(path)


def read_station_inputs(
    *,
    profile_path: Path | None,
    interactive: bool,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> tuple[Path, str]:
    if profile_path is None:
        raise ValueError("首次配对请在终端运行 ./fireclaw setup 并选择 3。"
                         "连接已部署的任务网关可指定 --profile。")
    token = resolve_gateway_api_token(None, env_var=_TOKEN_ENV)
    if token is None and interactive:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            try:
                token = getpass("请输入部署人员提供的车端访问令牌：", stream=out)
            except GetPassWarning:
                raise ValueError("当前终端无法隐藏输入。请打开交互式终端重试。") from None
    if not token:
        raise ValueError(f"请在交互式终端输入车端令牌，或通过 {_TOKEN_ENV} 提供。")
    return profile_path, token
