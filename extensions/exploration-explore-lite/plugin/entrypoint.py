"""Typed Tools for the Explore Lite ROS1 simulation runtime."""

from pathlib import Path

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


def register(api: PluginApi) -> None:
    if api.mode != "simulation" or not api.config.get("enabled", False):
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
            timeout_seconds=TASK_TIMEOUT,
            risk_level="medium",
        ),
        data_only=True,
    )
    if api.role != "robot_agent" or api.services.get("adapter") != "ros1":
        return

    runtime = api.services.get(SERVICE)
    if runtime is None:
        runtime = ExploreLiteRuntime(Path(api.config.get("output_dir", "exploration-maps")).resolve())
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
            modes=("simulation",),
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
                "supported_deployment_modes": ["simulation"],
                "plugin_owned_physical_handler": True,
            },
        )
    )
