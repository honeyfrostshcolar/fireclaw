"""Read-only hardware and ROS1 signal inventory for vehicle setup."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import platform
import re
import shutil
from typing import Any, TextIO, TYPE_CHECKING
from urllib.parse import urlsplit

from fireclaw_core.config.discovery import RosGraphDiscoverer
from fireclaw_core.ros.ros1_diagnostics import Ros1DiagnosticPolicy, Ros1DiagnosticsBackend
from fireclaw_core.sensors.tool_matching import HardwareMatcher, SIGNALS

if TYPE_CHECKING:
    from fireclaw_core.agent.robot_profile import RobotCapabilityProfile
    from fireclaw_core.deployment import RuntimeDeploymentProfile


_SENSOR_TYPES = {
    "sensor_msgs/LaserScan": "laser_scan",
    "sensor_msgs/PointCloud2": "point_cloud",
    "nav_msgs/Odometry": "odometry",
    "sensor_msgs/Image": "image",
    "sensor_msgs/CompressedImage": "image",
    "sensor_msgs/Imu": "imu",
    "sensor_msgs/BatteryState": "battery",
    "sensor_msgs/CameraInfo": "camera_info",
    "actionlib_msgs/GoalStatusArray": "navigation_status",
}
_SIGNAL_NAMES = {
    "laser_scan": "激光扫描",
    "point_cloud": "点云",
    "odometry": "里程计",
    "image": "图像",
    "imu": "惯性测量",
    "battery": "电池状态",
    "camera_info": "相机内参",
    "navigation_status": "导航服务状态",
    "velocity_command": "速度指令接口",
}
_EVIDENCE_NAMES = {
    "publisher_registered": "有发布者，待采样",
    "message_received": "已收到 ROS 数据",
    "sample_unconfirmed": "有发布者，本次采样未确认",
    "subscriber_registered": "有订阅者，待实车验收",
    "not_observed": "尚未发现匹配接口",
    "graph_unavailable": "ROS 图暂不可读取",
}
_VELOCITY_TYPES = {"geometry_msgs/Twist", "geometry_msgs/TwistStamped"}
_ROS_TOPIC = re.compile(r"/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*")
_CAN_LINK_TYPE = "280"  # Linux ARPHRD_CAN
_SAMPLE_TIMEOUT_SECONDS = 2.0
_MAX_SAMPLED_TOPICS = 8


@dataclass(frozen=True)
class VehicleHardwareSnapshot:
    discovery: dict[str, Any]
    report: dict[str, Any]


def check_vehicle_hardware(
    *,
    discoverer: RosGraphDiscoverer | None = None,
    dev_root: Path = Path("/dev"),
    sys_root: Path = Path("/sys"),
    robot: RobotCapabilityProfile | None = None,
    sample_sensors: bool = True,
) -> VehicleHardwareSnapshot:
    """Inspect device nodes and read the configured ROS1 graph and sensor samples."""
    discovery = dict((discoverer or RosGraphDiscoverer()).probe_ros_master().to_dict())
    _redact_discovery_endpoint(discovery)
    graph_available = discovery.get("discovered") is True
    signals = _registered_signals(discovery) if graph_available else []
    sampler = shutil.which("rostopic")
    if sampler is not None and sample_sensors:
        # Keep other vehicles visible in the inventory, but give this vehicle
        # priority within the fixed sample budget.
        scoped = signals
        if robot is not None:
            prefix = robot.sensor_discovery.topic_namespace or ""
            nav = robot.hardware.navigation
            preferred = {nav.get(key) for key in ("scan_topic", "odom_topic", "projection_source_topic")}
            scoped = sorted(
                (row for row in signals if row["topic"].startswith(prefix + "/")),
                key=lambda row: row["topic"] not in preferred,
            )
        _sample_sensors(scoped, sampler)

    system = platform.system()
    try:
        release_name = platform.freedesktop_os_release().get("PRETTY_NAME", system)
    except OSError:
        release_name = system
    return VehicleHardwareSnapshot(
        discovery=discovery,
        report={
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "host": {
                "os": release_name,
                "architecture": platform.machine(),
                "logical_cpus": os.cpu_count(),
                "memory_bytes": _physical_memory_bytes(),
            },
            "interfaces": _list_linux_interfaces(dev_root, sys_root) if system == "Linux" else None,
            "ros1": {
                "graph_available": graph_available,
                "sampler_available": sampler is not None,
                "signals": signals,
            },
            "read_only": True,
            "motion_authorized": False,
            "navigation_input": _navigation_input(signals, robot),
        },
    )


def compare_vehicle_profile(
    snapshot: VehicleHardwareSnapshot,
    *,
    bindings: Mapping[str, Any],
    declared_capabilities: tuple[str, ...],
    robot: RobotCapabilityProfile | None = None,
    deployment: RuntimeDeploymentProfile | None = None,
) -> dict[str, Any]:
    ros1 = snapshot.report["ros1"]
    observed = {
        (item["kind"], item["topic"]): item["evidence"]
        for item in ros1["signals"]
    }
    missing = "not_observed" if ros1["graph_available"] else "graph_unavailable"
    configured = []
    for binding, kind in (
        ("navigation.scan_topic", "laser_scan"),
        ("navigation.odom_topic", "odometry"),
        ("navigation.cmd_vel_topic", "velocity_command"),
    ):
        topic = bindings.get(binding)
        if isinstance(topic, str) and topic:
            configured.append({
                "kind": kind,
                "binding": binding,
                "topic": topic,
                "evidence": observed.get((kind, topic), missing),
            })
    report = {
        **snapshot.report,
        "configured_navigation": configured,
        "declared_capabilities": list(declared_capabilities),
    }
    if robot is not None and deployment is not None:
        from fireclaw_core.plugin.extension_loader import discover_fireclaw_extensions

        # Parse the same declarations as the Gateway, without importing plugins.
        discovery = discover_fireclaw_extensions(deployment.plugin_paths)
        manifests = [candidate.manifest for candidate in discovery.candidates]
        matcher = HardwareMatcher.bind(
            manifests, mode=deployment.mode, profile=robot, configs=deployment.plugin_configs,
        )
        report["navigation_input"] = _navigation_input(ros1["signals"], robot)
        report["tool_matching"] = {
            **matcher.evaluate(
                observations=ros1["signals"], publishers=snapshot.discovery.get("publishers", {}),
                subscribers=snapshot.discovery.get("subscribers", {}),
                types=dict(snapshot.discovery.get("active_topics", ())), preview=True,
            ),
            "missing_plugins": sorted(set(deployment.selected_plugin_ids) - {
                manifest.plugin_id for manifest in manifests
            }),
            "unchecked_tools": sorted(set(robot.enabled_skills) - {
                tool.name for tool in matcher.tools
            }),
        }
    return report


def _navigation_input(
    signals: list[dict[str, str]], robot: RobotCapabilityProfile | None = None,
) -> dict[str, Any]:
    prefix = (robot.sensor_discovery.topic_namespace or "") if robot else ""
    samples = [row for row in signals if row["evidence"] == "message_received"
               and row["topic"].startswith(prefix + "/")]
    scans = [row["topic"] for row in samples if row["kind"] == "laser_scan"]
    clouds = [row["topic"] for row in samples if row["kind"] == "point_cloud"]
    expected = robot.hardware.navigation.get("scan_topic", prefix + "/scan") if robot else None
    confirmed = [
        rule.topic_pattern for rule in robot.sensor_discovery.rules
        if rule.sensor == "lidar_3d" and rule.message_type == "sensor_msgs/PointCloud2"
        and rule.confirmed and rule.topic_pattern in clouds
    ] if robot else []
    if robot and robot.hardware.terrain != "planar":
        result = "terrain_review"
    elif expected in scans or (expected is None and len(scans) == 1):
        result = "planar_scan"
    elif scans:
        result = "scan_binding_required"
    elif clouds:
        result = "cloud_only"
    else:
        result = "unverified"
    return {"status": result, "scan_topics": scans, "cloud_topics": clouds,
            "profile_lidar_3d_topics": confirmed}


_NAVIGATION_HINTS = {
    "planar_scan": "收到平面扫描，可进一步检查二维导航条件。",
    "scan_binding_required": "请核对本车的二维扫描话题，当前无法唯一匹配。",
    "cloud_only": "仅收到点云。二维导航需要经验证的平面扫描。可用激光雷达插件在仿真中验证三维建图和局部路径。",
    "terrain_review": "已停用平面导航。可在仿真中预览地形路径，实车需单独验证地形与底盘通行能力。",
    "unverified": "本次未确认导航所需的二维扫描，请核对驱动和话题。",
}
_BLOCKER_LABELS = {
    "runtime_publisher_mismatch": "算法节点缺失或输出来源不匹配",
    "mode_unsupported": "仅支持仿真",
    "real_mode_not_enabled": "实机尚未显式开启",
    "plugin_not_selected": "未选用该插件",
    "plugin_disabled": "插件未启用",
    "tool_disabled": "配置未启用此工具",
    "discovery_disabled": "未开启传感器发现",
    "adapter_unsupported": "需要 ROS 1",
    "terrain_unsupported": "地形不匹配",
    "map_invalid_yaml": "地图元数据无效",
    "map_missing_image": "缺少地图图像",
    "map_unreadable": "无法读取地图",
    "map_unsupported_format": "地图格式不支持",
    "static_map_configured": "已配置静态地图",
    "map_source_mismatch": "地图来源不匹配",
    "projection_source_mismatch": "点云转换节点与配置不符或未连接",
    "grid_unavailable": "未发现二维栅格地图发布者",
    "command_interface_unverified": "底盘速度接口待核对",
    "namespace_mismatch": "话题不属于本车",
    "fixed_topics_required": "需要原型指定的话题",
    "invalid_topic": "话题名称无效",
}


def write_vehicle_hardware(
    report: Mapping[str, Any], *, out: TextIO, show_inventory: bool = True,
) -> None:
    if show_inventory:
        host = report["host"]
        details = ["车端硬件检查", host["os"], host["architecture"]]
        if host.get("logical_cpus"):
            details.append(f"{host['logical_cpus']} 个逻辑处理器")
        if host.get("memory_bytes"):
            details.append(f"{host['memory_bytes'] / 2**30:.1f} GiB 内存")
        print(" · ".join(details), file=out)
        if (interfaces := report["interfaces"]) is not None:
            for key, label in (("serial", "串口"), ("video", "视频设备"), ("can", "CAN 接口")):
                print(f"  {label}  {', '.join(interfaces[key]) or '未枚举到'}", file=out)
        ros1 = report["ros1"]
        if ros1["graph_available"]:
            print("  已连接 ROS 1，请核对信号来源是否为目标车辆。", file=out)
            if not ros1["sampler_available"]:
                print("  未找到 rostopic。请在已加载 ROS 的终端重新检查。", file=out)
            if not ros1["signals"]:
                print("  尚未发现匹配的传感器发布者或速度指令订阅者。请核对车端驱动。", file=out)
            for row in ros1["signals"]:
                unknown = "（消息类型未知）" if row["message_type"] == "unknown" else ""
                print(
                    f"  {_SIGNAL_NAMES[row['kind']]}  {row['topic']}  "
                    f"{_EVIDENCE_NAMES[row['evidence']]}{unknown}",
                    file=out,
                )
        else:
            print("  暂时无法连接 ROS 1。请核对 ROS Master 和车端驱动后再次检查。", file=out)
        print("  本次检查未发送运动指令。底盘和执行器须经现场安全验收。", file=out)
    if show_inventory and "tool_matching" not in report:
        print(f"  {_NAVIGATION_HINTS[report['navigation_input']['status']]}", file=out)
        print("  提供已审核的车端配置后，可逐项检查工具与插件。", file=out)
    if "declared_capabilities" in report:
        print(f"  Profile 声明能力  {', '.join(report['declared_capabilities']) or '空'}", file=out)
    for row in report.get("configured_navigation", ()):
        print(
            f"  Profile 中的{_SIGNAL_NAMES[row['kind']]}  {row['topic']}  "
            f"{_EVIDENCE_NAMES[row['evidence']]}",
            file=out,
        )
    if matching := report.get("tool_matching"):
        nav = report["navigation_input"]
        print(f"  {_NAVIGATION_HINTS[nav['status']]}", file=out)
        if nav["profile_lidar_3d_topics"]:
            print("  配置中标为三维雷达的点云  " + ", ".join(nav["profile_lidar_3d_topics"]), file=out)
        if matching["missing_plugins"]:
            print("  未找到有效的插件清单  " + ", ".join(matching["missing_plugins"]), file=out)
        if matching["unchecked_tools"]:
            print("  缺少硬件需求声明，未检查  " + ", ".join(matching["unchecked_tools"]), file=out)
        if matching["map_file_status"] == "grid_files_present":
            print("  找到二维地图及图像。请核对现场地图与定位。", file=out)
        elif matching["map_file_status"] == "not_configured":
            print("  未配置离线地图。导航需要在线栅格地图与定位。", file=out)
        for row in matching["tools"]:
            if "mode_unsupported" in row["reasons"]:
                print(f"  {row['tool']}  {row['runtime']}  仅支持仿真", file=out)
                continue
            issues = [_BLOCKER_LABELS.get(code, code) for code in row["reasons"]
                      if code != "signals_unverified"]
            issues.extend(f"待确认{SIGNALS[key].label} {row['topics'][key]}"
                          for key in row["missing_signals"])
            note = "，".join(issues) or "候选方案，运行前复核实时信号与定位"
            print(f"  {row['tool']}  {row['runtime']}  {note}", file=out)


def _physical_memory_bytes() -> int | None:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    return pages * size if pages > 0 and size > 0 else None


def _list_linux_interfaces(dev_root: Path, sys_root: Path) -> dict[str, list[str]]:
    serial = {
        str(path)
        for pattern in ("ttyUSB[0-9]*", "ttyACM[0-9]*", "ttyAMA[0-9]*", "ttyTHS[0-9]*", "serial/by-id/*")
        for path in dev_root.glob(pattern)
        if path.is_char_device()
    }
    video = sorted(str(path) for path in dev_root.glob("video[0-9]*") if path.is_char_device())
    can = []
    for interface in sorted((sys_root / "class/net").glob("*")):
        try:
            link_type = (interface / "type").read_text(encoding="ascii").strip()
        except OSError:
            continue
        if link_type == _CAN_LINK_TYPE:
            can.append(interface.name)
    return {"serial": sorted(serial), "video": video, "can": can}


def _registered_signals(discovery: Mapping[str, Any]) -> list[dict[str, str]]:
    topics = {
        topic: message_type
        for topic, message_type in discovery.get("active_topics", ())
        if len(topic) <= 256 and _ROS_TOPIC.fullmatch(topic)
    }
    signals = []
    for topic in discovery.get("published_topics", ()):
        message_type = topics.get(topic, "")
        if message_type == "actionlib_msgs/GoalStatusArray" and not topic.endswith("/move_base/status"):
            continue
        if kind := _SENSOR_TYPES.get(message_type):
            signals.append({
                "kind": kind,
                "topic": topic,
                "message_type": message_type,
                "evidence": "publisher_registered",
            })
    for topic in discovery.get("subscribed_topics", ()):
        if len(topic) > 256 or not _ROS_TOPIC.fullmatch(topic):
            continue
        message_type = topics.get(topic)
        if message_type in _VELOCITY_TYPES or (message_type is None and topic.endswith("/cmd_vel")):
            signals.append({
                "kind": "velocity_command",
                "topic": topic,
                "message_type": message_type or "unknown",
                "evidence": "subscriber_registered",
            })
    return signals


def _sample_sensors(signals: list[dict[str, str]], executable: str) -> None:
    # Give each sensor kind one slot before checking additional cameras or lidars.
    by_kind: dict[str, dict[str, str]] = {}
    additional = []
    for row in signals:
        if row["evidence"] == "publisher_registered":
            if row["kind"] in by_kind:
                additional.append(row)
            else:
                by_kind[row["kind"]] = row
    if not by_kind:
        return
    selected = [*by_kind.values(), *additional][:_MAX_SAMPLED_TOPICS]
    backend = Ros1DiagnosticsBackend(
        robot_id="vehicle-hardware-check",
        rostopic_executable=executable,
        policy=Ros1DiagnosticPolicy(
            topic_allowlist=tuple(row["topic"] for row in selected),
            frame_allowlist=(),
            action_allowlist=(),
            max_samples=1,
            max_timeout_seconds=_SAMPLE_TIMEOUT_SECONDS,
        ),
    )

    def sample(row: dict[str, str]) -> None:
        result = backend.sample_topic(row["topic"], timeout_seconds=_SAMPLE_TIMEOUT_SECONDS)
        # The diagnostic runner merges stderr with YAML. All supported sensor
        # messages have a Header, whereas even a plain error line can parse as YAML.
        samples = result.get("samples", [])
        bounds = result.get("bounded", {})
        if (
            result["status"] == "ok"
            and bounds.get("exit_code") == 0
            and not bounds.get("timed_out")
            and not bounds.get("output_truncated")
            and samples
            and isinstance(samples[0], Mapping)
            and isinstance(samples[0].get("header"), Mapping)
        ):
            row["evidence"] = "message_received"
            if row["kind"] == "image" and isinstance(samples[0].get("encoding"), str):
                row["encoding"] = samples[0]["encoding"][:32]
        else:
            row["evidence"] = "sample_unconfirmed"

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(sample, selected))


def _redact_discovery_endpoint(discovery: dict[str, Any]) -> None:
    uri = str(discovery.get("master_uri") or "")
    try:
        parsed = urlsplit(uri)
        safe_uri = parsed._replace(
            netloc=parsed.netloc.rpartition("@")[2], query="", fragment=""
        ).geturl()
    except ValueError:
        safe_uri = "REDACTED_INVALID_URI"
    discovery["master_uri"] = safe_uri
    if uri and uri != safe_uri:
        if isinstance(reason := discovery.get("reason"), str):
            discovery["reason"] = reason.replace(uri, safe_uri)
        discovery["offline_fallback_recommendations"] = [
            text.replace(uri, safe_uri)
            for text in discovery.get("offline_fallback_recommendations", ())
        ]
