"""A separate motion contract. The LiDAR preview Tool stays observation-only."""

from fireclaw_plugin_sdk import (
    TASK_TYPE_SERVICE_PREFIX, GatewayServiceSpec, PhysicalToolSpec,
    PluginApi, TaskInputBindingSpec, TaskTypeSpec,
)
from .survey import Survey

PLUGIN = "fireclaw.exploration.terrain-gazebo"
SESSION = PLUGIN + ".session"
TASK = "terrain_exploration"
TOOL = "explore_lidar_terrain"
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"distance_m": {"type": "number", "minimum": 1, "maximum": 12},
                   "duration_seconds": {"type": "integer", "minimum": 10, "maximum": 180}},
    "required": ["distance_m", "duration_seconds"],
}
OUTPUT = {
    "type": "object",
    "required": ["status", "termination", "runtime_stopped", "resource_release_safe"],
    "properties": {
        "status": {"type": "string"}, "termination": {"type": "string"},
        "runtime_stopped": {"type": "boolean"}, "resource_release_safe": {"type": "boolean"},
        "cancellation_acknowledged": {"type": "boolean"}, "segments": {"type": "integer"},
        "rejections": {"type": "integer"}, "estimated_travel_m": {"type": "number"},
        "initial_area_m2": {"type": "number"}, "observed_ground_m2": {"type": "number"},
        "map": {"type": "object"},
    },
}


def register(api: PluginApi):
    if api.mode != "simulation" or api.config.get("enabled") is not True:
        return
    if api.role != "robot_agent" or api.services.get("adapter") != "ros1":
        return
    session = api.services.get(SESSION)
    if not session or not session.isolated():
        return
    api.register_service(TASK_TYPE_SERVICE_PREFIX + TASK, TaskTypeSpec(
        task_type=TASK, allowed_capabilities=(TASK,), success_tools=(TOOL,),
        description="Bounded autonomous forward survey on the isolated Gazebo rescue rover. "
                    "Use distance_m as travel budget and duration_seconds as wall deadline.",
        parameters_schema=SCHEMA, risk_level="medium", timeout_seconds=200,
    ), data_only=True)
    control = api.services.get(PLUGIN + ".control")
    if control is None:
        control = Survey(session)
        api.register_service(PLUGIN + ".control", control)
        api.register_service(PLUGIN + ".lifecycle",
                             GatewayServiceSpec(start=lambda: None, stop=control.close))

    def explore(args, *, cancellation_requested=None):
        return control.execute(args, api.services.get("fireclaw.lidar.terrain.runtime"),
                               cancellation_requested)

    api.register_physical_tool(PhysicalToolSpec(
        plugin_id=PLUGIN, name=TOOL, action=TOOL, label="Explore simulated terrain",
        description="Survey visible terrain frontiers, stop, and export a local OctoMap. Simulation only.",
        input_schema=SCHEMA, output_schema=OUTPUT, handler=explore,
        domain="exploration", safety_class="motion", risk_level="medium",
        # The live Gazebo ROS transport uses this SDK compatibility flag.
        dry_run_only=False, allow_real_robot=True, timeout_seconds=195,
        cancellation_ack_timeout_seconds=6, required_sensors=("point_cloud",),
        preconditions=("robot_online",), degraded_mode_policy="stop",
        resource_locks=("robot_motion", "local_navigation", "lidar_observation"),
        task_type=TASK, task_input_bindings=tuple(
            TaskInputBindingSpec(k, (("parameters", k),), required=True) for k in SCHEMA["required"]),
        success_evidence=("terrain_survey_saved",),
        metadata={"kind": "primitive", "primitive_capability": TASK,
                  "supported_deployment_modes": ["simulation"], "plugin_owned_physical_handler": True},
    ))
