"""Data-only plugin requirements and evidence matching. No ROS calls or motion grants."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import yaml

from fireclaw_core.sensors.discovery import SensorMappingRule


@dataclass(frozen=True)
class Signal:
    topic: str
    message_type: str
    sensor: str
    binding: str
    label: str


# The binding is resolved in the navigation Profile or the owning plugin's config.
SIGNALS = {
    "laser_scan": Signal("/scan", "sensor_msgs/LaserScan", "lidar", "scan_topic", "二维激光扫描"),
    "odometry": Signal("/odom", "nav_msgs/Odometry", "odometry", "odom_topic", "里程计"),
    "navigation_status": Signal("/move_base/status", "actionlib_msgs/GoalStatusArray",
                                "navigation_status", "", "导航服务状态"),
    "rgb_image": Signal("/camera/image_raw", "sensor_msgs/Image", "rgb_camera", "topic", "RGB 图像"),
    "depth_image": Signal("/camera/depth/image_raw", "sensor_msgs/Image", "depth_camera",
                          "depth_topic", "深度图像"),
    "camera_info": Signal("/camera/depth/camera_info", "sensor_msgs/CameraInfo",
                          "camera_info", "camera_info_topic", "相机内参"),
    "point_cloud": Signal("/points", "sensor_msgs/PointCloud2", "point_cloud",
                          "point_cloud_topic", "点云"),
    "imu": Signal("/imu", "sensor_msgs/Imu", "imu", "imu_topic", "惯性测量"),
}
_TOPIC = re.compile(r"/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*")
_RGB_ENCODINGS = {"rgb8", "bgr8", "rgba8", "bgra8", "mono8"}


@dataclass(frozen=True)
class ToolRequirement:
    runtime: str
    modes: tuple[str, ...]
    signals: tuple[str, ...]
    map: str = "none"
    map_publisher: str = ""
    fixed_topics: bool = False
    conditional_signals: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Keys are declared sensor roles or ROS topics under the robot namespace.
    # Publisher identity complements a signal's independent freshness check.
    runtime_publishers: Mapping[str, str] = field(default_factory=dict)
    real_opt_in_key: str = ""

    @classmethod
    def parse(cls, data: Any) -> "ToolRequirement":
        if not isinstance(data, dict) or set(data) - set(cls.__dataclass_fields__):
            raise ValueError("Invalid hardware_requirements fields")
        runtime = data.get("runtime")
        if not isinstance(runtime, str) or not runtime.isprintable() or not runtime.strip():
            raise ValueError("hardware_requirements.runtime must be a nonempty string")

        def choices(items: Any, allowed: Sequence[str]) -> tuple[str, ...]:
            if not isinstance(items, list) or not items or any(
                not isinstance(item, str) or item not in allowed for item in items
            ):
                raise ValueError("Invalid hardware_requirements choices")
            return tuple(dict.fromkeys(items))

        kind = data.get("map", "none")
        if kind not in ("none", "occupancy_grid", "online_grid"):
            raise ValueError("Invalid hardware_requirements.map")
        publisher = data.get("map_publisher", "")
        fixed = data.get("fixed_topics", False)
        conditions = data.get("conditional_signals", {})
        outputs = data.get("runtime_publishers", {})
        real_opt_in = data.get("real_opt_in_key", "")
        signals = choices(data.get("signals"), tuple(SIGNALS))

        def graph_name(name: Any) -> bool:
            return isinstance(name, str) and len(name) <= 256 and bool(_TOPIC.fullmatch(name))

        if not isinstance(outputs, dict) or any(
            (topic not in signals and not graph_name(topic)) or not graph_name(node)
            for topic, node in outputs.items()
        ):
            raise ValueError("Invalid hardware_requirements.runtime_publishers")
        if not isinstance(conditions, dict) or not isinstance(fixed, bool):
            raise ValueError("Invalid conditional_signals or fixed_topics")
        if not isinstance(real_opt_in, str) or (real_opt_in and not real_opt_in.isidentifier()):
            raise ValueError("Invalid hardware_requirements.real_opt_in_key")
        if not isinstance(publisher, str) or (publisher and not _TOPIC.fullmatch(publisher)):
            raise ValueError("Invalid map_publisher")
        if kind == "online_grid" and not publisher:
            raise ValueError("Online mapping requires a known map_publisher")
        return cls(
            runtime, choices(data.get("modes"), ("real", "simulation")),
            signals, kind, publisher, fixed,
            {key: choices(value, tuple(SIGNALS)) for key, value in conditions.items()},
            dict(outputs), real_opt_in,
        )


@dataclass(frozen=True)
class HardwareBindings:
    navigation: Mapping[str, Any] = field(default_factory=dict)
    map_file: Path | None = None
    terrain: str = "planar"
    selected: tuple[str, ...] | None = None

    @classmethod
    def from_profile(cls, raw: Mapping[str, Any], parent: Path) -> "HardwareBindings":
        deployment = raw.get("deployment", {})
        plugins = raw.get("plugins", {})
        if not isinstance(deployment, dict) or not isinstance(plugins, dict):
            raise ValueError("deployment and plugins must be tables")
        bindings = deployment.get("bindings", {})
        if not isinstance(bindings, dict):
            raise ValueError("deployment.bindings must be a table")
        navigation = bindings.get("navigation", {})
        if not isinstance(navigation, dict):
            raise ValueError("deployment.bindings.navigation must be a table")
        terrain = raw["robot"].get("terrain", "planar")
        if terrain not in ("planar", "uneven", "unknown"):
            raise ValueError("robot.terrain must be planar, uneven or unknown")
        if ("projection_source_topic" in navigation) != ("projection_node" in navigation):
            raise ValueError("Configure navigation.projection_source_topic and projection_node together")
        for name in ("map_topic", "scan_topic", "odom_topic", "cmd_vel_topic",
                     "projection_source_topic", "projection_node"):
            if name in navigation and (
                not isinstance(navigation[name], str) or len(navigation[name]) > 256
                or not _TOPIC.fullmatch(navigation[name])
            ):
                raise ValueError(f"navigation.{name} must be an absolute ROS topic")
        selected = plugins.get("selected")
        if selected is not None and (
            not isinstance(selected, list) or any(not isinstance(item, str) for item in selected)
        ):
            raise ValueError("plugins.selected must be a list of plugin IDs")
        path = navigation.get("map_file")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise ValueError("navigation.map_file must be a nonempty string")
        return cls(navigation, parent / Path(path).expanduser() if path else None,
                   terrain, tuple(selected) if selected is not None else None)


def map_file_status(path: Path | None) -> str:
    """Check local metadata once during setup/startup. Never load map pixels."""
    if path is None:
        return "not_configured"
    if path.suffix.lower() not in {".yaml", ".yml"}:
        return "unsupported_format"
    try:
        if not path.is_file() or path.stat().st_size > 65536:
            return "unreadable"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("image"), str):
            return "invalid_yaml"
        resolution = float(data.get("resolution", 0))
        origin = data.get("origin")
        if not (math.isfinite(resolution) and resolution > 0 and isinstance(origin, list)
                and len(origin) == 3 and all(math.isfinite(float(v)) for v in origin)):
            return "invalid_yaml"
        image = path.parent / data["image"]
        if not image.is_file() or image.stat().st_size == 0:
            return "missing_image"
    except (OSError, ValueError, TypeError, OverflowError, RecursionError, yaml.YAMLError):
        return "unreadable"
    return "grid_files_present"


@dataclass(frozen=True)
class BoundTool:
    name: str
    owner: str
    requirement: ToolRequirement
    topics: Mapping[str, str]
    blockers: tuple[str, ...]
    runtime_publishers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class HardwareMatcher:
    tools: tuple[BoundTool, ...]
    bindings: HardwareBindings
    map_status: str
    map_topic: str
    command_topic: str
    map_frame: str

    @classmethod
    def bind(cls, manifests: Sequence[Any], *, mode: str, profile: Any,
             configs: Mapping[str, Mapping[str, Any]], active: Mapping[str, str] | None = None,
             ) -> "HardwareMatcher":
        bindings = getattr(profile, "hardware", HardwareBindings())
        nav = bindings.navigation
        discovery = getattr(profile, "sensor_discovery", None)
        prefix = getattr(discovery, "topic_namespace", None) or ""
        map_status = map_file_status(bindings.map_file)
        map_topic = nav.get("map_topic", "/map")
        command_topic = nav.get("cmd_vel_topic", prefix + "/cmd_vel")
        map_frame = nav.get("map_frame", "map")
        tools = []
        for manifest in manifests:
            owner = manifest.plugin_id
            config = configs.get(owner, {})
            for name, rule in manifest.hardware_requirements.items():
                if active is not None and active.get(name) != owner:
                    continue
                blockers = []
                if mode not in rule.modes:
                    blockers.append("mode_unsupported")
                elif mode == "real" and rule.real_opt_in_key and config.get(rule.real_opt_in_key) is not True:
                    blockers.append("real_mode_not_enabled")
                if bindings.selected is not None and owner not in bindings.selected:
                    blockers.append("plugin_not_selected")
                if config.get("enabled", manifest.enabled_by_default) is not True:
                    blockers.append("plugin_disabled")
                if profile is not None:
                    if name not in profile.enabled_skills or not profile.enabled:
                        blockers.append("tool_disabled")
                    if not profile.sensor_discovery.enabled:
                        blockers.append("discovery_disabled")
                    if profile.adapter != "ros1":
                        blockers.append("adapter_unsupported")
                elif mode == "real":
                    blockers.append("profile_required")
                if rule.map != "none":
                    namespace = str(config.get("namespace", "")).strip("/")
                    if (namespace and "/" + namespace != prefix) or (
                        prefix and not command_topic.startswith(prefix + "/")
                    ):
                        blockers.append("namespace_mismatch")
                    if bindings.terrain != "planar":
                        blockers.append("terrain_unsupported")
                    if map_status not in ("grid_files_present", "not_configured"):
                        blockers.append("map_" + map_status)
                    if rule.map == "online_grid" and bindings.map_file is not None:
                        blockers.append("static_map_configured")
                    if rule.fixed_topics and (prefix or map_topic != "/map" or command_topic != "/cmd_vel"):
                        blockers.append("fixed_topics_required")
                roles = list(rule.signals)
                for key, extra in rule.conditional_signals.items():
                    if config.get(key) is True:
                        roles.extend(extra)
                projected = "laser_scan" in roles and "projection_source_topic" in nav
                if projected:
                    roles.append("point_cloud")
                topics = {}
                for role in roles:
                    signal = SIGNALS[role]
                    options = nav if role in ("laser_scan", "odometry") else config
                    topic = options.get(signal.binding, prefix + signal.topic)
                    if projected and role == "point_cloud":
                        topic = nav["projection_source_topic"]
                    if not isinstance(topic, str) or not _TOPIC.fullmatch(topic) or len(topic) > 256:
                        blockers.append("invalid_topic")
                        continue
                    if prefix and not topic.startswith(prefix + "/"):
                        blockers.append("namespace_mismatch")
                    if rule.fixed_topics and role in rule.signals and topic != signal.topic:
                        blockers.append("fixed_topics_required")
                    topics[role] = topic
                outputs = {}
                for key, node in rule.runtime_publishers.items():
                    topic = prefix + key if key.startswith("/") else topics.get(key)
                    if topic is None:
                        continue  # The invalid sensor binding already blocked this tool.
                    if topic in outputs and outputs[topic] != prefix + node:
                        blockers.append("runtime_publisher_mismatch")
                    outputs[topic] = prefix + node
                tools.append(BoundTool(name, owner, rule, topics, tuple(dict.fromkeys(blockers)), outputs))
        return cls(tuple(tools), bindings, map_status, map_topic, command_topic, map_frame)

    def sensor_rules(self) -> tuple[SensorMappingRule, ...]:
        return tuple(dict.fromkeys(
            SensorMappingRule(topic, SIGNALS[role].message_type, SIGNALS[role].sensor,
                              source="plugin")
            for tool in self.tools if not tool.blockers for role, topic in tool.topics.items()
        ))

    def runtime_topics(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(topic for tool in self.tools if not tool.blockers
                                   for topic in tool.runtime_publishers))

    def evaluate(self, *, observations: Sequence[Mapping[str, Any]],
                 publishers: Mapping[str, Sequence[str]],
                 subscribers: Mapping[str, Sequence[str]] | Sequence[str],
                 types: Mapping[str, str], pose: Mapping[str, Any] | None = None,
                 preview: bool = False) -> dict[str, Any]:
        """Intersect exact topic, message type, source health, plugin and map constraints."""
        observed = {(row["topic"], row["message_type"]): row for row in observations}
        rows = []
        for tool in self.tools:
            reasons = list(tool.blockers)
            if any(tuple(publishers.get(topic, ())) != (node,)
                   for topic, node in tool.runtime_publishers.items()):
                reasons.append("runtime_publisher_mismatch")
            missing = []
            for role, topic in tool.topics.items():
                signal = SIGNALS[role]
                item = observed.get((topic, signal.message_type), {})
                sensors = ("point_cloud", "lidar_3d") if role == "point_cloud" else (signal.sensor,)
                valid = len(publishers.get(topic, ())) == 1 and (
                    item.get("evidence") == "message_received" if preview else
                    item.get("status") == "verified" and item.get("health_status") == "healthy"
                    and item.get("sensor") in sensors
                )
                if role == "rgb_image" and item.get("encoding") not in _RGB_ENCODINGS:
                    valid = False
                if role == "depth_image" and item.get("encoding") not in ("16UC1", "32FC1"):
                    valid = False
                if role == "laser_scan" and not preview:
                    expected = self.bindings.navigation.get("scan_frame")
                    if expected and item.get("frame_id") != expected:
                        reasons.append("scan_frame_mismatch")
                if not valid:
                    missing.append(role)
            if missing:
                reasons.append("signals_unverified")
            projection = self.bindings.navigation.get("projection_node")
            if projection and "laser_scan" in tool.topics:
                # Only a configured upstream converter can link these two streams.
                # A coexisting depth camera or another scan is not evidence of that link.
                source = tool.topics.get("point_cloud", "")
                if (not isinstance(subscribers, Mapping)
                        or projection not in subscribers.get(source, ())
                        or projection not in publishers.get(tool.topics["laser_scan"], ())):
                    reasons.append("projection_source_mismatch")
            rule = tool.requirement
            if rule.map != "none":
                nodes = publishers.get(self.map_topic, ())
                if not nodes or types.get(self.map_topic) != "nav_msgs/OccupancyGrid":
                    reasons.append("grid_unavailable")
                elif len(nodes) != 1 or (
                    (rule.map == "online_grid" or self.bindings.map_file is not None)
                    and rule.map_publisher and rule.map_publisher not in nodes
                ):
                    reasons.append("map_source_mismatch")
                if (self.command_topic not in subscribers
                        or types.get(self.command_topic) != "geometry_msgs/Twist"):
                    reasons.append("command_interface_unverified")
                if not preview and (not pose or pose.get("frame_id") != self.map_frame or not all(
                    isinstance(pose.get(axis), (float, int)) and math.isfinite(pose[axis])
                    for axis in ("x", "y", "yaw")
                )):
                    reasons.append("localization_unavailable")
            rows.append({
                "tool": tool.name, "plugin_id": tool.owner, "runtime": rule.runtime,
                "status": "blocked" if reasons else ("candidate" if preview else "matched"),
                "reasons": reasons, "missing_signals": missing, "topics": dict(tool.topics),
            })
        return {"tools": rows, "map_file_status": self.map_status,
                "matched_tools": [row["tool"] for row in rows if row["status"] == "matched"],
                "motion_authorized": False}
