"""FireClaw task contracts and observation-only ROS1 tools."""

from functools import partial

from fireclaw_plugin_sdk import (
    TASK_TYPE_SERVICE_PREFIX, GatewayServiceSpec, PhysicalToolSpec, PluginApi,
    TaskInputBindingSpec, TaskTypeSpec,
)

from .runtime import LidarRuntime

PLUGIN = "fireclaw.lidar.terrain"
SERVICE = PLUGIN + ".runtime"
OPERATIONS = {
    "save_lidar_map": (
        "lidar_mapping", "Save local LiDAR map",
        "Export the running local 3D occupancy map to a new OctoMap .bt file. "
        "First-scan frame only, no global localization or motion.",
    ),
    "inspect_lidar_terrain": (
        "terrain_observation", "Inspect local terrain",
        "Summarize fresh ground, raised obstacles and unknown terrain samples, "
        "with a synchronized projected laser scan. Does not confirm traversability.",
    ),
    "preview_terrain_path": (
        "terrain_preview", "Preview terrain path",
        "Return a short, advisory local path toward an explicit relative goal. "
        "Use target.parameters.forward_m and left_m in metres, radius 0.5 to 3.0. "
        "This never drives the robot or proves arrival.",
    ),
}
GOAL = {
    "forward_m": {"type": "number", "minimum": 0.1, "maximum": 3.0},
    "left_m": {"type": "number", "minimum": -3.0, "maximum": 3.0},
}
OUTPUTS = {
    "save_lidar_map": {"map_file": "string", "sha256": "string", "scans": "integer",
                       "nodes": "integer", "resolution_m": "number", "lidar_xyz_m": "array"},
    "inspect_lidar_terrain": {"ground_samples": "integer", "raised_samples": "integer",
                              "obstacle_or_drop_samples": "integer", "unknown_samples": "integer",
                              "finite_beams": "integer", "nearest_return_m": "number"},
    "preview_terrain_path": {"segment_xy_m": "array", "goal_reached": "boolean"},
}


def register(api: PluginApi) -> None:
    if api.mode != "simulation" or api.config.get("enabled") is not True:
        return
    robot = api.role == "robot_agent"
    if robot and api.services.get("adapter") != "ros1":
        return
    if robot:
        runtime = api.services.get(SERVICE)
        if runtime is None:
            runtime = LidarRuntime(api.config)
            api.register_service(SERVICE, runtime)
            api.register_service(PLUGIN + ".lifecycle", GatewayServiceSpec(
                start=runtime.start, stop=runtime.close,
            ))
    for name, (task, title, description) in OPERATIONS.items():
        properties = GOAL if name == "preview_terrain_path" else {}
        schema = {"type": "object", "properties": properties,
                  "required": list(properties), "additionalProperties": False}
        api.register_service(TASK_TYPE_SERVICE_PREFIX + task, TaskTypeSpec(
            task_type=task, allowed_capabilities=(task,), success_tools=(name,),
            description=description, parameters_schema=schema,
            timeout_seconds=15, risk_level="low",
        ), data_only=True)
        if not robot:
            continue
        fields = {"frame_id": "string", "stamp": "number", "motion_authorized": "boolean",
                  **OUTPUTS[name]}
        api.register_physical_tool(PhysicalToolSpec(
            plugin_id=PLUGIN, name=name, label=title, description=description,
            input_schema=schema, action=name,
            output_schema={"type": "object", "required": list(fields),
                           "properties": {key: {"type": kind} for key, kind in fields.items()}},
            handler=partial(runtime.execute, name), domain="perception",
            safety_class="observation", risk_level="low", timeout_seconds=10,
            # SDK compatibility gate for a non-dry-run ROS adapter in simulation.
            # The real deployment mode is excluded before any registration.
            dry_run_only=False, allow_real_robot=True,
            required_sensors=("point_cloud",),
            sensor_alternatives={"point_cloud": ("lidar_3d",)},
            degraded_mode_policy="stop", resource_locks=("lidar_observation",),
            task_type=task, success_evidence=(task + "_completed",),
            task_input_bindings=tuple(
                TaskInputBindingSpec(key, (("parameters", key),), required=True)
                for key in properties
            ),
            metadata={"kind": "primitive", "primitive_capability": task, "robot_motion": False,
                      "authority": "advisory", "supported_deployment_modes": ["simulation"]},
        ))
