from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
from typing import TYPE_CHECKING, Any

from fireclaw_core.agent.robot import EnvironmentState, RobotState
from fireclaw_core.memory.embodied_memory import (
    MEMORY_RUNTIME_MODES,
    EmbodiedMemoryProducer,
    SpatialMemoryContext,
)


logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from fireclaw_core.memory.entity_extraction import EntityExtractionPipeline


@dataclass(frozen=True)
class RobotMemorySnapshot:
    body_state_event_id: str | None = None
    environment_event_id: str | None = None
    sensor_event_ids: tuple[str, ...] = ()

    @property
    def evidence_event_ids(self) -> tuple[str, ...]:
        return tuple(
            event_id
            for event_id in (
                self.body_state_event_id,
                self.environment_event_id,
                *self.sensor_event_ids,
            )
            if event_id is not None
        )


class RobotMemoryRecorder:
    """Writes adapter state and explicit sensor observations to embodied memory."""

    def __init__(
        self,
        *,
        robot_producer: EmbodiedMemoryProducer,
        sensor_producer: EmbodiedMemoryProducer,
        runtime_mode: str,
        entity_extraction_pipeline: EntityExtractionPipeline | None = None,
        perception_producer: EmbodiedMemoryProducer | None = None,
    ) -> None:
        if robot_producer.producer_type != "robot_adapter":
            raise ValueError("robot_producer must use producer_type robot_adapter")
        if sensor_producer.producer_type != "sensor_adapter":
            raise ValueError("sensor_producer must use producer_type sensor_adapter")
        if runtime_mode not in MEMORY_RUNTIME_MODES:
            raise ValueError(
                f"Invalid runtime_mode: {runtime_mode}. "
                f"Must be one of: {sorted(MEMORY_RUNTIME_MODES)}"
            )
        self._robot_producer = robot_producer
        self._sensor_producer = sensor_producer
        self._runtime_mode = runtime_mode
        self._entity_extraction_pipeline = entity_extraction_pipeline
        if perception_producer is not None and perception_producer.producer_type != "perception":
            raise ValueError("perception_producer must use producer_type perception")
        self._perception_producer = perception_producer

    def record_snapshot(
        self,
        *,
        mission_id: str,
        robot_state: RobotState | None,
        environment_state: EnvironmentState | None,
        subtask_id: str | None = None,
        observed_at: str | None = None,
    ) -> RobotMemorySnapshot:
        timestamp = observed_at or datetime.now(timezone.utc).isoformat()
        body_state_event_id: str | None = None
        sensor_event_ids: tuple[str, ...] = ()
        environment_event_id: str | None = None
        if robot_state is not None:
            body_state_event_id = self._record_body_state(
                mission_id, robot_state, subtask_id, timestamp
            )
            sensor_event_ids = self._record_sensor_findings(
                mission_id, robot_state, subtask_id, timestamp
            )
        if environment_state is not None:
            environment_event = self._safe_record(
                self._robot_producer,
                mission_id=mission_id,
                event_type="observation",
                evidence_kind="runtime_evidence",
                payload={
                    "observation_kind": "environment_state",
                    "reachable_floors": environment_state.reachable_floors,
                    "hazards": list(environment_state.hazards),
                    "victims_by_floor": dict(environment_state.victims_by_floor),
                },
                source_type="robot_environment_state",
                robot_id=robot_state.robot_id if robot_state is not None else None,
                subtask_id=subtask_id,
                observed_at=timestamp,
                sensitivity="restricted",
            )
            environment_event_id = (
                environment_event.event_id if environment_event is not None else None
            )
        return RobotMemorySnapshot(
            body_state_event_id=body_state_event_id,
            environment_event_id=environment_event_id,
            sensor_event_ids=sensor_event_ids,
        )

    def record_sensor_observation(
        self,
        *,
        mission_id: str,
        robot_id: str,
        sensor_id: str,
        payload: dict[str, Any],
        confidence: float,
        source_type: str,
        subtask_id: str | None = None,
        observed_at: str | None = None,
        pose: SpatialMemoryContext | None = None,
        sensitivity: str = "standard",
    ) -> str | None:
        """Record a measurement without inventing missing confidence or pose."""
        event = self._safe_record(
            self._sensor_producer,
            mission_id=mission_id,
            event_type="observation",
            evidence_kind="sensor_evidence",
            payload=payload,
            source_type=source_type,
            sensor_id=sensor_id,
            robot_id=robot_id,
            subtask_id=subtask_id,
            observed_at=observed_at,
            pose=pose,
            confidence=confidence,
            sensitivity=sensitivity,
        )
        return event.event_id if event is not None else None

    def record_keyframe_inspection(
        self,
        *,
        mission_id: str,
        robot_id: str,
        subtask_id: str | None,
        payload: dict[str, Any],
        observed_at: str,
        derived_from: tuple[str, ...] = (),
        sensor_id: str = "rgb_vlm_keyframe_inspector",
    ) -> str | None:
        """Persist one derived Stage-2 visual keyframe inspection cognitive artifact."""
        if self._perception_producer is None:
            raise ValueError("keyframe_inspection_requires_perception_producer")
        clean_payload = {k: v for k, v in payload.items() if k != "entities"}
        event = self._safe_record(
            self._perception_producer,
            mission_id=mission_id,
            robot_id=robot_id,
            subtask_id=subtask_id,
            event_type="observation",
            evidence_kind="cognitive_artifact",
            payload=clean_payload,
            source_type="keyframe_inspector",
            sensor_id=sensor_id,
            method_id="fireclaw.rgb-vlm:keyframe-inspector:v1",
            observed_at=observed_at,
            sensitivity="standard",
            derived_from=tuple(derived_from),
        )
        return event.event_id if event is not None else None

    def record_visual_observation(
        self, *, mission_id: str, robot_id: str, subtask_id: str,
        sensor_id: str, payload: dict[str, Any], observed_at: str,
    ) -> str | None:
        """Persist image-backed VLM interpretation and optional calibrated pose.

        The trusted acquisition event is distinct from the derived cognitive
        observation. No aggregate detection confidence is invented for a scene,
        and an LLM interpretation is never relabeled as raw sensor evidence.
        """
        image = payload.get("image", {})
        if self._perception_producer is None:
            raise ValueError("visual_observation_requires_perception_producer")
        camera_spatial = (
            SpatialMemoryContext.from_dict(dict(payload["camera_pose"]))
            if isinstance(payload.get("camera_pose"), Mapping)
            else None
        )
        acquisition_payload: dict[str, Any] = {
            "observation_kind": "rgb_frame",
            "image": image,
            "authority": "advisory",
            "position_status": "grounded" if camera_spatial is not None else "unknown",
        }
        if camera_spatial is not None:
            acquisition_payload["camera_pose"] = camera_spatial.to_dict()
        acquisition = self._safe_record(
            self._robot_producer,
            mission_id=mission_id, robot_id=robot_id, subtask_id=subtask_id,
            event_type="observation", evidence_kind="runtime_evidence",
            payload=acquisition_payload,
            source_type="rgb_camera_frame", sensor_id=sensor_id,
            source_id=image.get("sha256"), observed_at=observed_at,
            pose=camera_spatial,
        )
        if acquisition is None:
            return None
        event = self._safe_record(
            self._perception_producer,
            mission_id=mission_id, robot_id=robot_id, subtask_id=subtask_id,
            event_type="observation", evidence_kind="cognitive_artifact",
            payload={**payload, "source_image_event_id": acquisition.event_id},
            source_type="rgb_vlm_scene", sensor_id=sensor_id,
            source_id=image.get("sha256"), method_id="fireclaw.rgb-vlm:v1",
            observed_at=observed_at, sensitivity="standard",
            pose=camera_spatial,
            derived_from=(acquisition.event_id,),
        )
        return event.event_id if event is not None else None

    def record_keyframe_inspection(
        self,
        *,
        mission_id: str,
        robot_id: str,
        subtask_id: str | None,
        payload: dict[str, Any],
        observed_at: str,
        derived_from: tuple[str, ...] = (),
        sensor_id: str = "rgb_vlm_keyframe_inspector",
    ) -> str | None:
        """Persist one derived Stage-2 visual keyframe inspection cognitive artifact."""
        if self._perception_producer is None:
            raise ValueError("keyframe_inspection_requires_perception_producer")
        clean_payload = {k: v for k, v in payload.items() if k != "entities"}
        event = self._safe_record(
            self._perception_producer,
            mission_id=mission_id,
            robot_id=robot_id,
            subtask_id=subtask_id,
            event_type="observation",
            evidence_kind="cognitive_artifact",
            payload=clean_payload,
            source_type="keyframe_inspector",
            sensor_id=sensor_id,
            method_id="fireclaw.rgb-vlm:keyframe-inspector:v1",
            observed_at=observed_at,
            sensitivity="standard",
            derived_from=tuple(derived_from),
        )
        return event.event_id if event is not None else None

    def _record_body_state(
        self,
        mission_id: str,
        robot_state: RobotState,
        subtask_id: str | None,
        observed_at: str,
    ) -> str | None:
        spatial_pose, payload_pose = _spatial_pose_from_robot_state(robot_state.pose)
        payload: dict[str, Any] = {
            "mode": robot_state.mode,
            "dry_run": robot_state.dry_run,
            "online": robot_state.online,
            "battery_percent": robot_state.battery_percent,
            "current_floor": robot_state.current_floor,
            "available_sensors": robot_state.available_sensors,
            "supports_real_execution": robot_state.supports_real_execution,
        }
        if payload_pose is not None:
            payload["pose"] = payload_pose
        event = self._safe_record(
            self._robot_producer,
            mission_id=mission_id,
            event_type="body_state",
            evidence_kind="runtime_evidence",
            payload=payload,
            source_type="robot_state",
            robot_id=robot_state.robot_id,
            subtask_id=subtask_id,
            observed_at=observed_at,
            pose=spatial_pose,
            sensitivity="restricted",
        )
        return event.event_id if event is not None else None

    def record_keyframe_inspection(
        self,
        *,
        mission_id: str,
        robot_id: str,
        subtask_id: str | None,
        payload: dict[str, Any],
        observed_at: str,
        derived_from: tuple[str, ...] = (),
        sensor_id: str = "rgb_vlm_keyframe_inspector",
    ) -> str | None:
        """Persist one derived Stage-2 visual keyframe inspection cognitive artifact."""
        if self._perception_producer is None:
            raise ValueError("keyframe_inspection_requires_perception_producer")
        clean_payload = {k: v for k, v in payload.items() if k != "entities"}
        event = self._safe_record(
            self._perception_producer,
            mission_id=mission_id,
            robot_id=robot_id,
            subtask_id=subtask_id,
            event_type="observation",
            evidence_kind="cognitive_artifact",
            payload=clean_payload,
            source_type="keyframe_inspector",
            sensor_id=sensor_id,
            method_id="fireclaw.rgb-vlm:keyframe-inspector:v1",
            observed_at=observed_at,
            sensitivity="standard",
            derived_from=tuple(derived_from),
        )
        return event.event_id if event is not None else None

    def _record_sensor_findings(
        self,
        mission_id: str,
        robot_state: RobotState,
        subtask_id: str | None,
        observed_at: str,
    ) -> tuple[str, ...]:
        diagnostics = robot_state.sensor_diagnostics
        findings = diagnostics.get("findings") if isinstance(diagnostics, dict) else None
        if not isinstance(findings, list):
            return ()
        event_ids: list[str] = []
        for finding in findings:
            if not isinstance(finding, dict):
                continue
            sensor_id = finding.get("sensor")
            confidence = finding.get("confidence")
            if (
                not isinstance(sensor_id, str)
                or not sensor_id
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
            ):
                continue
            event = self._safe_record(
                self._sensor_producer,
                mission_id=mission_id,
                event_type="observation",
                evidence_kind="sensor_evidence",
                payload={"observation_kind": "sensor_discovery", "finding": dict(finding)},
                source_type="sensor_discovery",
                sensor_id=sensor_id,
                robot_id=robot_state.robot_id,
                subtask_id=subtask_id,
                observed_at=observed_at,
                confidence=float(confidence),
            )
            if event is not None:
                event_ids.append(event.event_id)
        return tuple(event_ids)

    def _safe_record(self, producer: EmbodiedMemoryProducer, **kwargs: Any):
        try:
            event = producer.record_event(runtime_mode=self._runtime_mode, **kwargs)
        except Exception:
            logger.warning("Failed to write robot embodied-memory event", exc_info=True)
            return None
        # Entity extraction is opt-in through the structured ``entities``
        # payload.  Sensor/state observations without that field must not
        # trigger a historical-memory scan on the physical execution path.
        if (
            event.event_type == "observation"
            and self._entity_extraction_pipeline is not None
            and "entities" in event.payload
        ):
            try:
                report = self._entity_extraction_pipeline.process_observation(event)
                if report.issues:
                    logger.warning(
                        "Entity extraction reported %d issue(s) for observation %s: %s",
                        len(report.issues),
                        event.event_id,
                        [issue.message for issue in report.issues],
                    )
            except Exception:
                logger.warning(
                    "Entity extraction failed for persisted observation %s",
                    event.event_id,
                    exc_info=True,
                )
        return event


