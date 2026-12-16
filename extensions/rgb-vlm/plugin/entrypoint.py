"""RGB camera -> bounded VLM service -> host-owned embodied memory sink."""

from __future__ import annotations

from fireclaw_plugin_sdk import (GatewayServiceSpec, ObservationHost, PluginApi, ToolSpec,
    PhysicalToolSpec, TaskInputBindingSpec, TaskTypeSpec, TASK_TYPE_SERVICE_PREFIX)
from .frames import Ros1RgbSource, Ros1RgbdSource
from .runtime import ObservationPolicy, VisualObservationService

SERVICE = "fireclaw.perception.rgb-vlm.runtime"
LIFECYCLE = "fireclaw.perception.rgb-vlm.lifecycle"
HOST = "fireclaw.robot-observation.host"
SCOPE = "fireclaw.robot-observation.scope"


def register(api: PluginApi) -> None:
    if api.mode not in {"simulation", "real"} or not api.config.get("enabled", False):
        return
    if api.mode == "real" and api.config.get("real_observation_enabled") is not True:
        return  # Real cameras require explicit deployment/privacy opt-in.
    host = api.services.get(HOST)
    if api.role == "robot_agent" and (
        not isinstance(host, ObservationHost) or host.runtime_mode != api.mode
    ):
        return
    api.register_service(TASK_TYPE_SERVICE_PREFIX + "visual_observation", TaskTypeSpec(
        task_type="visual_observation", allowed_capabilities=("rgb_observation",),
        success_tools=("capture_scene",), timeout_seconds=180, recovery_policy="abort", risk_level="low",
        description="Explicit fresh camera observation and image-backed report at the current robot location. "
                    "For move-then-observe requests, create a separate visual_observation node depending on navigation, "
                    "with capability_required=rgb_observation and target={frame_id:map,parameters:{source:current_camera,"
                    "observation_pose:{frame_id:map,x:<explicit destination x>,y:<explicit destination y>,yaw:<requested yaw>}}}. "
                    "observation_pose is the grounded robot observation location, not an object's position; "
                    "reuse the preceding navigation destination in this declared reference parameter, never fabricate a pose. "
                    "Preserve every requested operation; capture_scene returns actual image/event references for the report. "
                    "Image objects have UNKNOWN map positions and cannot authorize motion.",
        reference_pose_parameter="observation_pose",
        parameters_schema={"type":"object","properties":{"source":{"type":"string","const":"current_camera"},
            "observation_pose":{"type":"object","properties":{"frame_id":{"type":"string","const":"map"},
                "x":{"type":"number"},"y":{"type":"number"},"yaw":{"type":"number"}},
                "required":["frame_id","x","y"],"additionalProperties":False}},
            "required":["source","observation_pose"],"additionalProperties":False}), data_only=True)
    if api.role != "robot_agent":
        return
    policy = ObservationPolicy.from_config(api.config)
    service = api.services.get(SERVICE)
    if service is None:
        if api.services.get("adapter") != "ros1":
            return
        if (
            policy.depth_grounding_enabled
            and host.depth_grounding_enabled
            and (
                api.mode == "simulation"
                or (policy.real_observation_enabled and policy.real_depth_grounding_enabled)
            )
        ):
            source = Ros1RgbdSource(
                policy.topic,
                policy.depth_topic,
                policy.camera_info_topic,
                policy.map_frame,
                policy.sample_interval_seconds,
                policy.max_image_bytes,
                allow_latest_tf_fallback=(api.mode == "simulation"),
            )
        else:
            source = Ros1RgbSource(
                policy.topic, policy.sample_interval_seconds, policy.max_image_bytes,
            )
        service = VisualObservationService(host, source, policy)
    api.register_service(SERVICE, service)
    api.register_service(LIFECYCLE, GatewayServiceSpec(
        start=service.start, stop=service.stop, on_robot_event=service.on_robot_event,
    ))
    scope = api.services.get(SCOPE)
    def capture(_arguments, *, cancellation_requested=None, **_kwargs):
        if _arguments != {"source":"current_camera"}:
            return {"status":"failed","data":{},"error":"Expected source=current_camera",
                    "runtime_stopped":True,"resource_release_safe":True}
        result=service.capture(scope,cancellation_requested=cancellation_requested)
        return {"status":"succeeded" if result.get("status")=="observed" else result.get("status","failed"),
                "data":result,"error":None if result.get("status")=="observed" else result.get("reason"),
                # This finite camera operation owns no movement resources.
                "runtime_stopped":True,"resource_release_safe":True}
    api.register_physical_tool(PhysicalToolSpec(
        plugin_id="fireclaw.perception.rgb-vlm", name="capture_scene", label="Capture and describe current scene",
        description="Call with source=current_camera to capture a fresh RGB frame after this call and return its actual VLM description and image/event evidence. "
                    "No robot motion, depth or object map coordinates. Waits within shared camera/provider budgets.",
        input_schema={"type":"object","properties":{"source":{"type":"string","enum":["current_camera"]}},
                      "required":["source"],"additionalProperties":False},
        output_schema={"type":"object","properties":{"status":{"type":"string"},"event_id":{"type":"string"},
            "image_sha256":{"type":"string"},"observed_at":{"type":"string"},"summary":{"type":"string"},"entities":{"type":"array"}},
            "required":["status","event_id","image_sha256","observed_at","summary"]},
        action="capture_scene", handler=capture, domain="perception", safety_class="observation", risk_level="low",
        # This compatibility flag admits non-dry-run ROS execution (Gazebo
        # included). The simulation-only registration and host checks above
        # remain the deployment boundary; this tool is absent in real mode.
        dry_run_only=False,allow_real_robot=True,idempotent=False,timeout_seconds=130,
        required_sensors=("rgb_camera",),
        task_input_bindings=(
            TaskInputBindingSpec(
                "source",
                (("parameters", "source"), ("source",)),
                required=True,
                coercion="string",
            ),
        ),
        resource_locks=("rgb_camera",), success_evidence=("visual_observation_completed",),task_type="visual_observation",
        metadata={"kind":"primitive","primitive_capability":"rgb_observation","image_only":True,
                  "authority":"advisory","robot_motion":False,"deployment_modes":["simulation","real"]}))
    common = dict(roles=("robot_agent",), modes=("simulation", "real"), effect="read",
                  max_result_bytes=32768, metadata={"family": "rgb_observation", "extension_owned": True,
                                                  "image_only": True, "authority": "advisory"})
    api.register_tool(ToolSpec(
        name="observe_scene",
        description="Observe a fresh RGB scene, store advisory visual entity candidates with UNKNOWN positions. "
                    "No depth/TF/localization. Requests obey shared rate/storage budgets; inspect status on skips.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda _args: service.tick(scope) if scope else {"status": "skipped", "reason": "no_active_task_scope"},
        max_execution_seconds=service.completion_timeout_seconds+5, **common,
    ))
    api.register_tool(ToolSpec(
        name="get_scene_observation_status",
        description="Inspect RGB observer readiness, most recent result, freshness and budget/backoff status; no image upload.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=lambda _args: service.status(), **common,
    ))
    def inspect_kf(arguments):
        if not isinstance(arguments, dict):
            raise ValueError("inspect_entity_keyframe arguments must be an object")
        return service.inspect_keyframes(
            scope,
            entity_id=str(arguments.get("entity_id") or ""),
            question=str(arguments.get("question") or ""),
            relative_paths=arguments.get("relative_paths"),
            trigger=arguments.get("trigger"),
            limit=arguments.get("limit"),
        )
    if policy.keyframe_reinspection_enabled:
        api.register_tool(ToolSpec(
            name="inspect_entity_keyframe",
            description="Stage-2 bounded visual Q&A over stored keyframes for an entity. Read-only, shares VLM budgets, never authorizes motion.",
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "minLength": 1},
                    "question": {"type": "string", "minLength": 1, "maxLength": 300},
                    "relative_paths": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": policy.max_reinspection_frames,
                    },
                    "trigger": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": policy.max_reinspection_frames},
                },
                "required": ["entity_id", "question"],
                "additionalProperties": False,
            },
            handler=inspect_kf,
            max_execution_seconds=service.completion_timeout_seconds + 5,
            **common,
        ))
