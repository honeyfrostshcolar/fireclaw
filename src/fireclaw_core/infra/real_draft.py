"""Generate fail-closed real-robot draft configurations from passive ROS1 inspection."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
from typing import Any, Mapping

import yaml

from fireclaw_core.infra.runtime_paths import resolve_fireclaw_assets_root, resolve_fireclaw_runtime_root
from fireclaw_core.infra.vehicle_adaptation import _reader, adapt_vehicle_inputs
from fireclaw_core.infra.vehicle_hardware import VehicleHardwareSnapshot, check_vehicle_hardware
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.resources import load_setup_template
from fireclaw_core.sensors.tool_matching import map_file_status

_SAFE_ID_SUB_RE = re.compile(r"[^A-Za-z0-9_-]+")
_ROS_DISTRO_RE = re.compile(r"^[a-z][a-z0-9_]{1,24}$")
_SAFE_ROS_NAME_RE = re.compile(r"^[A-Za-z0-9_/:.-]{1,128}$")
_DEFAULT_ROBOT_ID = "firebot-01"


def _sanitize_robot_id(raw: str | None) -> str:
    if not isinstance(raw, str):
        return _DEFAULT_ROBOT_ID
    cleaned = _SAFE_ID_SUB_RE.sub("", raw.strip())
    if not cleaned or not cleaned[0].isalnum():
        return _DEFAULT_ROBOT_ID
    return cleaned[:64]


def _sanitize_ros_name(raw: Any, fallback: str, *, allow_slash: bool = True) -> str:
    if not isinstance(raw, str):
        return fallback
    value = raw.strip().lstrip("/") if not allow_slash else raw.strip()
    if not value or not _SAFE_ROS_NAME_RE.fullmatch(value):
        return fallback
    return value


def _sanitize_ros_distro(raw: Any) -> str:
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if _ROS_DISTRO_RE.fullmatch(candidate):
            return candidate
    return "noetic"


def _discover_setup_files(distro: str) -> list[str]:
    base = f"/opt/ros/{distro}/setup.bash"
    paths = [base]
    seen = {base}
    prefix_env = os.environ.get("CMAKE_PREFIX_PATH", "")
    for entry in prefix_env.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or cleaned.startswith(f"/opt/ros/{distro}"):
            continue
        candidate = Path(cleaned) / "setup.bash"
        if candidate.is_file():
            resolved = str(candidate)
            if resolved not in seen:
                seen.add(resolved)
                paths.append(resolved)
    return paths


def _default_extensions_path(
    required_plugins: tuple[str, ...] = ("navigation-move-base", "ros1-hardware-safety"),
) -> str:
    candidates = [
        Path(__file__).resolve().parents[3] / "extensions",
        Path.home() / "fireclaw" / "extensions",
        Path(sys.prefix).resolve().parent / "extensions",
        Path(sys.executable).resolve().parents[2] / "extensions",
        Path.cwd() / "extensions",
    ]
    best: tuple[int, int, int] | None = None
    best_path = "/opt/fireclaw/extensions"
    for idx, candidate in enumerate(candidates):
        if not candidate.is_dir() or candidate.is_symlink():
            continue
        plugin_dirs = {
            child.name
            for child in candidate.iterdir()
            if child.is_dir() and not child.is_symlink() and (child / "fireclaw.plugin.json").is_file()
        }
        if not plugin_dirs:
            continue
        matched_required = sum(1 for req in required_plugins if req in plugin_dirs)
        key = (matched_required, len(plugin_dirs), -idx)
        if best is None or key > best:
            best = key
            best_path = str(candidate.resolve())
    return best_path


def _ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Expected regular directory: {path}")
    os.chmod(path, 0o700)
    return path


def _atomic_write_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink output file: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _select_cmd_vel_topic(
    signals: list[Mapping[str, Any]],
    *,
    preferred_prefix: str,
) -> tuple[str, bool]:
    candidates = [
        row["topic"]
        for row in signals
        if row.get("kind") == "velocity_command" and isinstance(row.get("topic"), str)
    ]
    if not candidates:
        return "/cmd_vel", False
    if preferred_prefix:
        for topic in candidates:
            if topic.startswith(preferred_prefix + "/"):
                return _sanitize_ros_name(topic, "/cmd_vel"), True
    return _sanitize_ros_name(candidates[0], "/cmd_vel"), True


def _sample_frame_metadata(topics: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    clean_topics = tuple(t for t in topics if t)
    if not clean_topics:
        return {}
    reader = _reader(clean_topics)
    if reader is None:
        return {}
    sampled: dict[str, dict[str, Any]] = {}
    for topic in clean_topics:
        result = reader.sample_topic(topic, sample_count=1, timeout_seconds=1.5)
        samples = result.get("samples") if isinstance(result, Mapping) else None
        if result.get("status") != "ok" or not isinstance(samples, list) or not samples:
            continue
        last = samples[-1]
        if not isinstance(last, Mapping):
            continue
        header = last.get("header") if isinstance(last.get("header"), Mapping) else {}
        info: dict[str, Any] = {}
        if isinstance(header.get("frame_id"), str):
            info["frame_id"] = header["frame_id"]
        if isinstance(last.get("child_frame_id"), str):
            info["child_frame_id"] = last["child_frame_id"]
        if isinstance(last.get("range_max"), (int, float)) and 0 < float(last["range_max"]) < 100000:
            info["range_max"] = round(float(last["range_max"]), 2)
        sampled[topic] = info
    return sampled


def probe_real_draft_inputs(
    *,
    snapshot: VehicleHardwareSnapshot | None = None,
    adaptation: Mapping[str, Any] | None = None,
    probe_frames: bool = True,
    required_plugins: tuple[str, ...] = ("navigation-move-base", "ros1-hardware-safety"),
) -> dict[str, Any]:
    """Collect read-only ROS1 defaults/observations for a real-robot config draft."""
    hw = snapshot if snapshot is not None else check_vehicle_hardware(sample_sensors=False)
    adapt = dict(adaptation) if adaptation is not None else adapt_vehicle_inputs()
    ros1_online = bool(hw.discovery.get("discovered")) and adapt.get("reason") not in {
        "offline", "ros2", "simulation",
    }

    bindings = adapt.get("bindings") if isinstance(adapt.get("bindings"), Mapping) else {}
    readings = adapt.get("readings") if isinstance(adapt.get("readings"), Mapping) else {}
    scan_binding = bindings.get("laser_scan") if isinstance(bindings.get("laser_scan"), Mapping) else {}
    odom_binding = bindings.get("odometry") if isinstance(bindings.get("odometry"), Mapping) else {}

    scan_topic = _sanitize_ros_name(scan_binding.get("topic"), "/scan")
    odom_topic = _sanitize_ros_name(odom_binding.get("topic"), "/odom")
    preferred_prefix = ""
    for candidate in (odom_topic, scan_topic):
        if candidate.count("/") > 1:
            preferred_prefix = "/" + candidate.strip("/").split("/", 1)[0]
            break

    signals = hw.report.get("ros1", {}).get("signals", [])
    cmd_vel_topic, cmd_vel_detected = _select_cmd_vel_topic(
        signals, preferred_prefix=preferred_prefix,
    )

    frame_meta: dict[str, dict[str, Any]] = {}
    if probe_frames and ros1_online:
        probe_topics = tuple(
            topic for topic, present in (
                (scan_topic, bool(scan_binding)),
                (odom_topic, bool(odom_binding)),
            ) if present
        )
        frame_meta = _sample_frame_metadata(probe_topics)

    scan_meta = frame_meta.get(scan_topic, {})
    odom_meta = frame_meta.get(odom_topic, {})
    scan_reading = readings.get("laser_scan") if isinstance(readings.get("laser_scan"), Mapping) else {}
    laser_max_range = (
        scan_meta.get("range_max")
        or scan_reading.get("range_max_m")
        or 12.0
    )

    rgb_binding = bindings.get("rgb_image") if isinstance(bindings.get("rgb_image"), Mapping) else {}
    depth_binding = bindings.get("depth_image") if isinstance(bindings.get("depth_image"), Mapping) else {}
    info_binding = bindings.get("camera_info") if isinstance(bindings.get("camera_info"), Mapping) else {}
    rgb_topic = _sanitize_ros_name(rgb_binding.get("topic"), "/camera/image_raw")
    depth_topic = _sanitize_ros_name(depth_binding.get("topic"), "/camera/depth/image_raw")
    camera_info_topic = _sanitize_ros_name(info_binding.get("topic"), "/camera/depth/camera_info")

    distro = _sanitize_ros_distro(os.environ.get("ROS_DISTRO"))
    return {
        "ros1_online": ros1_online,
        "architecture": platform.machine() or "unknown",
        "ros_distro": distro,
        "setup_files": _discover_setup_files(distro),
        "scan_topic": scan_topic,
        "scan_topic_detected": bool(scan_binding),
        "scan_frame": _sanitize_ros_name(scan_meta.get("frame_id"), "laser", allow_slash=False),
        "scan_frame_detected": "frame_id" in scan_meta,
        "laser_max_range": float(laser_max_range),
        "odom_topic": odom_topic,
        "odom_topic_detected": bool(odom_binding),
        "odom_frame": _sanitize_ros_name(odom_meta.get("frame_id"), "odom", allow_slash=False),
        "odom_frame_detected": "frame_id" in odom_meta,
        "base_frame": _sanitize_ros_name(odom_meta.get("child_frame_id"), "base_footprint", allow_slash=False),
        "base_frame_detected": "child_frame_id" in odom_meta,
        "cmd_vel_topic": cmd_vel_topic,
        "cmd_vel_detected": cmd_vel_detected,
        "rgb_topic": rgb_topic,
        "rgb_topic_detected": bool(rgb_binding),
        "depth_topic": depth_topic,
        "depth_topic_detected": bool(depth_binding),
        "camera_info_topic": camera_info_topic,
        "camera_info_topic_detected": bool(info_binding),
        "extensions_path": _default_extensions_path(required_plugins),
    }


def _render_template(template: str, replacements: Mapping[str, str]) -> str:
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


def _exploration_plugin_section(
    *,
    output_dir: str | Path,
    probed: Mapping[str, Any],
    enabled: bool = True,
    real_exploration_enabled: bool = False,
) -> str:
    enabled_lit = "true" if enabled else "false"
    real_lit = "true" if real_exploration_enabled else "false"
    return (
        '[plugins.config."fireclaw.exploration.explore-lite"]\n'
        f"enabled = {enabled_lit}\n"
        f"real_exploration_enabled = {real_lit}  # Set true alongside dry_run = false after safety review.\n"
        f"output_dir = {json.dumps(str(output_dir))}\n"
        f"scan_topic = {json.dumps(probed['scan_topic'])}\n"
        f"odom_topic = {json.dumps(probed['odom_topic'])}\n"
        'map_topic = "/map"\n'
        f"cmd_vel_topic = {json.dumps(probed['cmd_vel_topic'])}\n"
        'map_frame = "map"\n'
        f"base_frame = {json.dumps(probed['base_frame'])}"
    )


def _navigation_plugin_section() -> str:
    return (
        '[plugins.config."fireclaw.navigation.move-base"]\n'
        "enabled = true\n"
        "real_mutation_enabled = false"
    )


def _vision_plugin_section(
    *,
    topic: str,
    depth_topic: str,
    camera_info_topic: str,
    enabled: bool = True,
    real_observation_enabled: bool = False,
    depth_grounding_enabled: bool = True,
    real_depth_grounding_enabled: bool = False,
) -> str:
    return (
        '\n[plugins.config."fireclaw.perception.rgb-vlm"]\n'
        f"enabled = {'true' if enabled else 'false'}\n"
        f"real_observation_enabled = {'true' if real_observation_enabled else 'false'}  "
        "# Set true after camera privacy/deployment review.\n"
        f"depth_grounding_enabled = {'true' if depth_grounding_enabled else 'false'}\n"
        f"real_depth_grounding_enabled = {'true' if real_depth_grounding_enabled else 'false'}  "
        "# Set true after verifying aligned depth, camera_info, and map->camera TF.\n"
        f"topic = {json.dumps(topic)}\n"
        f"depth_topic = {json.dumps(depth_topic)}\n"
        f"camera_info_topic = {json.dumps(camera_info_topic)}\n"
        'map_frame = "map"\n'
    )


def derive_real_world_memory_scope(
    map_file: str | Path | None,
    *,
    robot_id: str,
    environment_id: str | None = None,
    map_id: str | None = None,
    access_group: str | None = None,
    frame_id: str = "map",
) -> WorldMemoryScope | None:
    """Derive a content-hashed WorldMemoryScope from a verified static map pair."""
    if map_file is None:
        return None
    map_path = Path(map_file).expanduser().resolve()
    if map_file_status(map_path) != "grid_files_present":
        return None
    data = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    image_rel = Path(str(data["image"]))
    image_path = (map_path.parent / image_rel).resolve()
    if image_path.parent != map_path.parent and map_path.parent not in image_path.parents:
        raise ValueError(f"Map image escapes map directory: {image_rel}")
    digest = hashlib.sha256()
    digest.update(map_path.read_bytes())
    digest.update(b"\0")
    digest.update(image_path.read_bytes())
    clean_robot = _sanitize_robot_id(robot_id)
    resolved_map_id = _sanitize_robot_id(map_id or map_path.stem or "site-map")
    resolved_env_id = _sanitize_robot_id(environment_id or f"real-{resolved_map_id}")
    resolved_group = _sanitize_robot_id(access_group or f"fleet-{clean_robot}")
    return WorldMemoryScope(
        environment_id=resolved_env_id,
        map_id=resolved_map_id,
        map_revision="map-sha256:" + digest.hexdigest()[:16],
        frame_id=frame_id.strip() or "map",
        access_group=resolved_group,
    )


def _world_memory_section(scope: WorldMemoryScope | None) -> str:
    if scope is None:
        return "# [world_memory] disabled until a valid static map_file (.yaml + .pgm) is bound."
    return (
        "[world_memory]\n"
        f"environment_id = {json.dumps(scope.environment_id)}\n"
        f"map_id = {json.dumps(scope.map_id)}\n"
        f"map_revision = {json.dumps(scope.map_revision)}\n"
        f"frame_id = {json.dumps(scope.frame_id)}\n"
        f"access_group = {json.dumps(scope.access_group)}"
    )


def _formation_plugin_section(
    robot_id: str, *, enabled: bool = False, binding_file: str | Path | None = None,
) -> str:
    enabled_lit = "true" if enabled else "false"
    comment = "" if enabled else "  # Set true after creating a reviewed multi-robot binding JSON."
    resolved_binding = str(binding_file) if binding_file is not None else "~/fireclaw/config/formation_fleet.json"
    return (
        '\n[plugins.config."fireclaw.formation.abc-swarm"]\n'
        f"enabled = {enabled_lit}{comment}\n"
        f"local_robot_id = {json.dumps(robot_id)}\n"
        f"binding_file = {json.dumps(resolved_binding)}\n\n"
        '[plugins.config."fireclaw.formation.abc-swarm".coordinator]\n'
        'placement = "mission_agent"\n'
        'leader_switch_authority = "coordinator_only"\n'
        "torch_threads = 1\n"
    )


def write_runtime_env_secret(deployment_root: Path, key_name: str, secret_value: str) -> Path:
    """Persist one environment secret safely inside deployment state/runtime.env (0600)."""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", key_name):
        raise ValueError(f"Invalid env var name: {key_name}")
    if not secret_value or not secret_value.isascii() or not secret_value.isprintable() or "\n" in secret_value or "\r" in secret_value:
        raise ValueError("Invalid secret value")
    state_dir = _ensure_private_dir(_ensure_private_dir(deployment_root) / "state")
    env_path = state_dir / "runtime.env"
    existing: dict[str, str] = {}
    if env_path.exists():
        if env_path.is_symlink() or not env_path.is_file():
            raise ValueError(f"Unsafe runtime.env path: {env_path}")
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            existing[k.strip()] = v
    existing[key_name] = secret_value
    rendered = "".join(f"{k}={v}\n" for k, v in existing.items())
    _atomic_write_text(env_path, rendered)
    return env_path


def _format_checklist(
    *,
    robot_id: str,
    probed: Mapping[str, Any],
    profile_path: Path,
    ros1_config_path: Path,
    include_formation: bool,
    include_exploration: bool,
    include_vision: bool = False,
    world_scope: WorldMemoryScope | None = None,
    robot_launch_value: str,
    map_file_value: str,
    maps_dir: Path,
    provider_model_value: str,
    runtime_env_path: Path | None,
) -> str:
    map_display = (
        f"无图自主探索建图模式（输出至 {maps_dir}）"
        if include_exploration
        else map_file_value
    )
    lines = [
        "# FireClaw 实机配置草稿核对清单（自动生成，未授权运动）",
        "",
        f"车辆 ID: {robot_id}",
        f"主配置文件: {profile_path}",
        f"Core ROS1 文件: {ros1_config_path}",
        f"ROS 1 在线探测: {'是' if probed['ros1_online'] else '否（已使用默认占位值）'}",
        "",
        "## 一、已自动识别/填充的字段",
        f"- ROS 1 发行版: {probed['ros_distro']} ({probed['architecture']})",
        f"- ROS setup 文件: {', '.join(probed['setup_files'])}",
        f"- 激光雷达话题/坐标系: {probed['scan_topic']} / {probed['scan_frame']} (量程上限 {probed['laser_max_range']} m)",
        f"- 里程计话题/坐标系: {probed['odom_topic']} ({probed['odom_frame']} -> {probed['base_frame']})",
        f"- 速度指令话题: {probed['cmd_vel_topic']}",
        f"- 插件扩展目录: {probed['extensions_path']}",
        f"- 纯硬件 launch: {robot_launch_value}",
        f"- 地图/建图模式: {map_display}",
    ]
    if provider_model_value:
        lines.append(f"- AI 模型: {provider_model_value} (密钥存储: {runtime_env_path or '环境变量 FIRECLAW_PROVIDER_API_KEY'})")
    if include_formation:
        lines.append("- 已附加插件: fireclaw.formation.abc-swarm")
    if include_exploration:
        lines.append("- 已附加插件: fireclaw.exploration.explore-lite (real_exploration_enabled = false)")
    if include_vision:
        lines.append(
            "- 已附加插件: fireclaw.perception.rgb-vlm "
            "(real_observation_enabled = false, real_depth_grounding_enabled = false)"
        )
    if world_scope is not None:
        lines.append(
            f"- 共享世界记忆作用域 ([world_memory]): env={world_scope.environment_id}, "
            f"map={world_scope.map_id}, rev={world_scope.map_revision}"
        )
    map_step = (
        f"2. [plugins.config.\"fireclaw.exploration.explore-lite\"]：确认探索输出目录（{maps_dir}），并在安全验收后按需设置 real_exploration_enabled = true。"
        if include_exploration
        else f"2. [deployment.bindings.navigation].map_file：真实建图地图 .yaml（含配套 .pgm），统一放进 {Path(map_file_value).parent}/。"
    )
    lines.extend([
        "",
        "## 二、部署和实车运行前必须由人工核对/补齐的项目",
        f"1. [deployment.launch].robot_launch：只含底盘、odom、激光雷达和基础 TF（navigation=false），标准位置为 {Path(robot_launch_value).parent}/robot_base.launch。",
        map_step,
        "3. [deployment.bindings.navigation].footprint 与限速：核对实车外廓与运动极限。",
        "4. [plugins.config.\"fireclaw.safety.ros1-hardware\"]：对照厂商手册填写真实急停服务、watchdog、driver、joint_states 与独立里程计话题。",
        "   如果确认底盘没有独立机械制动器，现有配置支持 brake.required = false；有制动器时必须填写真实制动器接口。",
        "5. [hardware_safety_acceptance] 与 [robot_gateway].dry_run：完成人工审查并执行 `fireclaw hardware-safety preflight`、`fireclaw deploy plan/apply` 验收通过前，保持 dry_run = true 与 profile_reviewed = false。",
    ])
    return "\n".join(lines) + "\n"


def generate_real_robot_draft(
    *,
    runtime_root: str | Path | None = None,
    assets_root: str | Path | None = None,
    output_dir: str | Path | None = None,
    robot_id: str | None = None,
    include_formation: bool = False,
    formation_enabled: bool = False,
    include_exploration: bool = False,
    real_exploration_enabled: bool = False,
    include_vision: bool = False,
    real_observation_enabled: bool = False,
    real_depth_grounding_enabled: bool = False,
    rgb_topic: str | None = None,
    depth_topic: str | None = None,
    camera_info_topic: str | None = None,
    robot_launch: str | Path | None = None,
    map_file: str | Path | None = None,
    world_environment_id: str | None = None,
    world_map_id: str | None = None,
    world_access_group: str | None = None,
    footprint: list[list[float]] | None = None,
    max_linear_velocity: float = 0.30,
    min_translational_velocity: float = 0.10,
    max_angular_velocity: float = 0.40,
    min_angular_velocity: float = 0.20,
    max_linear_acceleration: float = 1.00,
    max_angular_acceleration: float = 3.50,
    allow_reverse: bool = False,
    provider_name: str = "",
    provider_base_url: str = "",
    provider_model: str = "",
    provider_api_key: str | None = None,
    snapshot: VehicleHardwareSnapshot | None = None,
    adaptation: Mapping[str, Any] | None = None,
    probe_frames: bool = True,
) -> dict[str, Any]:
    """Write a fail-closed real-robot draft bundle and return structured metadata."""
    root = resolve_fireclaw_runtime_root(configured=runtime_root)
    assets_dir = resolve_fireclaw_assets_root(configured=assets_root, runtime_root=root)
    clean_id = _sanitize_robot_id(robot_id)

    if output_dir is not None:
        target_dir = _ensure_private_dir(Path(output_dir).expanduser().resolve())
    else:
        _ensure_private_dir(root)
        drafts_root = _ensure_private_dir(root / "drafts")
        real_root = _ensure_private_dir(drafts_root / "real")
        target_dir = _ensure_private_dir(real_root / clean_id)

    required_plugin_dirs = [
        "exploration-explore-lite" if include_exploration else "navigation-move-base",
        "ros1-hardware-safety",
    ]
    if include_formation:
        required_plugin_dirs.append("formation-abc-swarm")
    if include_vision:
        required_plugin_dirs.append("rgb-vlm")
    probed = probe_real_draft_inputs(
        snapshot=snapshot,
        adaptation=adaptation,
        probe_frames=probe_frames,
        required_plugins=tuple(required_plugin_dirs),
    )
    profile_path = target_dir / "fireclaw.real.toml"
    ros1_config_path = target_dir / "fireclaw_ros1.yaml"
    checklist_path = target_dir / "NEXT_STEPS.txt"

    mission_data_dir = str(root / "mission")
    robot_data_dir = str(root / "robots" / clean_id)
    embodied_memory_path = str(Path(robot_data_dir) / "embodied-memory.jsonl")
    embodied_memory_index = str(Path(robot_data_dir) / "embodied-memory-index.sqlite3")

    robot_launch_value = (
        str(robot_launch)
        if robot_launch is not None
        else str(assets_dir / "launch" / "robot_base.launch")
    )
    map_file_value = (
        str(map_file)
        if map_file is not None
        else str(assets_dir / "maps" / "site.yaml")
    )
    resolved_footprint = (
        footprint if footprint is not None else [[-0.25, -0.20], [-0.25, 0.20], [0.25, 0.20], [0.25, -0.20]]
    )
    clean_provider_name = (provider_name or "").replace("\n", " ").strip()[:128]
    clean_base_url = (provider_base_url or "").replace("\n", "").strip()[:256]
    clean_model = (provider_model or "").replace("\n", "").strip()[:256]
    planner_type = "llm" if (clean_base_url and clean_model) else "deterministic"

    runtime_env_path: Path | None = None
    if provider_api_key:
        deployments_dir = _ensure_private_dir(root / "deployments")
        runtime_env_path = write_runtime_env_secret(
            deployments_dir / clean_id,
            "FIRECLAW_PROVIDER_API_KEY",
            provider_api_key,
        )

    if include_exploration and map_file is not None:
        raise ValueError("include_exploration cannot be enabled together with a static map_file")

    if include_exploration:
        selected_plugins = ["fireclaw.exploration.explore-lite"]
        capabilities = ["frontier_exploration"]
        skills = ["explore_unknown_area"]
        primary_skill_chain = 'frontier_exploration = ["explore_unknown_area"]'
        primary_plugin_config = _exploration_plugin_section(
            output_dir=assets_dir / "maps",
            probed=probed,
            enabled=True,
            real_exploration_enabled=real_exploration_enabled,
        )
        map_file_line = f"# map_file omitted in mapless SLAM exploration mode (maps -> {assets_dir / 'maps'})"
        world_scope = None
    else:
        selected_plugins = ["fireclaw.navigation.move-base"]
        capabilities = ["navigation"]
        skills = ["navigate_to_point"]
        primary_skill_chain = 'navigation = ["navigate_to_point"]'
        primary_plugin_config = _navigation_plugin_section()
        map_file_line = f"map_file = {json.dumps(map_file_value)}"
        world_scope = derive_real_world_memory_scope(
            map_file,
            robot_id=clean_id,
            environment_id=world_environment_id,
            map_id=world_map_id,
            access_group=world_access_group,
        )

    extra_skill_chains = ""
    extra_plugin_config = ""
    if include_formation:
        selected_plugins.append("fireclaw.formation.abc-swarm")
        capabilities.append("formation")
        skills.append("execute_formation")
        extra_skill_chains = 'formation = ["execute_formation"]\n'
        extra_plugin_config = _formation_plugin_section(
            clean_id,
            enabled=formation_enabled,
            binding_file=assets_dir / "config" / "formation_fleet.json",
        )
    resolved_rgb_topic = _sanitize_ros_name(rgb_topic, probed["rgb_topic"])
    resolved_depth_topic = _sanitize_ros_name(depth_topic, probed["depth_topic"])
    resolved_info_topic = _sanitize_ros_name(camera_info_topic, probed["camera_info_topic"])
    if include_vision:
        selected_plugins.append("fireclaw.perception.rgb-vlm")
        capabilities.append("rgb_observation")
        skills.append("capture_scene")
        extra_skill_chains += 'visual_observation = ["capture_scene"]\n'
        extra_plugin_config += _vision_plugin_section(
            topic=resolved_rgb_topic,
            depth_topic=resolved_depth_topic,
            camera_info_topic=resolved_info_topic,
            real_observation_enabled=real_observation_enabled,
            real_depth_grounding_enabled=real_depth_grounding_enabled,
        )
    selected_plugins.append("fireclaw.safety.ros1-hardware")

    ros1_yaml = _render_template(
        load_setup_template("real_ros1"),
        {
            "ROBOT_ID": json.dumps(clean_id),
            "ROS1_NAMESPACE": json.dumps(f"/fireclaw/{clean_id}"),
        },
    )
    real_toml = _render_template(
        load_setup_template("real_robot"),
        {
            "RUNTIME_ROOT": json.dumps(str(root)),
            "PLANNER_TYPE": json.dumps(planner_type),
            "PROVIDER_NAME": json.dumps(clean_provider_name),
            "PROVIDER_BASE_URL": json.dumps(clean_base_url),
            "PROVIDER_MODEL": json.dumps(clean_model),
            "MISSION_DATA_DIR": json.dumps(mission_data_dir),
            "PROFILE_PATH": json.dumps(str(profile_path)),
            "EMBODIED_MEMORY_PATH": json.dumps(embodied_memory_path),
            "EMBODIED_MEMORY_INDEX": json.dumps(embodied_memory_index),
            "ROBOT_ID": json.dumps(clean_id),
            "DEPLOYMENT_ID": json.dumps(clean_id),
            "ROS1_CONFIG": json.dumps(str(ros1_config_path)),
            "ROBOT_DATA_DIR": json.dumps(robot_data_dir),
            "ROBOT_CAPABILITIES": json.dumps(capabilities),
            "ROBOT_ENABLED_SKILLS": json.dumps(skills),
            "ROBOT_LLM_SKILLS": json.dumps(skills),
            "ROBOT_PRIMITIVE_SKILLS": json.dumps(skills),
            "PRIMARY_SKILL_CHAIN": primary_skill_chain,
            "EXTRA_SKILL_CHAINS": extra_skill_chains,
            "ROS_DISTRO": json.dumps(probed["ros_distro"]),
            "ROS_SETUP_FILES": json.dumps(probed["setup_files"]),
            "ROBOT_LAUNCH": json.dumps(robot_launch_value),
            "MAP_FILE_LINE": map_file_line,
            "SCAN_TOPIC": json.dumps(probed["scan_topic"]),
            "SCAN_FRAME": json.dumps(probed["scan_frame"]),
            "CMD_VEL_TOPIC": json.dumps(probed["cmd_vel_topic"]),
            "ODOM_TOPIC": json.dumps(probed["odom_topic"]),
            "MAP_FRAME": json.dumps("map"),
            "ODOM_FRAME": json.dumps(probed["odom_frame"]),
            "BASE_FRAME": json.dumps(probed["base_frame"]),
            "FOOTPRINT": json.dumps(resolved_footprint),
            "MAX_LINEAR_VELOCITY": str(round(float(max_linear_velocity), 3)),
            "MIN_TRANSLATIONAL_VELOCITY": str(round(float(min_translational_velocity), 3)),
            "MAX_ANGULAR_VELOCITY": str(round(float(max_angular_velocity), 3)),
            "MIN_ANGULAR_VELOCITY": str(round(float(min_angular_velocity), 3)),
            "MAX_LINEAR_ACCELERATION": str(round(float(max_linear_acceleration), 3)),
            "MAX_ANGULAR_ACCELERATION": str(round(float(max_angular_acceleration), 3)),
            "ALLOW_REVERSE": "true" if allow_reverse else "false",
            "LASER_MAX_RANGE": str(float(probed["laser_max_range"])),
            "PLUGIN_PATHS": json.dumps([probed["extensions_path"]]),
            "SELECTED_PLUGINS": json.dumps(selected_plugins),
            "PRIMARY_PLUGIN_CONFIG": primary_plugin_config,
            "EXTRA_PLUGIN_CONFIG": extra_plugin_config,
            "WORLD_MEMORY_SECTION": _world_memory_section(world_scope),
        },
    )
    checklist_text = _format_checklist(
        robot_id=clean_id,
        probed=probed,
        profile_path=profile_path,
        ros1_config_path=ros1_config_path,
        include_formation=include_formation,
        include_exploration=include_exploration,
        include_vision=include_vision,
        world_scope=world_scope,
        robot_launch_value=robot_launch_value,
        map_file_value=map_file_value,
        maps_dir=assets_dir / "maps",
        provider_model_value=clean_model,
        runtime_env_path=runtime_env_path,
    )

    _atomic_write_text(ros1_config_path, ros1_yaml)
    _atomic_write_text(profile_path, real_toml)
    _atomic_write_text(checklist_path, checklist_text)

    manual_required = ["ros1_hardware_safety", "hardware_safety_acceptance"]
    if robot_launch is None:
        manual_required.insert(0, "robot_launch")
    if map_file is None and not include_exploration:
        manual_required.insert(0, "map_file")
    if include_exploration and not real_exploration_enabled:
        manual_required.append("real_exploration_enabled")
    if footprint is None:
        manual_required.insert(0, "footprint")
    if include_formation:
        manual_required.append("formation_binding_file")
    if include_vision:
        if not real_observation_enabled:
            manual_required.append("real_observation_enabled")
        if not real_depth_grounding_enabled:
            manual_required.append("real_depth_grounding_enabled")

    return {
        "status": "draft_generated",
        "robot_id": clean_id,
        "draft_dir": str(target_dir),
        "profile_path": str(profile_path),
        "ros1_config_path": str(ros1_config_path),
        "checklist_path": str(checklist_path),
        "runtime_env_path": str(runtime_env_path) if runtime_env_path is not None else None,
        "ros1_online": probed["ros1_online"],
        "include_formation": include_formation,
        "include_exploration": include_exploration,
        "include_vision": include_vision,
        "world_memory": world_scope.to_dict() if world_scope is not None else None,
        "auto_filled": {
            "ros_distro": probed["ros_distro"],
            "setup_files": probed["setup_files"],
            "scan_topic": probed["scan_topic"],
            "scan_frame": probed["scan_frame"],
            "odom_topic": probed["odom_topic"],
            "odom_frame": probed["odom_frame"],
            "base_frame": probed["base_frame"],
            "cmd_vel_topic": probed["cmd_vel_topic"],
            "laser_max_range": probed["laser_max_range"],
            "rgb_topic": resolved_rgb_topic,
            "depth_topic": resolved_depth_topic,
            "camera_info_topic": resolved_info_topic,
        },
        "manual_required": manual_required,
        "robot_action_started": False,
        "real_robot_action_started": False,
        "real_robot_motion_authorized": False,
        "next_command": f"fireclaw deploy plan --profile {profile_path}",
    }