def _optional_finite_number(value: Any, *, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be numeric")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{field_name} must be finite")
    return numeric


def _spatial_pose_from_robot_state(
    pose_data: Any,
) -> tuple[SpatialMemoryContext | None, dict[str, Any] | None]:
    """Build a SpatialMemoryContext and normalized body_state pose payload."""
    if pose_data is None:
        return None, None
    if not isinstance(pose_data, Mapping):
        logger.warning("Ignoring non-mapping robot_state pose")
        return None, None
    try:
        frame_id = pose_data.get("frame_id")
        if not isinstance(frame_id, str) or not frame_id.strip():
            raise ValueError("robot_state pose frame_id must be a non-empty string")
        x = _optional_finite_number(pose_data.get("x"), field_name="pose.x")
        y = _optional_finite_number(pose_data.get("y"), field_name="pose.y")
        if x is None or y is None:
            raise ValueError("robot_state pose requires x and y")
        z = _optional_finite_number(pose_data.get("z"), field_name="pose.z")
        yaw = _optional_finite_number(pose_data.get("yaw"), field_name="pose.yaw")
        uncertainty = _optional_finite_number(
            pose_data.get("uncertainty_radius_m"),
            field_name="pose.uncertainty_radius_m",
        )
        raw_floor = pose_data.get("floor")
        floor = str(raw_floor).strip() if raw_floor is not None and str(raw_floor).strip() else None
        spatial_pose = SpatialMemoryContext(
            frame_id=frame_id.strip(),
            x=x,
            y=y,
            z=z,
            floor=floor,
            uncertainty_radius_m=uncertainty if uncertainty is not None else 0.0,
        )
        payload_pose: dict[str, Any] = {
            "frame_id": spatial_pose.frame_id,
            "x": spatial_pose.x,
            "y": spatial_pose.y,
        }
        if z is not None:
            payload_pose["z"] = z
        if yaw is not None:
            payload_pose["yaw"] = yaw
        if floor is not None:
            payload_pose["floor"] = floor
        if uncertainty is not None:
            payload_pose["uncertainty_radius_m"] = spatial_pose.uncertainty_radius_m
        return spatial_pose, payload_pose
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid robot_state pose", exc_info=True)
        return None, None
