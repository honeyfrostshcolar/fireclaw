"""Explainable V_T + V_S spatiotemporal revisit & exploration target scheduler."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from typing import Any, Sequence

from fireclaw_core.memory.entity_memory import FireClawEntity

DEFAULT_KIND_PRIORITIES: dict[str, float] = {
    "victim": 1.0,
    "fire_source": 0.9,
    "smoke_source": 0.85,
    "hazardous_material": 0.85,
    "exit": 0.7,
    "equipment": 0.55,
    "responder": 0.4,
    "obstacle": 0.35,
    "room_or_zone": 0.35,
    "robot": 0.25,
    "unknown": 0.3,
}


@dataclass(frozen=True)
class ExplorationValueConfig:
    w_temporal: float = 0.5
    w_semantic: float = 0.5
    stale_decay_seconds: float = 120.0
    distance_scale_m: float = 10.0
    age_weight: float = 0.5
    stale_bonus: float = 0.4
    candidate_bonus: float = 0.1
    query_match_bonus: float = 0.3

    def __post_init__(self) -> None:
        for name, val in (
            ("w_temporal", self.w_temporal),
            ("w_semantic", self.w_semantic),
            ("stale_decay_seconds", self.stale_decay_seconds),
            ("distance_scale_m", self.distance_scale_m),
            ("age_weight", self.age_weight),
            ("stale_bonus", self.stale_bonus),
            ("candidate_bonus", self.candidate_bonus),
            ("query_match_bonus", self.query_match_bonus),
        ):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"{name} must be finite numeric")
        if self.w_temporal < 0 or self.w_semantic < 0 or (self.w_temporal + self.w_semantic) <= 0:
            raise ValueError("Exploration weights must be non-negative with positive sum")
        if self.stale_decay_seconds <= 0 or self.distance_scale_m <= 0:
            raise ValueError("Decay and distance scales must be positive")


@dataclass(frozen=True)
class RevisitTargetRecommendation:
    entity_id: str
    canonical_name: str
    entity_kind: str
    status: str
    pose: dict[str, Any]
    v_total: float
    v_temporal: float
    v_semantic: float
    distance_m: float | None
    distance_discount: float
    reasons: tuple[str, ...]
    evidence_event_ids: tuple[str, ...]
    advisory_only: bool = True
    can_authorize_action: bool = False
    requires_current_state_revalidation: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _is_physically_blocked(entity: FireClawEntity) -> bool:
    props = entity.properties or {}
    for flag in ("blocked", "locked"):
        entry = props.get(flag)
        if isinstance(entry, dict) and entry.get("value") is True:
            return True
    acc = props.get("accessible")
    if isinstance(acc, dict) and acc.get("value") is False:
        return True
    return False


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def compute_temporal_value(
    entity: FireClawEntity,
    *,
    reference_ts: datetime,
    config: ExplorationValueConfig,
) -> tuple[float, list[str]]:
    seen_ts = _parse_iso(entity.last_seen_at)
    age_sec = max(0.0, (reference_ts - seen_ts).total_seconds())
    age_term = config.age_weight * (1.0 - math.exp(-age_sec / config.stale_decay_seconds))
    reasons = [f"age_seconds={round(age_sec, 1)}"]
    stale_term = 0.0
    if entity.status == "stale":
        stale_term += config.stale_bonus
        reasons.append("status_stale_boost")
    elif entity.status == "candidate":
        stale_term += config.candidate_bonus
        reasons.append("status_unconfirmed_candidate")
    return min(1.0, age_term + stale_term), reasons


def compute_semantic_value(
    entity: FireClawEntity,
    *,
    query: str | None,
    config: ExplorationValueConfig,
) -> tuple[float, list[str]]:
    base = DEFAULT_KIND_PRIORITIES.get(entity.entity_kind, 0.3)
    reasons = [f"kind_prior={entity.entity_kind}:{base:.2f}"]
    bonus = 0.0
    if query and query.strip():
        needle = query.strip().casefold()
        haystacks: list[str] = [entity.canonical_name, *entity.aliases]
        for attr in entity.attributes:
            if isinstance(attr, dict) and isinstance(attr.get("description"), str):
                haystacks.append(attr["description"])
        contents = entity.properties.get("contents_summary")
        if isinstance(contents, dict) and contents.get("value") is not None:
            haystacks.append(str(contents["value"]))
        joined = " ".join(str(item).casefold() for item in haystacks)
        tokens = [tok for tok in needle.split() if len(tok) >= 2] or [needle]
        if needle in joined or any(tok in joined for tok in tokens):
            bonus = config.query_match_bonus
            reasons.append("query_semantic_match")
    return min(1.0, base + bonus), reasons


def rank_revisit_targets(
    entities: Sequence[FireClawEntity],
    *,
    config: ExplorationValueConfig,
    frame_id: str = "map",
    robot_x: float | None = None,
    robot_y: float | None = None,
    floor: str | None = None,
    max_distance_m: float | None = None,
    query: str | None = None,
    reference_at: str | None = None,
    include_blocked: bool = False,
    limit: int = 5,
) -> list[RevisitTargetRecommendation]:
    """Score and rank positioned entities by V_total = distance_discount * (w_T * V_T + w_S * V_S)."""
    ref_dt = (
        _parse_iso(reference_at)
        if reference_at is not None
        else max(
            (_parse_iso(e.last_seen_at) for e in entities),
            default=datetime.now(timezone.utc),
        )
    )
    recs: list[RevisitTargetRecommendation] = []
    norm = config.w_temporal + config.w_semantic
    for entity in entities:
        if not include_blocked and _is_physically_blocked(entity):
            continue
        pose = entity.current_pose
        if pose is None or pose.frame_id != frame_id:
            continue
        if floor is not None and pose.floor != floor:
            continue
        distance_m: float | None = None
        discount = 1.0
        if robot_x is not None and robot_y is not None:
            distance_m = math.hypot(float(pose.x) - float(robot_x), float(pose.y) - float(robot_y))
            if max_distance_m is not None and distance_m > max_distance_m:
                continue
            discount = math.exp(-distance_m / config.distance_scale_m)
        vt, t_reasons = compute_temporal_value(entity, reference_ts=ref_dt, config=config)
        vs, s_reasons = compute_semantic_value(entity, query=query, config=config)
        v_total = discount * ((config.w_temporal * vt + config.w_semantic * vs) / norm)
        ev_ids = tuple(dict.fromkeys([*entity.mention_event_ids, *entity.observation_event_ids]))
        recs.append(RevisitTargetRecommendation(
            entity_id=entity.entity_id,
            canonical_name=entity.canonical_name,
            entity_kind=entity.entity_kind,
            status=entity.status,
            pose=pose.to_dict(),
            v_total=round(v_total, 6),
            v_temporal=round(vt, 6),
            v_semantic=round(vs, 6),
            distance_m=round(distance_m, 4) if distance_m is not None else None,
            distance_discount=round(discount, 6),
            reasons=tuple([*t_reasons, *s_reasons]),
            evidence_event_ids=ev_ids,
        ))
    recs.sort(key=lambda item: (-item.v_total, item.distance_m if item.distance_m is not None else 0.0, item.entity_id))
    return recs[:max(0, int(limit))]
