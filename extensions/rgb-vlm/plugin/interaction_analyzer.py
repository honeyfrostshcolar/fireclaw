"""Dual-channel Learning-from-Doing interaction analyzer (MessyMem §3.2)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import logging
import math
from typing import Any, Callable, Mapping, Sequence


logger = logging.getLogger(__name__)

INTERACTION_PROPERTY_KEYS: frozenset[str] = frozenset({
    "accessible",
    "blocked",
    "locked",
    "openable",
    "passable",
    "pickable",
    "pushable",
    "fullness",
    "contents_summary",
})

OUTCOME_ATTRIBUTIONS: frozenset[str] = frozenset({
    "succeeded",
    "execution_failure",
    "environment_constraint",
})

CONSTRAINT_FAILURE_CATEGORIES: frozenset[str] = frozenset({
    "target_unreachable",
    "route_blocked",
    "obstacle_blocked",
    "locked_barrier",
})

_FORBIDDEN_COORDINATE_KEYS = frozenset({"pose", "x", "y", "z", "yaw", "frame_id"})

_INTERACTION_PROMPT = """You analyze a robot action using BEFORE and AFTER camera frames plus execution outcome metadata.
Return only one strict JSON object with exactly:
- outcome_attribution: one of "succeeded", "execution_failure", "environment_constraint"
  (use "execution_failure" for transient miss/slip/timeout that may succeed on retry;
   use "environment_constraint" for persistent physical blockage, locked/stuck fixtures, or collapsed passages)
- summary: string <= 500 characters in Chinese describing observed change and cause
- failure_reason: optional string <= 240 characters (null if succeeded)
- retry_recommended: boolean
- properties_updates: object mapping ONLY from [accessible, blocked, locked, openable, passable, pickable, pushable, fullness, contents_summary]
  to {"value": <bool|string|number|null>, "confidence": <0..1>, "reasoning": <string<=240>}.
Never invent metric coordinates, poses, distances, or override safety conclusions. No Markdown or extra text."""


@dataclass(frozen=True)
class InteractionAnalysisInput:
    mission_id: str
    task_id: str
    robot_id: str
    skill_name: str
    operation_id: str | None
    execution_status: str
    inputs: Mapping[str, Any]
    error: str | None
    failure_category: str | None
    pre_frame: Any | None
    post_frame: Any | None
    target_entity: Mapping[str, Any] | None
    observed_at: str


@dataclass(frozen=True)
class InteractionAnalysisResult:
    outcome_attribution: str
    analysis_source: str
    summary: str
    failure_reason: str | None
    retry_recommended: bool
    properties_updates: dict[str, dict[str, Any]]
    target_entity_id: str | None
    skill_name: str
    operation_id: str | None
    execution_status: str
    pre_image_sha256: str | None = None
    post_image_sha256: str | None = None
    observed_at: str | None = None
    authority: str = "advisory"

    def to_payload(self) -> dict[str, Any]:
        return {
            "authority": self.authority,
            "outcome_attribution": self.outcome_attribution,
            "analysis_source": self.analysis_source,
            "summary": self.summary,
            "failure_reason": self.failure_reason,
            "retry_recommended": self.retry_recommended,
            "properties_updates": dict(self.properties_updates),
            "target_entity_id": self.target_entity_id,
            "skill_name": self.skill_name,
            "operation_id": self.operation_id,
            "execution_status": self.execution_status,
            "pre_image_sha256": self.pre_image_sha256,
            "post_image_sha256": self.post_image_sha256,
            "observed_at": self.observed_at,
        }


def select_target_entity(
    *,
    inputs: Mapping[str, Any],
    entities: Sequence[Mapping[str, Any]],
    max_distance_m: float = 1.5,
) -> dict[str, Any] | None:
    """Match an action's target coordinates against active map entities."""
    explicit_id = inputs.get("entity_id")
    if isinstance(explicit_id, str) and explicit_id.strip():
        for entity in entities:
            if entity.get("entity_id") == explicit_id.strip() and entity.get("status") not in {"stale", "resolved"}:
                return dict(entity)
    tx, ty = inputs.get("x"), inputs.get("y")
    if isinstance(tx, bool) or isinstance(ty, bool) or not isinstance(tx, (int, float)) or not isinstance(ty, (int, float)):
        return None
    if not (math.isfinite(float(tx)) and math.isfinite(float(ty))):
        return None
    frame_id = str(inputs.get("frame_id") or "map").strip()
    best: tuple[float, dict[str, Any]] | None = None
    for entity in entities:
        if entity.get("status") in {"stale", "resolved"}:
            continue
        pose = entity.get("current_pose")
        if not isinstance(pose, Mapping):
            continue
        if str(pose.get("frame_id") or "").strip() != frame_id:
            continue
        ex, ey = pose.get("x"), pose.get("y")
        if isinstance(ex, bool) or isinstance(ey, bool) or not isinstance(ex, (int, float)) or not isinstance(ey, (int, float)):
            continue
        if not (math.isfinite(float(ex)) and math.isfinite(float(ey))):
            continue
        uncertainty = float(pose.get("uncertainty_radius_m") or 0.0)
        dist = math.hypot(float(ex) - float(tx), float(ey) - float(ty))
        if dist <= max_distance_m + max(0.0, uncertainty):
            if best is None or dist < best[0]:
                best = (dist, dict(entity))
    return best[1] if best is not None else None


