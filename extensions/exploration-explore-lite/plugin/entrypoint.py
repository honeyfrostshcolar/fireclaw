"""Typed Tools for the Explore Lite ROS1 simulation and real-robot runtime."""

import os
from pathlib import Path
import re

from fireclaw_plugin_sdk import (
    TASK_TYPE_SERVICE_PREFIX,
    GatewayServiceSpec,
    PhysicalToolSpec,
    PluginApi,
    TaskInputBindingSpec,
    TaskTypeSpec,
    ToolSpec,
)

from .runtime import ExploreLiteRuntime

PLUGIN_ID = "fireclaw.exploration.explore-lite"
SERVICE = f"{PLUGIN_ID}.runtime"
TASK_TYPE = "frontier_exploration"
TOOL = "explore_unknown_area"
TASK_TIMEOUT = 325
PARAMETERS = {
    "type": "object",
    "properties": {"duration_seconds": {"type": "integer", "minimum": 10, "maximum": 300}},
    "required": ["duration_seconds"],
    "additionalProperties": False,
}


_TOPIC_RE = re.compile(r"^/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*$")


def _validated_topic(raw: object, default: str) -> str:
    value = default if raw is None else str(raw).strip()
    if not _TOPIC_RE.fullmatch(value):
        raise ValueError(f"exploration topic must be an absolute ROS topic: {value!r}")
    return value


def _validated_frame(raw: object, default: str) -> str:
    value = (default if raw is None else str(raw)).strip().lstrip("/")
    if not value or any(part in {"", ".", ".."} for part in value.split("/")) or any(ch.isspace() for ch in value):
        raise ValueError(f"exploration TF frame must be a valid frame id: {raw!r}")
    return value


def register(api: PluginApi) -> None:
    if api.mode not in {"simulation", "real"} or not api.config.get("enabled", False):
        return
    api.register_service(
        TASK_TYPE_SERVICE_PREFIX + TASK_TYPE,
        TaskTypeSpec(
            task_type=TASK_TYPE,
            allowed_capabilities=(TASK_TYPE,),
            success_tools=(TOOL,),
            description=(
                "Explore a previously unmapped single-floor area and save a live occupancy map. "
                "Create one frontier_exploration node for the configured robot, "
                "with capability_required=frontier_exploration and target.parameters.duration_seconds "
                "set to a bounded wall-clock budget such as 180. The robot starts from its current pose. "
                "Report the termination reason and any available map. RGB-D observations can run "
                "during this task when that plugin is enabled."
            ),
            parameters_schema=PARAMETERS,
            parameters_only=True,
            timeout_seconds=TASK_TIMEOUT,
            risk_level="medium",
        ),
        data_only=True,
    )
    if api.role != "robot_agent" or api.services.get("adapter") != "ros1":
        return

    runtime = api.services.get(SERVICE)
    if runtime is None:
        configured_output = api.config.get("output_dir")
        if configured_output:
            output_dir = Path(configured_output).expanduser().resolve()
        else:
            assets_env = os.environ.get("FIRECLAW_ASSETS_DIR")
            assets_root = Path(assets_env).expanduser() if assets_env else (Path.home() / "fireclaw")
            output_dir = (assets_root / "maps").resolve()
        runtime = ExploreLiteRuntime(
            output_dir,
            mode=api.mode,
            allow_real_execution=bool(api.config.get("real_exploration_enabled", False)),
            scan_topic=_validated_topic(api.config.get("scan_topic"), "/scan"),
            odom_topic=_validated_topic(api.config.get("odom_topic"), "/odom"),
            map_topic=_validated_topic(api.config.get("map_topic"), "/map"),
            cmd_vel_topic=_validated_topic(api.config.get("cmd_vel_topic"), "/cmd_vel"),
            map_frame=_validated_frame(api.config.get("map_frame"), "map"),
            base_frame=_validated_frame(api.config.get("base_frame"), "base_footprint"),
            planner_frequency=float(api.config.get("planner_frequency", 0.5)),
            progress_timeout=float(api.config.get("progress_timeout", 20.0)),
        )
        api.register_service(SERVICE, runtime)
        api.register_service(
            f"{PLUGIN_ID}.lifecycle",
            GatewayServiceSpec(start=lambda: None, stop=runtime.close),
        )

    api.register_tool(
        ToolSpec(
            name="get_exploration_status",
            description="Read the current or last Explore Lite run, map statistics and stop result.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: runtime.status(),
            roles=("robot_agent",),
            modes=("simulation", "real"),
        )
    )
    api.register_physical_tool(
        PhysicalToolSpec(
            plugin_id=PLUGIN_ID,
            name=TOOL,
            label="Explore and map an unknown area",
            description="Own the robot's navigation while Explore Lite selects frontiers, then save the latest map.",
            input_schema=PARAMETERS,
            output_schema={"type": "object"},
            action=TOOL,
            handler=runtime.execute,
            domain="exploration",
            safety_class="motion",
            risk_level="medium",
            # The SDK uses this legacy flag to admit live ROS adapters in Gazebo.
            dry_run_only=False,
            allow_real_robot=True,
            timeout_seconds=TASK_TIMEOUT,
            cancellation_ack_timeout_seconds=13,
            required_sensors=("lidar",),
            preconditions=("robot_online",),
            degraded_mode_policy="stop",
            task_type=TASK_TYPE,
            task_input_bindings=(
                TaskInputBindingSpec("duration_seconds", (("parameters", "duration_seconds"),), required=True),
            ),
            resource_locks=("robot_motion", "local_navigation"),
            success_evidence=("exploration_map_saved",),
            operator_started_message=lambda _inputs: "正在自主探索并建立地图。",
            metadata={
                "kind": "primitive",
                "primitive_capability": TASK_TYPE,
                "spatial_scope": "single_floor_2d",
                "supported_deployment_modes": ["simulation", "real"],
                "plugin_owned_physical_handler": True,
            },
        )
    )
