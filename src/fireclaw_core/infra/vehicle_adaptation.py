"""Resolve and read vehicle inputs without creating an executable robot Profile."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import time
from typing import Any, TextIO, TYPE_CHECKING

from fireclaw_core.infra.vehicle_hardware import (
    VehicleHardwareSnapshot,
    check_vehicle_hardware,
    compare_vehicle_profile,
)
from fireclaw_core.ros.ros1_diagnostics import (
    Ros1DiagnosticPolicy,
    Ros1DiagnosticsBackend,
    SubprocessRos1CommandRunner,
)
from fireclaw_core.sensors.tool_matching import SIGNALS

if TYPE_CHECKING:
    from fireclaw_core.agent.robot_profile import RobotCapabilityProfile
    from fireclaw_core.deployment import RuntimeDeploymentProfile


_MAX_INPUTS = 8
_TIMEOUT = 3.0
_LABELS = {key: value.label for key, value in SIGNALS.items()}
_LABELS.update(battery="电池", image="相机", rgb_image="普通图像",
               depth_image="深度图像格式", compressed_image="压缩图像")
OBSERVER_ROLES = frozenset(_LABELS)
_HINTS = {
    "offline": "暂时无法连接 ROS 1。请确认小车已开机，等车载系统启动完成后再试。",
    "ros2": "检测到 ROS 2。本版车端自动接入支持 ROS 1，请联系设备供应方。",
    "simulation": "检测到仿真或回放信号。请切换到小车本机的实车环境后再试。",
    "mixed": "发现多组车辆信号，无法确认属于哪辆车。请只连接目标小车后再试。",
    "no_inputs": "尚未收到传感器信号。请检查设备供电，等车载系统启动完成后再试。",
    "no_reader": "车载系统缺少 ROS 1 数据读取组件。请联系设备供应方检查安装。",
    "missing": "未找到这辆车已指定的设备，请检查设备连接。",
    "ambiguous": "有多个可能的来源，已暂停这一项。",
    "unconfirmed": "未读到连续更新的数据，请检查设备供电和车端时间后再试。",
    "changed": "检查期间信号来源发生变化，请稍后再试。",
    "unsupported": "暂时无法识别这路图像的格式。",
    "limit": "可用信号较多，本次未能全部检查。",
}


@dataclass(frozen=True)
class _Source:
    kind: str
    topic: str
    message_type: str
    publishers: tuple[str, ...]


def _sources(
    snapshot: VehicleHardwareSnapshot, robot: RobotCapabilityProfile | None,
) -> tuple[str | None, list[_Source], dict[str, str]]:
    graph = snapshot.discovery
    if not graph["discovered"]:
        return "offline", [], {}
    publishers = graph["publishers"]
    if any(topic.endswith("/clock") or "/gazebo/" in topic
           or any(node == "/gazebo" or node.startswith("/play_") for node in nodes)
           for topic, nodes in publishers.items()):
        return "simulation", [], {}
    rows = snapshot.report["ros1"]["signals"]
    prefix = robot.sensor_discovery.topic_namespace if robot else None
    pins = {}
    if robot:
        nav = robot.hardware.navigation
        for kind, key in (("laser_scan", "scan_topic"), ("odometry", "odom_topic"),
                          ("point_cloud", "projection_source_topic")):
            if nav.get(key):
                pins[kind] = nav[key]
    if not prefix:
        # Never use the first matching substring or merge two vehicle namespaces.
        anchors = {row["topic"][:-len(suffix)] for row in rows
                   for kind, suffix in (("odometry", "/odom"), ("velocity_command", "/cmd_vel"),
                                        ("navigation_status", "/move_base/status"))
                   if row["kind"] == kind and row["topic"].endswith(suffix)}
        if len(anchors) > 1:
            return "mixed", [], {}
        prefix = next(iter(anchors), "")
        if not prefix:
            branches = {row["topic"].split("/")[1] for row in rows
                        if row["kind"] != "velocity_command" and row["topic"].count("/") > 1
                        and not row["topic"].startswith(("/move_base/", "/camera/", "/imu/"))}
            if len(branches) > 1:
                return "mixed", [], {}
    sources = []
    pending = {kind: "missing" for kind in pins}
    for row in rows:
        kind, topic = row["kind"], row["topic"]
        if (kind == "velocity_command" or not topic.startswith(prefix + "/")
                or pins.get(kind, topic) != topic):
            continue
        if row["message_type"] == "sensor_msgs/CompressedImage":
            # image_transport exposes additional encodings of the raw image.
            # Never count them as competing raw camera or depth sources.
            parent, _, transport = topic.rpartition("/")
            if transport in ("compressed", "compressedDepth") and any(
                r["topic"] == parent and r["message_type"] == "sensor_msgs/Image" for r in rows
            ):
                continue
            kind = "compressed_image"
        pending.pop(kind, None)
        sources.append(_Source(kind, topic, row["message_type"], tuple(publishers.get(topic, ()))))
    return None, sorted(sources, key=lambda item: item.topic), pending


def _reader(topics: tuple[str, ...]) -> Ros1DiagnosticsBackend | None:
    executable = shutil.which("rostopic")
    overlay = {}
    # A graphical launcher does not inherit an interactive shell's ROS setup.
    # Restrict fallback to the standard host installation and the reader process.
    root = Path("/opt/ros/noetic")
    if not executable or (executable == str(root / "bin/rostopic") and not os.getenv("ROS_DISTRO")):
        executable = str(root / "bin/rostopic")
        if not os.access(executable, os.X_OK):
            return None
        overlay = {
            "PATH": f"{root}/bin:/usr/bin:/bin",
            "PYTHONPATH": f"{root}/lib/python3/dist-packages",
            "LD_LIBRARY_PATH": f"{root}/lib",
            "ROS_DISTRO": "noetic", "ROS_VERSION": "1", "ROS_PYTHON_VERSION": "3",
            "ROS_ROOT": f"{root}/share/ros", "ROS_PACKAGE_PATH": f"{root}/share",
        }
    return Ros1DiagnosticsBackend(
        robot_id="vehicle-observer", rostopic_executable=executable,
        runner=SubprocessRos1CommandRunner(environment_overlay=overlay),
        policy=Ros1DiagnosticPolicy(topic_allowlist=topics, frame_allowlist=(), action_allowlist=(),
                                    max_samples=2, max_timeout_seconds=_TIMEOUT),
    )


def _stamp(sample: Any) -> int | None:
    if not isinstance(sample, Mapping) or not isinstance(sample.get("header"), Mapping):
        return None
    stamp = sample["header"].get("stamp")
    if not isinstance(stamp, Mapping):
        return None
    secs, nsecs = stamp.get("secs"), stamp.get("nsecs")
    if type(secs) is int and type(nsecs) is int and secs > 0 and 0 <= nsecs < 10**9:
        return secs * 10**9 + nsecs
    return None


def _live_pair(result: Mapping[str, Any]) -> bool:
    bounds = result.get("bounded", {})
    samples = result.get("samples", [])
    if (result.get("status") != "ok" or bounds.get("exit_code") != 0
            or bounds.get("timed_out") or bounds.get("output_truncated")
            or result.get("truncated") or len(samples) != 2):
        return False
    first, last = map(_stamp, samples)
    now = time.time_ns()
    return (first is not None and last is not None and now - 5 * 10**9 <= first < last <= now + 10**9
            and samples[0]["header"].get("frame_id") == samples[1]["header"].get("frame_id"))


def _reading(source: _Source, result: Mapping[str, Any]) -> tuple[str, str | None, dict[str, Any]]:
    """Project the live pair onto a small operator-facing set of scalar values."""
    role = source.kind
    if not _live_pair(result):
        return role, "unconfirmed", {}
    first, sample = result["samples"]
    values: dict[str, Any] = {}
    if role == "image":
        encoding = sample.get("encoding")
        if first.get("encoding") != encoding:
            return role, "changed", {}
        if encoding in ("rgb8", "bgr8", "rgba8", "bgra8", "mono8"):
            role = "rgb_image"
        elif encoding in ("16UC1", "32FC1"):
            role = "depth_image"
        else:
            return role, "unsupported", {}
        values["encoding"] = encoding
    if role in ("rgb_image", "depth_image", "point_cloud", "camera_info"):
        width, height = sample.get("width"), sample.get("height")
        if not all(type(n) is int and 0 < n < 2**32 for n in (width, height)):
            return role, "unconfirmed", {}
        if role == "point_cloud":
            values["points"] = width * height
        else:
            values.update(width=width, height=height)
    if role == "battery":
        value = sample.get("percentage")
        if type(value) in (float, int) and 0 <= value <= 1:
            values["percent"] = round(value * 100)
    if role == "laser_scan":
        value = sample.get("range_max")
        if type(value) in (float, int) and 0 < value < 100000:
            values["range_max_m"] = round(value, 2)
    return role, None, values


def _choose(sources: list[_Source], pending: dict[str, str]) -> list[_Source]:
    grouped: dict[str, list[_Source]] = defaultdict(list)
    for source in sources:
        grouped[source.kind].append(source)
    selected = []
    # RGB and depth commonly use the same ROS type; distinguish by live encoding.
    for kind in sorted(grouped, key=lambda key: key == "image"):
        group = grouped[kind]
        if (kind != "image" and len(group) > 1) or any(len(s.publishers) != 1 for s in group):
            pending[kind] = "ambiguous"
        elif len(selected) + len(group) > _MAX_INPUTS:
            pending[kind] = "limit"
        else:
            selected.extend(group)
    return selected


def adapt_vehicle_inputs(
    *, robot: RobotCapabilityProfile | None = None,
    deployment: RuntimeDeploymentProfile | None = None,
) -> dict[str, Any]:
    """Rebuild current input routes. No previous route is ever evidence of liveness."""
    bindings: dict[str, dict[str, str]] = {}
    readings: dict[str, dict[str, Any]] = {}
    report: dict[str, Any] = {
        "bindings": bindings, "readings": readings, "pending": {},
        "read_only": True, "motion_authorized": False, "profile_used": robot is not None,
    }
    if os.environ.get("ROS_VERSION") == "2":
        return {**report, "reason": "ros2"}
    before = check_vehicle_hardware(sample_sensors=False)
    report["observed_at"] = before.report["observed_at"]
    report["architecture"] = before.report["host"]["architecture"]
    report["interface_counts"] = {
        name: len(paths) for name, paths in (before.report["interfaces"] or {}).items()
    }
    reason, sources, pending = _sources(before, robot)
    report["pending"] = pending
    if reason:
        return {**report, "reason": reason}
    selected = _choose(sources, pending)
    if not selected:
        return {**report, "reason": None if pending else "no_inputs"}
    reader = _reader(tuple(source.topic for source in selected))
    if reader is None:
        return {**report, "reason": "no_reader"}

    def read(source: _Source) -> tuple[str, str | None, dict[str, Any]]:
        sample = reader.sample_topic(source.topic, sample_count=2, timeout_seconds=_TIMEOUT)
        return _reading(source, sample)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(read, selected))
    after = check_vehicle_hardware(sample_sensors=False)
    reason, current, _ = _sources(after, robot)
    if reason or before.discovery["master_uri"] != after.discovery["master_uri"]:
        return {**report, "reason": reason or "changed", "pending": {}}
    report["observed_at"] = after.report["observed_at"]
    signals = {row["topic"]: row for row in after.report["ros1"]["signals"]}
    by_role = defaultdict(list)
    for source, (role, error, values) in zip(selected, results):
        by_role[role].append((source, error, values))
    for role, group in by_role.items():
        source, error, values = group[0]
        if [s for s in sources if s.kind == source.kind] != [s for s in current if s.kind == source.kind]:
            pending[role] = "changed"
        elif len(group) > 1:
            pending[role] = "ambiguous"
        elif error:
            pending[role] = error
        elif source.kind == "image" and "image" in by_role:
            # An image with unknown encoding may be another source of this role.
            pending[role] = "ambiguous"
        else:
            bindings[role] = {"topic": source.topic, "message_type": source.message_type,
                              "publisher": source.publishers[0]}
            readings[role] = values
            row = signals[source.topic]
            row["evidence"] = "message_received"
            if "encoding" in values:
                row["encoding"] = values["encoding"]
    if robot is not None and deployment is not None:
        preview = compare_vehicle_profile(
            after, bindings=deployment.bindings, declared_capabilities=robot.capabilities,
            robot=robot, deployment=deployment,
        )
        report["tool_matching"] = preview["tool_matching"]
    return report


def reading_detail(values: Mapping[str, Any]) -> str:
    if "percent" in values:
        return f"电量 {values['percent']}%"
    if "points" in values:
        return f"每帧 {values['points']} 个点"
    if "width" in values:
        return f"{values['width']} × {values['height']}"
    if "range_max_m" in values:
        return f"标称量程上限 {values['range_max_m']} 米"
    return "数据在更新"


def write_vehicle_adaptation(report: Mapping[str, Any], *, out: TextIO) -> None:
    print("车端硬件检查 · 自动接入", file=out)
    interfaces = report.get("interface_counts", {})
    counts = [f"{label} {interfaces[key]} 个" for key, label in
              (("serial", "串口"), ("video", "视频接口"), ("can", "CAN 接口"))
              if interfaces.get(key)]
    if counts:
        print("本机可见  " + "，".join(counts), file=out)
    if report.get("profile_used"):
        print("已沿用本车已有配置核对信号。", file=out)
    if report.get("reason"):
        print(_HINTS[report["reason"]], file=out)
    for role, values in report["readings"].items():
        print(f"已接入  {_LABELS[role]}  {reading_detail(values)}", file=out)
    for role, reason in report["pending"].items():
        print(f"待确认  {_LABELS[role]}  {_HINTS[reason]}", file=out)
    for role in report.get("removed", []):
        if role not in report["pending"]:
            print(f"已断开  {_LABELS[role]}  本次未确认，已停用原连接。", file=out)
    if report.get("changed"):
        print("已重新匹配  " + "、".join(_LABELS[key] for key in report["changed"]), file=out)
    if "point_cloud" in report["bindings"]:
        print("已读到点云。仅凭点云无法确定雷达型号和导航方式。", file=out)
    if matching := report.get("tool_matching"):
        if any(t["tool"] == "navigate_to_point" and t["status"] == "candidate"
               for t in matching["tools"]):
            print("已有导航方案通过输入初检，运行前仍需复核定位和现场条件。", file=out)
        else:
            print("现有导航方案尚未通过输入初检。", file=out)
    print("本次仅检查和读取数据，未启动行驶或自主探索。再次打开可重新检查。", file=out)