def parse_interaction_analysis(content: str) -> dict[str, Any]:
    if not isinstance(content, str) or len(content.encode("utf-8")) > 16384:
        raise ValueError("invalid_interaction_analysis_size")
    text = content.strip()
    if text.startswith("```json\n") and text.endswith("\n```"):
        text = text[8:-4]

    def unique_object(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("duplicate_interaction_field")
            result[k] = v
        return result

    def reject_nonfinite(_val):
        raise ValueError("nonfinite_interaction_constant")

    parsed = json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_nonfinite)
    allowed_top = {"outcome_attribution", "summary", "failure_reason", "retry_recommended", "properties_updates"}
    if not isinstance(parsed, dict) or not {"outcome_attribution", "summary", "retry_recommended"} <= set(parsed) or set(parsed) - allowed_top:
        raise ValueError("invalid_interaction_fields")
    outcome = parsed["outcome_attribution"]
    if outcome not in OUTCOME_ATTRIBUTIONS:
        raise ValueError("invalid_outcome_attribution")
    summary = parsed["summary"]
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 500:
        raise ValueError("invalid_interaction_summary")
    failure_reason = parsed.get("failure_reason")
    if failure_reason is not None and (not isinstance(failure_reason, str) or len(failure_reason) > 240):
        raise ValueError("invalid_interaction_failure_reason")
    retry = parsed["retry_recommended"]
    if not isinstance(retry, bool):
        raise ValueError("invalid_retry_recommended")
    raw_props = parsed.get("properties_updates") or {}
    if not isinstance(raw_props, dict):
        raise ValueError("invalid_properties_updates")
    cleaned_props: dict[str, dict[str, Any]] = {}
    for key, prop in raw_props.items():
        if key in _FORBIDDEN_COORDINATE_KEYS or key not in INTERACTION_PROPERTY_KEYS:
            raise ValueError(f"disallowed_interaction_property:{key}")
        if not isinstance(prop, dict) or not {"value", "confidence", "reasoning"} <= set(prop):
            raise ValueError(f"invalid_property_entry:{key}")
        conf = prop["confidence"]
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(float(conf)) or not 0.0 <= float(conf) <= 1.0:
            raise ValueError(f"invalid_property_confidence:{key}")
        val = prop["value"]
        if val is not None and not isinstance(val, (bool, str, int, float)):
            raise ValueError(f"invalid_property_value:{key}")
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError(f"invalid_property_value:{key}")
        reasoning = prop["reasoning"]
        if not isinstance(reasoning, str) or len(reasoning) > 240:
            raise ValueError(f"invalid_property_reasoning:{key}")
        cleaned_props[key] = {
            "value": val,
            "confidence": min(float(conf), 0.7),
            "source": "interaction",
            "reasoning": reasoning,
        }
    return {
        "outcome_attribution": outcome,
        "summary": summary.strip(),
        "failure_reason": failure_reason.strip() if isinstance(failure_reason, str) else None,
        "retry_recommended": retry,
        "properties_updates": cleaned_props,
    }


def analyze_interaction(
    req: InteractionAnalysisInput,
    *,
    vlm_complete: Callable[[list[dict[str, Any]], int], str] | None = None,
    pre_image_sha256: str | None = None,
    post_image_sha256: str | None = None,
) -> InteractionAnalysisResult:
    """Attribute an action outcome via budgeted pre/post VLM or deterministic rules."""
    baseline = _deterministic_attribution(
        req,
        pre_image_sha256=pre_image_sha256,
        post_image_sha256=post_image_sha256,
    )
    if vlm_complete is None or req.pre_frame is None or req.post_frame is None:
        return baseline
    pre_jpeg = getattr(req.pre_frame, "jpeg", None)
    post_jpeg = getattr(req.post_frame, "jpeg", None)
    if not pre_jpeg or not post_jpeg:
        return baseline

    try:
        context_summary = {
            "skill_name": req.skill_name,
            "execution_status": req.execution_status,
            "failure_category": req.failure_category,
            "error": req.error,
            "target_entity": (
                {
                    "entity_id": req.target_entity.get("entity_id"),
                    "name": req.target_entity.get("canonical_name") or req.target_entity.get("name"),
                    "entity_kind": req.target_entity.get("entity_kind"),
                    "prior_properties": req.target_entity.get("properties") or {},
                }
                if req.target_entity is not None
                else None
            ),
        }
        messages = [
            {"role": "system", "content": _INTERACTION_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Action context JSON:\n{json.dumps(context_summary, ensure_ascii=False)}\nCompare Image 1 (BEFORE) and Image 2 (AFTER)."},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(pre_jpeg).decode("ascii")}},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(post_jpeg).decode("ascii")}},
                ],
            },
        ]
        raw = vlm_complete(messages, 2048)
        parsed = parse_interaction_analysis(raw)
        return InteractionAnalysisResult(
            outcome_attribution=parsed["outcome_attribution"],
            analysis_source="vlm_pre_post",
            summary=parsed["summary"],
            failure_reason=parsed["failure_reason"],
            retry_recommended=parsed["retry_recommended"],
            properties_updates=parsed["properties_updates"],
            target_entity_id=baseline.target_entity_id,
            skill_name=req.skill_name,
            operation_id=req.operation_id,
            execution_status=req.execution_status,
            pre_image_sha256=pre_image_sha256,
            post_image_sha256=post_image_sha256,
            observed_at=req.observed_at,
        )
    except Exception:
        logger.warning("VLM interaction analysis failed; falling back to deterministic rules", exc_info=True)
        return baseline


def _deterministic_attribution(
    req: InteractionAnalysisInput,
    *,
    pre_image_sha256: str | None,
    post_image_sha256: str | None,
) -> InteractionAnalysisResult:
    target_id = (
        str(req.target_entity["entity_id"])
        if req.target_entity is not None and req.target_entity.get("entity_id")
        else None
    )
    properties_updates: dict[str, dict[str, Any]] = {}
    if req.execution_status == "succeeded":
        outcome = "succeeded"
        retry = False
        failure_reason = None
        summary = f"动作 {req.skill_name} 执行成功。"
        if target_id is not None and req.skill_name == "navigate_to_point":
            properties_updates["accessible"] = {
                "value": True,
                "confidence": 0.7,
                "source": "interaction",
                "reasoning": f"Skill {req.skill_name} reached target.",
            }
            properties_updates["blocked"] = {
                "value": False,
                "confidence": 0.7,
                "source": "interaction",
                "reasoning": f"Route to target succeeded on {req.skill_name}.",
            }
    elif (req.failure_category or "") in CONSTRAINT_FAILURE_CATEGORIES:
        outcome = "environment_constraint"
        retry = False
        failure_reason = req.error or req.failure_category
        summary = f"动作 {req.skill_name} 受环境约束阻断（{req.failure_category}）。"
        if target_id is not None:
            properties_updates["accessible"] = {
                "value": False,
                "confidence": 0.7,
                "source": "interaction",
                "reasoning": f"Failed with constraint category {req.failure_category}.",
            }
            properties_updates["blocked"] = {
                "value": True,
                "confidence": 0.7,
                "source": "interaction",
                "reasoning": f"Target or approach blocked ({req.failure_category}).",
            }
    else:
        outcome = "execution_failure"
        retry = req.execution_status != "cancelled"
        failure_reason = req.error or req.failure_category
        summary = f"动作 {req.skill_name} 执行异常（{req.failure_category or req.execution_status}），可评估重试。"

    return InteractionAnalysisResult(
        outcome_attribution=outcome,
        analysis_source="deterministic_rule",
        summary=summary[:500],
        failure_reason=failure_reason[:240] if isinstance(failure_reason, str) else None,
        retry_recommended=retry,
        properties_updates=properties_updates,
        target_entity_id=target_id,
        skill_name=req.skill_name,
        operation_id=req.operation_id,
        execution_status=req.execution_status,
        pre_image_sha256=pre_image_sha256,
        post_image_sha256=post_image_sha256,
        observed_at=req.observed_at,
    )
