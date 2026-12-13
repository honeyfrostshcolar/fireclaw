"""Hybrid 2D semantic zone graph and dynamic topology layer for firefighting rescue."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
from typing import Any, TypeVar

from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.world_state_belief import WorldStateObservation


MAP_FRAME_ID = "map"
HAZARD_PRIORITY: dict[str, int] = {"none": 0, "smoke": 1, "fire": 2}
VALID_HAZARD_LEVELS = frozenset(HAZARD_PRIORITY)
VALID_PORTAL_STATUSES = frozenset({"open", "blocked"})
INACTIVE_ENTITY_STATUSES = frozenset({"stale", "contradicted"})
DEFAULT_LATERAL_OFFSET_M = 0.75
MIN_STANDOFF_CLEARANCE_M = 0.55
DEFAULT_MAP_OBSERVED_AT = "1970-01-01T00:00:00+00:00"

_T = TypeVar("_T")

_CN_SPATIAL_MODIFIER_PREFIX_RE = re.compile(
    r"^.*?(?:后面的|前面的|旁边的|背后的|后方的|旁侧的|左边的|右边的|附近的|里面的|里的|上的|背后|后面|前面|旁边|后方|旁侧)"
)
_CN_CAMERA_VIEWPOINT_PREFIX_RE = re.compile(
    r"^(?:(?:画面|视野|镜头)?(?:正前方|正中|前方|前景|左侧|右侧|左边|右边|左|右|中间|中央)(?:的|侧|方|边)?)+"
)
_PAREN_NOTE_RE = re.compile(r"[（(][^）)]*[）)]")
_SHADOW_ARTIFACT_RE = re.compile(r"阴影|投影|\bshadow\b", re.IGNORECASE)
_CN_REFERENT_FILLER_PREFIX_RE = re.compile(r"^(?:的|那个|那|这|个)+")
_CN_VIEWPOINT_SUFFIX_RE = re.compile(r"(?:的)?(?:侧面|侧边|侧方|正面|背面|后面|旁边)$")
_EN_SPATIAL_MODIFIER_SUFFIX_RE = re.compile(
    r"\s+(?:behind|beside|in\s+front\s+of|next\s+to|near)\b.*$",
    flags=re.IGNORECASE,
)
_LOCATION_SUFFIXES = ("附近", "门口", "入口", "那边", "那里", "口", "处")
_CJK_FILLER_CHARS = frozenset({"子", "个", "的", "色", "物", "体", "处", "口", "那", "这", "些", "状", "型"})
_CJK_FILLER_PHRASES: tuple[str, ...] = ("东西", "物体", "结构", "区域", "地方")
_CONCEPT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("_color:red", ("深红", "红色", "红", "red")),
    ("_color:blue", ("深蓝", "蓝色", "蓝", "blue")),
    ("_color:orange", ("橙色", "橙", "orange")),
    ("_color:yellow", ("黄色", "黄", "yellow")),
    ("_color:green", ("绿色", "绿", "green")),
    ("_color:white", ("白色", "白", "white")),
    ("_color:black", ("黑色", "黑", "black")),
    ("_color:brown", ("棕色", "棕", "brown")),
    ("_color:gray", ("深灰", "浅灰", "灰色", "灰", "gray", "grey")),
    ("_dir:east", ("东侧", "东边", "东头", "东", "east")),
    ("_dir:west", ("西侧", "西边", "西头", "西", "west")),
    ("_dir:south", ("南侧", "南边", "南头", "南", "south")),
    ("_dir:north", ("北侧", "北边", "北头", "北", "north")),
    ("_concept:box", ("长方体", "立方体", "矩形", "方块", "箱子", "盒子", "箱", "盒", "crate", "box", "cube", "rectangular")),
    ("_concept:barrel", ("圆柱体", "圆柱", "圆桶", "水桶", "筒", "桶", "barrel", "drum", "cylinder", "cylindrical")),
    ("_concept:portal", ("出入口", "门口", "入口", "出口", "大门", "门", "doorway", "door", "portal", "gate", "entrance")),
    ("_concept:corridor", ("走廊", "过道", "通道", "corridor", "hallway", "passage")),
    ("_concept:room", ("设备间", "储藏间", "储藏室", "房间", "屋子", "屋", "房", "室", "间", "room")),
    ("_concept:storage", ("储藏", "storage")),
    ("_concept:electrical", ("设备", "配电", "electrical")),
    ("_concept:staging", ("待命", "staging")),
    ("_concept:firstaid", ("急救", "first", "aid", "kit")),
    ("_concept:oxygen", ("氧气", "oxygen")),
    ("_concept:extinguisher", ("灭火器", "灭火", "extinguisher")),
    ("_concept:hazmat", ("危险品", "危化", "hazmat", "hazardous")),
    ("_concept:victim", ("被困人员", "伤员", "casualty", "victim")),
    ("_concept:fire", ("明火", "起火", "着火", "火源", "火", "fire", "flame")),
    ("_concept:smoke", ("冒烟", "浓烟", "烟雾", "烟", "smoke", "plume")),
    ("_concept:debris", ("障碍物", "碎石", "坍塌", "堵死", "障碍", "debris", "rubble", "block")),
)
_CJK_ALIAS_PAIRS: list[tuple[str, str]] = sorted(
    [
        (term, concept)
        for concept, terms in _CONCEPT_GROUPS
        for term in terms
        if any("\u4e00" <= ch <= "\u9fff" for ch in term)
    ],
    key=lambda pair: len(pair[0]),
    reverse=True,
)
_ASCII_TO_CONCEPT: dict[str, str] = {
    term: concept
    for concept, terms in _CONCEPT_GROUPS
    for term in terms
    if term.isascii()
}


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _optional_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    return numeric if math.isfinite(numeric) else None


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None or parsed.utcoffset() is None
        else parsed.astimezone(timezone.utc)
    )


def _max_timestamp(current: str | None, candidate: str | None) -> str | None:
    if candidate is None:
        return current
    if current is None:
        return candidate
    curr_dt, cand_dt = _parse_iso_timestamp(current), _parse_iso_timestamp(candidate)
    if curr_dt is not None and cand_dt is not None:
        return candidate if cand_dt >= curr_dt else current
    if cand_dt is not None:
        return candidate
    if curr_dt is not None:
        return current
    return candidate if candidate >= current else current


def _normalize_pose_dict(raw: Any, *, name: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{name} must be a pose mapping")
    if raw.get("frame_id", MAP_FRAME_ID) != MAP_FRAME_ID:
        raise ValueError(f"{name}.frame_id must be '{MAP_FRAME_ID}'")
    return {
        "frame_id": MAP_FRAME_ID,
        "x": _require_finite_float(raw.get("x"), f"{name}.x"),
        "y": _require_finite_float(raw.get("y"), f"{name}.y"),
        "yaw": _require_finite_float(raw.get("yaw", 0.0), f"{name}.yaw"),
    }


def _normalize_aliases(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if not isinstance(raw, Sequence) or isinstance(raw, (bytes, bytearray)):
        raise ValueError("aliases must be a sequence of strings")
    return tuple(dict.fromkeys(item.strip() for item in raw if isinstance(item, str) and item.strip()))


def _validate_polygon(raw: Any, *, name: str) -> tuple[tuple[float, float], ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)) or len(raw) < 3:
        raise ValueError(f"{name} must contain at least 3 [x, y] vertices")
    points: list[tuple[float, float]] = []
    for idx, pt in enumerate(raw):
        if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes, bytearray)) or len(pt) != 2:
            raise ValueError(f"{name}[{idx}] must be an [x, y] pair")
        points.append((_require_finite_float(pt[0], f"{name}[{idx}][0]"), _require_finite_float(pt[1], f"{name}[{idx}][1]")))
    area = sum(
        points[i][0] * points[(i + 1) % len(points)][1] - points[(i + 1) % len(points)][0] * points[i][1]
        for i in range(len(points))
    )
    if abs(area) * 0.5 <= 1e-9:
        raise ValueError(f"{name} must have non-zero area")
    return tuple(points)


def _point_on_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float, *, tol: float = 1e-9) -> bool:
    cross = (px - ax) * (by - ay) - (py - ay) * (bx - ax)
    if abs(cross) > tol * max(1.0, abs(bx - ax) + abs(by - ay)):
        return False
    dot = (px - ax) * (bx - ax) + (py - ay) * (by - ay)
    return -tol <= dot <= (bx - ax) ** 2 + (by - ay) ** 2 + tol


def point_in_polygon(x: float, y: float, polygon_xy: Sequence[Sequence[float]] | Sequence[tuple[float, float]]) -> bool:
    """Return True if 2D point (x, y) lies inside or on the boundary of polygon_xy."""
    px, py = _optional_finite_float(x), _optional_finite_float(y)
    if px is None or py is None or not isinstance(polygon_xy, Sequence) or isinstance(polygon_xy, (str, bytes, bytearray)) or len(polygon_xy) < 3:
        return False
    pts: list[tuple[float, float]] = []
    for pt in polygon_xy:
        if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes, bytearray)) or len(pt) != 2:
            return False
        vx, vy = _optional_finite_float(pt[0]), _optional_finite_float(pt[1])
        if vx is None or vy is None:
            return False
        pts.append((vx, vy))

    inside = False
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if _point_on_segment(px, py, x1, y1, x2, y2):
            return True
        if (y1 > py) != (y2 > py) and px <= (x2 - x1) * (py - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _field(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _strip_spatial_modifier(text: str) -> str:
    without_en = _EN_SPATIAL_MODIFIER_SUFFIX_RE.sub("", text).strip()
    without_cn = _CN_SPATIAL_MODIFIER_PREFIX_RE.sub("", without_en).strip()
    return without_cn or without_en or text.strip()


def _has_spatial_clause(text: str) -> bool:
    return bool(_CN_SPATIAL_MODIFIER_PREFIX_RE.search(text) or _EN_SPATIAL_MODIFIER_SUFFIX_RE.search(text))


def _split_bilingual_text(value: Any, out: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    text = value.strip()
    out.append(text)
    if "/" in text:
        out.extend(part.strip() for part in text.split("/") if part.strip())


def _collect_sequence_labels(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        _split_bilingual_text(value, out)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            _split_bilingual_text(item, out)


def _extract_mapping_labels(
    mapping: Mapping[str, Any], *, keys: tuple[str, ...],
    include_spatial_clauses: bool, include_descriptions: bool, out: list[str],
) -> None:
    for key in keys:
        _split_bilingual_text(mapping.get(key), out)
    desc = mapping.get("description")
    if include_descriptions and isinstance(desc, str) and desc.strip():
        _split_bilingual_text(desc.strip() if include_spatial_clauses else _strip_spatial_modifier(desc), out)
    _collect_sequence_labels(mapping.get("aliases"), out)


def collect_entity_labels(
    entity: Any, *, include_spatial_clauses: bool = True, include_descriptions: bool = True,
) -> list[str]:
    """Collect deduplicated canonical names, aliases, and bilingual descriptions."""
    candidates: list[str] = []
    _split_bilingual_text(_field(entity, "canonical_name"), candidates)
    _collect_sequence_labels(_field(entity, "aliases"), candidates)

    properties = _field(entity, "properties")
    if isinstance(properties, Mapping):
        _extract_mapping_labels(
            properties, keys=("model_id", "label", "name"),
            include_spatial_clauses=include_spatial_clauses, include_descriptions=include_descriptions,
            out=candidates,
        )

    raw_attrs = _field(entity, "attributes")
    if isinstance(raw_attrs, Mapping):
        attr_items: Sequence[Any] = (raw_attrs,)
    elif isinstance(raw_attrs, Sequence) and not isinstance(raw_attrs, (str, bytes, bytearray)):
        attr_items = raw_attrs
    else:
        attr_items = ()
    for attr in attr_items:
        if isinstance(attr, Mapping):
            _extract_mapping_labels(
                attr, keys=("label", "name"),
                include_spatial_clauses=include_spatial_clauses, include_descriptions=include_descriptions,
                out=candidates,
            )
    return list(dict.fromkeys(candidates))


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().casefold().replace("_", " ").replace("-", " ").split())


def _strip_location_suffix(text: str) -> str:
    current = text.strip()
    while current:
        for suffix in _LOCATION_SUFFIXES:
            if current.endswith(suffix) and len(current) > len(suffix):
                current = current[: -len(suffix)].strip()
                break
        else:
            break
    return current


def _cjk_core_chars(text: str) -> str:
    return "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff" and ch not in _CJK_FILLER_CHARS)


def _is_ordered_subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def _bilingual_tokens(text: str) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()
    tokens: set[str] = {
        _ASCII_TO_CONCEPT.get(tok, tok)
        for tok in re.findall(r"[a-z0-9]+", norm)
        if tok
    }
    cjk_work = "".join(ch if ("\u4e00" <= ch <= "\u9fff") else " " for ch in norm)
    for phrase in _CJK_FILLER_PHRASES:
        cjk_work = cjk_work.replace(phrase, " ")
    for cjk_term, concept in _CJK_ALIAS_PAIRS:
        if cjk_term in cjk_work:
            tokens.add(concept)
            cjk_work = cjk_work.replace(cjk_term, " ")
    for chunk in cjk_work.split():
        cleaned = "".join(ch for ch in chunk if ch not in _CJK_FILLER_CHARS)
        if cleaned:
            tokens.add(cleaned)
    return tokens


def _score_single_query_label_match(
    query: str,
    labels: Sequence[str],
    *,
    strip_location_suffixes: bool = False,
) -> float:
    q_norm = _normalize_text(query)
    if not q_norm:
        return 0.0
    q_loc = _strip_location_suffix(q_norm) if strip_location_suffixes else q_norm
    q_cjk, q_tokens = _cjk_core_chars(q_loc), _bilingual_tokens(q_loc)
    q_colors = {tok for tok in q_tokens if tok.startswith("_color:")}
    q_dirs = {tok for tok in q_tokens if tok.startswith("_dir:")}
    q_shapes = {tok for tok in q_tokens if tok.startswith("_concept:")}
    best = 0.0

    for label in labels:
        l_norm = _normalize_text(label)
        if not l_norm:
            continue
        if q_norm == l_norm:
            return 1.0
        l_loc = _strip_location_suffix(l_norm) if strip_location_suffixes else l_norm
        if q_loc == l_loc:
            best = max(best, 0.98)
        elif len(q_loc) >= 2 and q_loc in l_loc:
            best = max(best, 0.92)
        elif len(l_loc) >= 2 and l_loc in q_loc:
            best = max(best, 0.88)
        else:
            l_cjk = _cjk_core_chars(l_loc)
            if q_cjk and l_cjk and len(q_cjk) >= 2:
                if q_cjk == l_cjk:
                    best = max(best, 0.90)
                elif _is_ordered_subsequence(q_cjk, l_cjk):
                    best = max(best, 0.86 if q_cjk[-1] == l_cjk[-1] else 0.78)
                    continue
            l_tokens = _bilingual_tokens(l_loc)
            if len(q_loc) >= 2 and q_tokens and q_tokens.issubset(l_tokens):
                best = max(best, 0.82 if len(q_tokens) >= 2 else 0.72)
            elif len(q_loc) >= 2 and q_tokens and len(q_tokens) >= 2:
                l_colors = {tok for tok in l_tokens if tok.startswith("_color:")}
                l_dirs = {tok for tok in l_tokens if tok.startswith("_dir:")}
                overlap = q_tokens & l_tokens
                shared_concepts = {tok for tok in overlap if tok.startswith("_concept:")}
                if (
                    q_colors.issubset(l_colors)
                    and shared_concepts
                    and len(overlap) >= 2
                    and (not q_shapes or bool(shared_concepts & q_shapes))
                ):
                    if q_dirs.issubset(l_dirs):
                        best = max(best, 0.68)
                    elif not l_dirs and not strip_location_suffixes:
                        # Entities often omit map directions carried by zone-qualified LLM descriptions.
                        best = max(best, 0.64)
    return best


def _score_label_match(query: str, labels: Sequence[str], *, strip_location_suffixes: bool = False) -> float:
    best = _score_single_query_label_match(
        query,
        labels,
        strip_location_suffixes=strip_location_suffixes,
    )
    stripped_parens = " ".join(_PAREN_NOTE_RE.sub(" ", query).split()).strip(" ，,。；;")
    if stripped_parens and stripped_parens != query.strip():
        best = max(
            best,
            _score_single_query_label_match(
                stripped_parens,
                labels,
                strip_location_suffixes=strip_location_suffixes,
            )
            * 0.95,
        )
    return best


_CANDIDATE_COLOCATION_RADIUS_M = 0.45
_MAX_RELATIVE_ANCHOR_DISTANCE_M = 5.0


def _top_tied_matches(scored: Sequence[tuple[float, _T]], *, tol: float = 1e-6) -> list[_T]:
    if not scored:
        return []
    top_score = max(score for score, _ in scored)
    return [item for score, item in scored if score >= top_score - tol]


def _colocated_base_name(name: str) -> str:
    norm = name.strip().lower()
    stripped = _CN_CAMERA_VIEWPOINT_PREFIX_RE.sub("", norm).strip()
    return stripped or norm


def _are_colocated_candidate_pair(
    left: _SyncedEntityRecord,
    right: _SyncedEntityRecord,
    *,
    radius_m: float = _CANDIDATE_COLOCATION_RADIUS_M,
) -> bool:
    left_norm = left.canonical_name.strip().lower()
    right_norm = right.canonical_name.strip().lower()
    same_name = left_norm == right_norm
    same_base_name = same_name or (_colocated_base_name(left_norm) == _colocated_base_name(right_norm))
    kinds_compatible = left.entity_kind == right.entity_kind or (
        same_base_name
        and "unknown" in {left.entity_kind, right.entity_kind}
        and "room_or_zone" not in {left.entity_kind, right.entity_kind}
    )
    if not (
        left.entity_status == "candidate"
        and right.entity_status == "candidate"
        and left.x is not None
        and left.y is not None
        and right.x is not None
        and right.y is not None
        and kinds_compatible
        and left.zone_id == right.zone_id
    ):
        return False
    dist = math.hypot(left.x - right.x, left.y - right.y)
    if not same_name:
        if left.zone_id is None or dist > float(radius_m):
            return False
        left_colors = {tok for tok in _bilingual_tokens(left.canonical_name) if tok.startswith("_color:")}
        right_colors = {tok for tok in _bilingual_tokens(right.canonical_name) if tok.startswith("_color:")}
        if left_colors and right_colors and not (left_colors & right_colors):
            return False
        return True
    # Require a resolved zone_id for uncertainty-expanded collapse; keep unzoned exterior strict.
    if left.zone_id is None:
        return dist <= float(radius_m)
    low_unc = min(float(left.uncertainty_radius_m), float(right.uncertainty_radius_m))
    high_unc = max(float(left.uncertainty_radius_m), float(right.uncertainty_radius_m))
    effective_radius = max(float(radius_m), min(1.8, 0.75 * (low_unc + high_unc)))
    if low_unc <= 0.30 and high_unc >= 0.60:
        return dist <= min(3.0, max(effective_radius, 3.0 * high_unc))
    return dist <= effective_radius


def _collapse_colocated_candidate_matches(
    records: Sequence[_SyncedEntityRecord],
    *,
    radius_m: float = _CANDIDATE_COLOCATION_RADIUS_M,
) -> list[_SyncedEntityRecord]:
    """Collapse co-located or co-zonal smeared 'candidate' sightings without transitive chaining.

    Sharpest (lowest uncertainty_radius_m, newest last_seen_at) candidates act as cluster
    representatives first so one blurry detection never bridges two distinct sharp entities.
    """
    if len(records) <= 1:
        return list(records)

    def _rep_key(rec: _SyncedEntityRecord) -> tuple[int, float, float, str]:
        dt = _parse_iso_timestamp(rec.last_seen_at)
        ts_val = dt.timestamp() if dt is not None else float("-inf")
        return (
            0 if rec.entity_kind != "unknown" else 1,
            round(float(rec.uncertainty_radius_m), 2),
            -ts_val,
            rec.entity_id,
        )

    candidate_indices = sorted(
        (
            idx
            for idx, rec in enumerate(records)
            if rec.entity_status == "candidate" and rec.x is not None and rec.y is not None
        ),
        key=lambda idx: _rep_key(records[idx]),
    )
    consumed: set[int] = set()
    reps_by_idx: dict[int, _SyncedEntityRecord] = {}
    for rep_idx in candidate_indices:
        if rep_idx in consumed:
            continue
        rep = records[rep_idx]
        consumed.add(rep_idx)
        reps_by_idx[rep_idx] = rep
        for cand_idx in candidate_indices:
            if cand_idx in consumed:
                continue
            if _are_colocated_candidate_pair(rep, records[cand_idx], radius_m=radius_m):
                consumed.add(cand_idx)

    collapsed: list[_SyncedEntityRecord] = []
    for idx, rec in enumerate(records):
        if idx in reps_by_idx:
            collapsed.append(reps_by_idx[idx])
        elif idx not in consumed:
            collapsed.append(rec)
    return collapsed


def _unit_sightline(src_xy: tuple[float, float] | None, dst_xy: tuple[float, float]) -> tuple[float, float]:
    if src_xy is not None:
        dx, dy = dst_xy[0] - src_xy[0], dst_xy[1] - src_xy[1]
        dist = math.hypot(dx, dy)
        if dist > 1e-6:
            return dx / dist, dy / dist
    return 1.0, 0.0


def _mapping_flag_blocked(mapping: Mapping[str, Any]) -> bool | None:
    for key in ("blocked", "interaction_blocked"):
        if key in mapping:
            raw = mapping[key]
            return (raw.get("value") if isinstance(raw, Mapping) else raw) is True
    if "passage_open" in mapping:
        raw = mapping["passage_open"]
        return (raw.get("value") if isinstance(raw, Mapping) else raw) is False
    return None


def _is_entity_blocked(entity: Any) -> bool:
    properties = _field(entity, "properties")
    if isinstance(properties, Mapping) and _mapping_flag_blocked(properties) is True:
        return True
    raw_attrs = _field(entity, "attributes")
    if isinstance(raw_attrs, Mapping):
        return _mapping_flag_blocked(raw_attrs) is True
    if isinstance(raw_attrs, Sequence) and not isinstance(raw_attrs, (str, bytes, bytearray)):
        for attr in reversed(raw_attrs):
            if isinstance(attr, Mapping) and (flagged := _mapping_flag_blocked(attr)) is not None:
                return flagged
    return False


def _extract_blocked_portal_id(entity: Any) -> str | None:
    properties = _field(entity, "properties")
    if isinstance(properties, Mapping) and isinstance(pid := properties.get("portal_id"), str) and pid.strip():
        return pid.strip()
    return None


@dataclass
class SemanticZoneSpec:
    """One named 2D map polygon zone with dynamic hazard state."""

    zone_id: str
    canonical_name: str
    aliases: tuple[str, ...] = ()
    zone_kind: str = "room"
    polygon_xy: tuple[tuple[float, float], ...] = ()
    entry_standoff_pose: dict[str, Any] | None = None
    frame_id: str = MAP_FRAME_ID
    hazard_level: str = "none"
    hazard_entity_ids: tuple[str, ...] = ()
    last_updated_at: str | None = None

    def __post_init__(self) -> None:
        self.zone_id = _require_non_empty_str(self.zone_id, "zone_id")
        self.canonical_name = _require_non_empty_str(self.canonical_name, "canonical_name")
        self.zone_kind = _require_non_empty_str(self.zone_kind, "zone_kind")
        if self.frame_id != MAP_FRAME_ID:
            raise ValueError(f"zone {self.zone_id} frame_id must be '{MAP_FRAME_ID}'")
        self.aliases = _normalize_aliases(self.aliases)
        self.polygon_xy = _validate_polygon(self.polygon_xy, name=f"zone[{self.zone_id}].polygon_xy")
        if self.entry_standoff_pose is not None:
            self.entry_standoff_pose = _normalize_pose_dict(self.entry_standoff_pose, name=f"zone[{self.zone_id}].entry_standoff_pose")
        if self.hazard_level not in VALID_HAZARD_LEVELS:
            raise ValueError(f"Invalid hazard_level: {self.hazard_level}")

    def searchable_labels(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.zone_id, self.canonical_name, *self.aliases)))

    def contains_point(self, x: float, y: float) -> bool:
        return point_in_polygon(x, y, self.polygon_xy)


@dataclass
class SemanticPortalSpec:
    """One doorway or passage edge connecting two semantic zones."""

    portal_id: str
    zone_a: str
    zone_b: str
    aliases: tuple[str, ...] = ()
    center_xy: tuple[float, float] = (0.0, 0.0)
    clearance_radius_m: float = 0.55
    outside_standoff_poses: dict[str, dict[str, Any]] = field(default_factory=dict)
    inside_standoff_poses: dict[str, dict[str, Any]] = field(default_factory=dict)
    frame_id: str = MAP_FRAME_ID
    status: str = "open"
    blocking_entity_ids: tuple[str, ...] = ()
    last_updated_at: str | None = None

    def __post_init__(self) -> None:
        self.portal_id = _require_non_empty_str(self.portal_id, "portal_id")
        self.zone_a = _require_non_empty_str(self.zone_a, "zone_a")
        self.zone_b = _require_non_empty_str(self.zone_b, "zone_b")
        if self.zone_a == self.zone_b:
            raise ValueError(f"portal {self.portal_id} must connect two distinct zones")
        if self.frame_id != MAP_FRAME_ID:
            raise ValueError(f"portal {self.portal_id} frame_id must be '{MAP_FRAME_ID}'")
        self.aliases = _normalize_aliases(self.aliases)
        if not isinstance(self.center_xy, Sequence) or isinstance(self.center_xy, (str, bytes, bytearray)) or len(self.center_xy) != 2:
            raise ValueError(f"portal {self.portal_id}.center_xy must be [x, y]")
        self.center_xy = (
            _require_finite_float(self.center_xy[0], f"portal[{self.portal_id}].center_xy[0]"),
            _require_finite_float(self.center_xy[1], f"portal[{self.portal_id}].center_xy[1]"),
        )
        self.clearance_radius_m = _require_finite_float(self.clearance_radius_m, f"portal[{self.portal_id}].clearance_radius_m")
        if self.clearance_radius_m <= 0.0:
            raise ValueError("clearance_radius_m must be positive")
        self.outside_standoff_poses = {
            _require_non_empty_str(z, "outside_standoff_poses key"): _normalize_pose_dict(pose, name=f"portal[{self.portal_id}].outside_standoff_poses[{z}]")
            for z, pose in dict(self.outside_standoff_poses).items()
        }
        self.inside_standoff_poses = {
            _require_non_empty_str(z, "inside_standoff_poses key"): _normalize_pose_dict(pose, name=f"portal[{self.portal_id}].inside_standoff_poses[{z}]")
            for z, pose in dict(self.inside_standoff_poses).items()
        }
        if self.status not in VALID_PORTAL_STATUSES:
            raise ValueError(f"Invalid portal status: {self.status}")

    def searchable_labels(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((self.portal_id, *self.aliases)))

    def connects(self, zone_id: str) -> str | None:
        return self.zone_b if zone_id == self.zone_a else (self.zone_a if zone_id == self.zone_b else None)

    def within_clearance(self, x: float, y: float, *, uncertainty_m: float = 0.0) -> bool:
        return math.hypot(x - self.center_xy[0], y - self.center_xy[1]) <= self.clearance_radius_m + uncertainty_m


@dataclass(frozen=True)
class SemanticZoneMap:
    """Validated host-scoped 2D semantic zone and portal topology map."""

    world_scope: WorldMemoryScope
    zones: tuple[SemanticZoneSpec, ...]
    portals: tuple[SemanticPortalSpec, ...]
    frame_id: str = MAP_FRAME_ID

    def __post_init__(self) -> None:
        if not isinstance(self.world_scope, WorldMemoryScope):
            raise ValueError("world_scope must be a WorldMemoryScope instance")
        if self.world_scope.frame_id != MAP_FRAME_ID or self.frame_id != MAP_FRAME_ID:
            raise ValueError(f"SemanticZoneMap only supports frame_id='{MAP_FRAME_ID}'")
        if not self.zones:
            raise ValueError("SemanticZoneMap requires at least one zone")
        zone_ids = [z.zone_id for z in self.zones]
        if len(set(zone_ids)) != len(zone_ids):
            raise ValueError("Duplicate zone_id in SemanticZoneMap")
        known_zones = set(zone_ids)
        portal_ids = [p.portal_id for p in self.portals]
        if len(set(portal_ids)) != len(portal_ids):
            raise ValueError("Duplicate portal_id in SemanticZoneMap")
        for portal in self.portals:
            if portal.zone_a not in known_zones or portal.zone_b not in known_zones:
                raise ValueError(f"Portal {portal.portal_id} references unknown zone")
            for pose_map in (portal.outside_standoff_poses, portal.inside_standoff_poses):
                if any(z_key not in {portal.zone_a, portal.zone_b} for z_key in pose_map):
                    raise ValueError(f"Portal {portal.portal_id} standoff zone must match endpoints")


@dataclass(frozen=True)
class _SyncedEntityRecord:
    entity_id: str
    canonical_name: str
    entity_kind: str
    entity_status: str
    active: bool
    blocked: bool
    x: float | None
    y: float | None
    uncertainty_radius_m: float
    zone_id: str | None
    zone_name: str | None
    zone_aliases: tuple[str, ...]
    labels: tuple[str, ...]
    self_labels: tuple[str, ...]
    names: tuple[str, ...]
    last_seen_at: str | None


class SemanticZoneGraph:
    """Hybrid 2D zone polygon + portal topology graph for grounded spatial lookup."""

    def __init__(self, zone_map: SemanticZoneMap) -> None:
        self._zone_map = zone_map
        self._zones_by_id: dict[str, SemanticZoneSpec] = {z.zone_id: z for z in zone_map.zones}
        self._portals_by_id: dict[str, SemanticPortalSpec] = {p.portal_id: p for p in zone_map.portals}
        self._entities: list[_SyncedEntityRecord] = []
        self._last_synced_at: str | None = None

    @property
    def zone_map(self) -> SemanticZoneMap:
        return self._zone_map

    @property
    def world_scope(self) -> WorldMemoryScope:
        return self._zone_map.world_scope

    def zone(self, zone_id: str) -> SemanticZoneSpec:
        return self._zones_by_id[zone_id]

    def portal(self, portal_id: str) -> SemanticPortalSpec:
        return self._portals_by_id[portal_id]

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any], *, world_scope: WorldMemoryScope | None = None) -> SemanticZoneGraph:
        """Build a validated SemanticZoneGraph from a JSON-like zone/portal mapping."""
        if not isinstance(payload, Mapping):
            raise ValueError("SemanticZoneGraph payload must be a mapping")
        if payload.get("frame_id", MAP_FRAME_ID) != MAP_FRAME_ID:
            raise ValueError(f"SemanticZoneGraph only supports frame_id='{MAP_FRAME_ID}'")

        raw_scope = payload.get("world_scope")
        payload_scope = raw_scope if isinstance(raw_scope, WorldMemoryScope) else (
            WorldMemoryScope.from_dict(raw_scope) if raw_scope is not None else None
        )
        if world_scope is None:
            if payload_scope is None:
                raise ValueError("world_scope is required")
            resolved_scope = payload_scope
        else:
            if not isinstance(world_scope, WorldMemoryScope):
                raise ValueError("world_scope must be a WorldMemoryScope instance")
            if payload_scope is not None and payload_scope != world_scope:
                raise ValueError("payload world_scope does not match provided world_scope")
            resolved_scope = world_scope

        raw_zones = payload.get("zones")
        if not isinstance(raw_zones, Sequence) or isinstance(raw_zones, (str, bytes, bytearray)) or not raw_zones:
            raise ValueError("payload.zones must be a non-empty sequence")
        zones = tuple(item if isinstance(item, SemanticZoneSpec) else cls._parse_zone_spec(item, idx) for idx, item in enumerate(raw_zones))

        raw_portals = () if payload.get("portals") is None else payload.get("portals")
        if not isinstance(raw_portals, Sequence) or isinstance(raw_portals, (str, bytes, bytearray)):
            raise ValueError("payload.portals must be a sequence")
        portals = tuple(item if isinstance(item, SemanticPortalSpec) else cls._parse_portal_spec(item, idx) for idx, item in enumerate(raw_portals))
        return cls(SemanticZoneMap(world_scope=resolved_scope, zones=zones, portals=portals))

    @staticmethod
    def _parse_zone_spec(item: Any, idx: int) -> SemanticZoneSpec:
        if not isinstance(item, Mapping):
            raise ValueError(f"zones[{idx}] must be a mapping")
        return SemanticZoneSpec(
            zone_id=item.get("zone_id"),  # type: ignore[arg-type]
            canonical_name=item.get("canonical_name"),  # type: ignore[arg-type]
            aliases=item.get("aliases", ()),
            zone_kind=item.get("zone_kind", "room"),
            polygon_xy=item.get("polygon_xy", ()),
            entry_standoff_pose=item.get("entry_standoff_pose"),
            frame_id=item.get("frame_id", MAP_FRAME_ID),
        )

    @staticmethod
    def _parse_portal_spec(item: Any, idx: int) -> SemanticPortalSpec:
        if not isinstance(item, Mapping):
            raise ValueError(f"portals[{idx}] must be a mapping")
        return SemanticPortalSpec(
            portal_id=item.get("portal_id"),  # type: ignore[arg-type]
            zone_a=item.get("zone_a"),  # type: ignore[arg-type]
            zone_b=item.get("zone_b"),  # type: ignore[arg-type]
            aliases=item.get("aliases", ()),
            center_xy=item.get("center_xy", (0.0, 0.0)),
            clearance_radius_m=item.get("clearance_radius_m", 0.55),
            outside_standoff_poses=item.get("outside_standoff_poses", {}),
            inside_standoff_poses=item.get("inside_standoff_poses", {}),
            frame_id=item.get("frame_id", MAP_FRAME_ID),
        )

    def find_zone_for_pose(self, x: float, y: float) -> SemanticZoneSpec | None:
        """Return the first zone polygon containing 2D map coordinates (x, y), or None."""
        px, py = _require_finite_float(x, "x"), _require_finite_float(y, "y")
        return next((z for z in self._zone_map.zones if z.contains_point(px, py)), None)

    def sync_entities(self, entities: Sequence[Any]) -> list[dict[str, Any]]:
        """Resync dynamic zone hazards, portal blockages, and entity bindings."""
        for zone in self._zone_map.zones:
            zone.hazard_level, zone.hazard_entity_ids, zone.last_updated_at = "none", (), None
        for portal in self._zone_map.portals:
            portal.status, portal.blocking_entity_ids, portal.last_updated_at = "open", (), None

        self._entities = []
        latest_ts: str | None = None
        bindings: list[dict[str, Any]] = []

        for entity in entities:
            ent_scope = _field(entity, "world_scope")
            if ent_scope is not None:
                parsed = ent_scope if isinstance(ent_scope, WorldMemoryScope) else WorldMemoryScope.from_dict(ent_scope)
                if parsed != self.world_scope:
                    continue

            entity_id = _require_non_empty_str(_field(entity, "entity_id"), "entity_id")
            canonical_name = str(_field(entity, "canonical_name") or entity_id).strip()
            entity_kind = str(_field(entity, "entity_kind") or "unknown").strip()
            entity_status = str(_field(entity, "status") or "active").strip()
            raw_ts = _field(entity, "last_seen_at")
            last_seen_at = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None
            latest_ts = _max_timestamp(latest_ts, last_seen_at)

            is_active = entity_status not in INACTIVE_ENTITY_STATUSES
            is_blocked = _is_entity_blocked(entity)
            x, y, uncertainty_m = self._extract_map_pose(_field(entity, "current_pose"))
            zone = self.find_zone_for_pose(x, y) if x is not None and y is not None else None
            labels = tuple(collect_entity_labels(entity, include_spatial_clauses=True))
            self_labels = tuple(collect_entity_labels(entity, include_spatial_clauses=False))
            blocked_portals = (
                self._apply_dynamic_topology_updates(
                    entity=entity, entity_id=entity_id, entity_kind=entity_kind,
                    is_blocked=is_blocked, x=x, y=y, uncertainty_m=uncertainty_m,
                    zone=zone, last_seen_at=last_seen_at,
                )
                if is_active else []
            )
            record = _SyncedEntityRecord(
                entity_id=entity_id, canonical_name=canonical_name, entity_kind=entity_kind,
                entity_status=entity_status, active=is_active, blocked=is_blocked,
                x=x, y=y, uncertainty_radius_m=uncertainty_m,
                zone_id=zone.zone_id if zone else None,
                zone_name=zone.canonical_name if zone else None,
                zone_aliases=zone.aliases if zone else (),
                labels=labels, self_labels=self_labels,
                names=tuple(collect_entity_labels(entity, include_descriptions=False)),
                last_seen_at=last_seen_at,
            )
            self._entities.append(record)
            bindings.append({
                "entity_id": entity_id, "canonical_name": canonical_name, "entity_kind": entity_kind,
                "entity_status": entity_status, "active": is_active, "blocked": is_blocked,
                "zone_id": record.zone_id, "zone_name": record.zone_name,
                "zone_aliases": list(record.zone_aliases), "portal_ids_blocked": blocked_portals,
                "pose": {"frame_id": MAP_FRAME_ID, "x": x, "y": y} if x is not None and y is not None else None,
                "labels": list(labels), "last_seen_at": last_seen_at,
            })

        self._last_synced_at = latest_ts
        return bindings

    def _extract_map_pose(self, pose: Any) -> tuple[float | None, float | None, float]:
        if pose is None or _field(pose, "frame_id") != MAP_FRAME_ID:
            return None, None, 0.0
        px, py = _optional_finite_float(_field(pose, "x")), _optional_finite_float(_field(pose, "y"))
        if px is None or py is None:
            return None, None, 0.0
        unc = _optional_finite_float(_field(pose, "uncertainty_radius_m"))
        return px, py, max(0.0, unc if unc is not None else 0.0)

    def _apply_dynamic_topology_updates(
        self, *, entity: Any, entity_id: str, entity_kind: str, is_blocked: bool,
        x: float | None, y: float | None, uncertainty_m: float,
        zone: SemanticZoneSpec | None, last_seen_at: str | None,
    ) -> list[str]:
        blocked_portals: list[str] = []
        explicit_portal_id = _extract_blocked_portal_id(entity) if is_blocked else None
        for portal in self._zone_map.portals:
            in_clearance = x is not None and y is not None and portal.within_clearance(x, y, uncertainty_m=uncertainty_m)
            if (
                explicit_portal_id == portal.portal_id
                or (is_blocked and entity_kind in {"exit", "obstacle"} and (entity_id == portal.portal_id or in_clearance))
                or (entity_kind == "obstacle" and in_clearance)
            ):
                portal.status = "blocked"
                portal.blocking_entity_ids = tuple(dict.fromkeys((*portal.blocking_entity_ids, entity_id)))
                portal.last_updated_at = _max_timestamp(portal.last_updated_at, last_seen_at)
                blocked_portals.append(portal.portal_id)

        if zone is not None and entity_kind in {"fire_source", "smoke_source"}:
            new_level = "fire" if entity_kind == "fire_source" else "smoke"
            if HAZARD_PRIORITY[new_level] > HAZARD_PRIORITY[zone.hazard_level]:
                zone.hazard_level = new_level
            zone.hazard_entity_ids = tuple(dict.fromkeys((*zone.hazard_entity_ids, entity_id)))
            zone.last_updated_at = _max_timestamp(zone.last_updated_at, last_seen_at)
        return blocked_portals

    def find_shortest_safe_path(self, start_zone_id: str, goal_zone_id: str, *, avoid_fire: bool = True) -> list[str]:
        """Return shortest sequence of open portal_ids connecting start to goal zone."""
        if start_zone_id not in self._zones_by_id:
            raise ValueError(f"Unknown start_zone_id: {start_zone_id}")
        if goal_zone_id not in self._zones_by_id:
            raise ValueError(f"Unknown goal_zone_id: {goal_zone_id}")
        if avoid_fire and (self._zones_by_id[start_zone_id].hazard_level == "fire" or self._zones_by_id[goal_zone_id].hazard_level == "fire"):
            return []
        if start_zone_id == goal_zone_id:
            return []

        visited: set[str] = {start_zone_id}
        queue: deque[tuple[str, list[str]]] = deque([(start_zone_id, [])])
        while queue:
            current_zone_id, path = queue.popleft()
            for portal in self._zone_map.portals:
                if portal.status == "blocked":
                    continue
                neighbor_id = portal.connects(current_zone_id)
                if neighbor_id is None or neighbor_id in visited:
                    continue
                if avoid_fire and self._zones_by_id[neighbor_id].hazard_level == "fire":
                    continue
                next_path = [*path, portal.portal_id]
                if neighbor_id == goal_zone_id:
                    return next_path
                visited.add(neighbor_id)
                queue.append((neighbor_id, next_path))
        return []

    def resolve_spatial_target(
        self,
        *,
        portal_query: str | None = None,
        zone_query: str | None = None,
        anchor_name: str | None = None,
        relative_relation: str | None = None,
        target_description: str | None = None,
        include_zone: str | Sequence[str] | None = None,
        exclude_zone: str | Sequence[str] | None = None,
        robot_pose: tuple[float, float] | tuple[float, float, float] | Mapping[str, Any] | None = None,
        require_lateral_view: bool = False,
        include_stale: bool = False,
        entity_kind: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a colloquial portal, zone, relative-anchor, or entity reference."""
        parsed_robot = self._parse_robot_pose(robot_pose)
        include_ids, exclude_ids = self._resolve_zone_filter(include_zone), self._resolve_zone_filter(exclude_zone)

        if portal_query and portal_query.strip():
            return self._resolve_portal_target(
                portal_query=portal_query.strip(), relative_relation=relative_relation or "outside_entry",
                include_zone_ids=include_ids, exclude_zone_ids=exclude_ids, robot_xy=parsed_robot,
            )
        if anchor_name and anchor_name.strip():
            return self._resolve_relative_anchor_target(
                anchor_name=anchor_name.strip(), relative_relation=relative_relation or "behind",
                target_description=target_description.strip() if target_description else None,
                include_zone_ids=include_ids, exclude_zone_ids=exclude_ids, robot_xy=parsed_robot,
                require_lateral_view=require_lateral_view, include_stale=include_stale, entity_kind=entity_kind,
            )
        if target_description and target_description.strip():
            scoped_include = include_ids
            if zone_query and zone_query.strip():
                zone_ids = self._resolve_zone_filter(zone_query.strip()) or set()
                scoped_include = (
                    (include_ids & zone_ids) if include_ids is not None else zone_ids
                )
            entity_res = self._resolve_entity_description_target(
                target_description=target_description.strip(),
                include_zone_ids=scoped_include,
                exclude_zone_ids=exclude_ids,
                robot_xy=parsed_robot,
                require_lateral_view=require_lateral_view,
                include_stale=include_stale,
                entity_kind=entity_kind,
            )
            if not entity_res["abstained"] or entity_res.get("abstention_reason") != "target_not_found":
                return entity_res
            if zone_query and zone_query.strip():
                fallback_res = self._resolve_zone_target(
                    zone_query=zone_query.strip(),
                    include_zone_ids=include_ids,
                    exclude_zone_ids=exclude_ids,
                )
                if not fallback_res["abstained"]:
                    fallback_res["resolution_fallback"] = "zone_entry_standoff"
                    if "observed_entities_in_zone" in entity_res:
                        fallback_res["observed_entities_in_zone"] = entity_res["observed_entities_in_zone"]
                return fallback_res
            return entity_res
        if zone_query and zone_query.strip():
            return self._resolve_zone_target(
                zone_query=zone_query.strip(), include_zone_ids=include_ids, exclude_zone_ids=exclude_ids,
            )
        return self._base_result(abstained=True, abstention_reason="missing_spatial_query")

    def _base_result(
        self, *, abstained: bool, abstention_reason: str | None = None, ambiguous: bool = False,
        candidates_summary: list[dict[str, Any]] | None = None, **extra: Any,
    ) -> dict[str, Any]:
        return {
            "abstained": abstained, "abstention_reason": abstention_reason,
            "ambiguous": ambiguous, "candidates_summary": candidates_summary or [],
            "frame_id": MAP_FRAME_ID, "world_scope": self.world_scope.to_dict(),
            "advisory_only": True, "requires_current_state_revalidation": True, **extra,
        }

    def _parse_robot_pose(self, robot_pose: tuple[float, float] | tuple[float, float, float] | Mapping[str, Any] | None) -> tuple[float, float] | None:
        if robot_pose is None:
            return None
        if isinstance(robot_pose, Mapping):
            if robot_pose.get("frame_id", MAP_FRAME_ID) != MAP_FRAME_ID:
                raise ValueError(f"robot_pose frame_id must be '{MAP_FRAME_ID}'")
            return _require_finite_float(robot_pose.get("x"), "robot_pose.x"), _require_finite_float(robot_pose.get("y"), "robot_pose.y")
        if isinstance(robot_pose, Sequence) and not isinstance(robot_pose, (str, bytes, bytearray)) and len(robot_pose) in {2, 3}:
            return _require_finite_float(robot_pose[0], "robot_pose[0]"), _require_finite_float(robot_pose[1], "robot_pose[1]")
        raise ValueError("robot_pose must be a (x, y[, yaw]) tuple or mapping")

    def _resolve_zone_filter(self, spec: str | Sequence[str] | None) -> set[str] | None:
        if spec is None:
            return None
        if isinstance(spec, str):
            queries = [spec.strip()] if spec.strip() else []
        elif isinstance(spec, Sequence) and not isinstance(spec, (bytes, bytearray)):
            queries = [item.strip() for item in spec if isinstance(item, str) and item.strip()]
        else:
            raise ValueError("zone filter must be a string or sequence of strings")
        if not queries:
            return None
        matched: set[str] = set()
        for q in queries:
            scored = [
                (score, z.zone_id) for z in self._zone_map.zones
                if (score := _score_label_match(q, z.searchable_labels(), strip_location_suffixes=True)) > 0.0
            ]
            matched.update(_top_tied_matches(scored))
        return matched

    def _is_pose_safe(self, x: float, y: float, *, check_all_entities: bool = False) -> bool:
        zone = self.find_zone_for_pose(x, y)
        if zone is None or zone.hazard_level == "fire":
            return False
        return not any(
            ent.active and ent.x is not None and ent.y is not None
            and (check_all_entities or ent.entity_kind in {"obstacle", "fire_source"})
            and math.hypot(x - ent.x, y - ent.y) < MIN_STANDOFF_CLEARANCE_M
            for ent in self._entities
        )

    @staticmethod
    def _decorate_standoff(pose: Mapping[str, Any], *, source: str | None = None) -> dict[str, Any]:
        result = {**pose, "frame_id": MAP_FRAME_ID, "advisory_only": True, "requires_current_state_revalidation": True}
        if source is not None:
            result["source"] = source
        return result

    def _pick_portal_standoff(
        self, portal: SemanticPortalSpec, *, relation: str,
        preferred_zone_ids: set[str] | None = None, excluded_zone_ids: set[str] | None = None,
        robot_xy: tuple[float, float] | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        if relation not in {"outside_entry", "inside_entry"}:
            raise ValueError(f"Unsupported portal relative_relation: {relation}")
        raw_map = portal.outside_standoff_poses if relation == "outside_entry" else portal.inside_standoff_poses
        pose_map = {z: p for z, p in raw_map.items() if excluded_zone_ids is None or z not in excluded_zone_ids}
        if not pose_map:
            return None, None

        chosen_zone_id: str | None = None
        if robot_xy is not None and (rz := self.find_zone_for_pose(robot_xy[0], robot_xy[1])) is not None and rz.zone_id in pose_map:
            chosen_zone_id = rz.zone_id
        if chosen_zone_id is None and preferred_zone_ids:
            chosen_zone_id = next((z for z in pose_map if z in preferred_zone_ids), None)
        if chosen_zone_id is None and relation == "outside_entry":
            chosen_zone_id = next(
                (z for z in pose_map if (zone := self._zones_by_id.get(z)) is not None and (zone.zone_kind == "corridor" or z.startswith("corridor_"))),
                None,
            )
        chosen_zone_id = chosen_zone_id or next(iter(pose_map))
        return chosen_zone_id, self._decorate_standoff(pose_map[chosen_zone_id])

    def _resolve_portal_target(
        self, *, portal_query: str, relative_relation: str,
        include_zone_ids: set[str] | None, exclude_zone_ids: set[str] | None, robot_xy: tuple[float, float] | None,
    ) -> dict[str, Any]:
        scored = [
            (score, p) for p in self._zone_map.portals
            if (include_zone_ids is None or bool({p.zone_a, p.zone_b} & include_zone_ids))
            and (exclude_zone_ids is None or (p.zone_a not in exclude_zone_ids and p.zone_b not in exclude_zone_ids))
            and (score := _score_label_match(portal_query, p.searchable_labels(), strip_location_suffixes=True)) > 0.0
        ]
        top_portals = _top_tied_matches(scored)
        if not top_portals:
            return self._base_result(abstained=True, abstention_reason="portal_not_found", portal_query=portal_query)
        if len(top_portals) > 1:
            return self._base_result(
                abstained=True, abstention_reason="ambiguous_portal_query", ambiguous=True,
                candidates_summary=[{"portal_id": p.portal_id, "aliases": list(p.aliases), "zone_a": p.zone_a, "zone_b": p.zone_b, "portal_status": p.status} for p in top_portals],
            )

        portal = top_portals[0]
        approach_zone_id, standoff_pose = self._pick_portal_standoff(
            portal, relation=relative_relation, preferred_zone_ids=include_zone_ids,
            excluded_zone_ids=exclude_zone_ids, robot_xy=robot_xy,
        )
        target_zone_id = (portal.connects(approach_zone_id) if approach_zone_id else None) or portal.zone_b
        if portal.status == "blocked":
            return self._blocked_portal_response(
                portal=portal, relative_relation=relative_relation, approach_zone_id=approach_zone_id,
                target_zone_id=target_zone_id, exclude_zone_ids=exclude_zone_ids, robot_xy=robot_xy,
            )
        if standoff_pose is not None:
            pose_zone = self.find_zone_for_pose(standoff_pose["x"], standoff_pose["y"])
            if pose_zone is not None and pose_zone.hazard_level == "fire":
                return self._base_result(
                    abstained=True, abstention_reason="zone_has_active_fire", portal_id=portal.portal_id,
                    portal_status=portal.status, zone_id=pose_zone.zone_id, hazard_level="fire", standoff_pose=None,
                )
            if not self._is_pose_safe(standoff_pose["x"], standoff_pose["y"]):
                return self._base_result(
                    abstained=True, abstention_reason="no_safe_standoff_pose", portal_id=portal.portal_id,
                    portal_status=portal.status, zone_id=approach_zone_id, standoff_pose=None,
                )
        return self._base_result(
            abstained=standoff_pose is None, abstention_reason=None if standoff_pose is not None else "no_safe_standoff_pose",
            portal_id=portal.portal_id, portal_status=portal.status, zone_id=approach_zone_id,
            target_zone_id=target_zone_id, standoff_pose=standoff_pose, alternate_entry=None,
        )

    def _blocked_portal_response(
        self, *, portal: SemanticPortalSpec, relative_relation: str,
        approach_zone_id: str | None, target_zone_id: str | None,
        exclude_zone_ids: set[str] | None, robot_xy: tuple[float, float] | None,
    ) -> dict[str, Any]:
        alternate_entry: dict[str, Any] | None = None
        fire_blocked = False
        if approach_zone_id is not None and target_zone_id is not None:
            src_zone, dst_zone = (target_zone_id, approach_zone_id) if relative_relation == "inside_entry" else (approach_zone_id, target_zone_id)
            fire_blocked = self._zones_by_id[src_zone].hazard_level == "fire" or self._zones_by_id[dst_zone].hazard_level == "fire"
            safe_path = self.find_shortest_safe_path(src_zone, dst_zone, avoid_fire=True)
            if safe_path:
                alt_portal = self._portals_by_id[safe_path[-1] if relative_relation == "inside_entry" else safe_path[0]]
                alt_zone_id, alt_pose = self._pick_portal_standoff(
                    alt_portal, relation=relative_relation, preferred_zone_ids={approach_zone_id},
                    excluded_zone_ids=exclude_zone_ids, robot_xy=robot_xy,
                )
                if alt_pose is not None:
                    alt_zone = self.find_zone_for_pose(alt_pose["x"], alt_pose["y"])
                    if alt_zone is not None and alt_zone.hazard_level == "fire":
                        fire_blocked = True
                    elif self._is_pose_safe(alt_pose["x"], alt_pose["y"]):
                        alternate_entry = {
                            "portal_id": alt_portal.portal_id, "portal_status": alt_portal.status,
                            "aliases": list(alt_portal.aliases), "zone_a": alt_portal.zone_a,
                            "zone_b": alt_portal.zone_b, "zone_id": alt_zone_id,
                            "path_portal_ids": safe_path, "standoff_pose": alt_pose,
                        }
        reason = "portal_blocked" if alternate_entry is not None else ("zone_has_active_fire" if fire_blocked else "portal_blocked_no_alternate")
        return self._base_result(
            abstained=True, abstention_reason=reason, portal_id=portal.portal_id,
            portal_status=portal.status, blocking_entity_ids=list(portal.blocking_entity_ids),
            zone_id=approach_zone_id, target_zone_id=target_zone_id, standoff_pose=None, alternate_entry=alternate_entry,
        )

    def _resolve_zone_target(
        self, *, zone_query: str, include_zone_ids: set[str] | None, exclude_zone_ids: set[str] | None,
    ) -> dict[str, Any]:
        scored = [
            (score, z) for z in self._zone_map.zones
            if (include_zone_ids is None or z.zone_id in include_zone_ids)
            and (exclude_zone_ids is None or z.zone_id not in exclude_zone_ids)
            and (score := _score_label_match(zone_query, z.searchable_labels(), strip_location_suffixes=True)) > 0.0
        ]
        top_zones = _top_tied_matches(scored)
        if not top_zones:
            return self._base_result(abstained=True, abstention_reason="zone_not_found")
        if len(top_zones) > 1:
            return self._base_result(
                abstained=True, abstention_reason="ambiguous_zone_query", ambiguous=True,
                candidates_summary=[{"zone_id": z.zone_id, "canonical_name": z.canonical_name, "hazard_level": z.hazard_level} for z in top_zones],
            )
        zone = top_zones[0]
        meta = {"zone_id": zone.zone_id, "canonical_name": zone.canonical_name, "hazard_level": zone.hazard_level}
        if zone.hazard_level == "fire":
            return self._base_result(abstained=True, abstention_reason="zone_has_active_fire", standoff_pose=None, **meta)
        if zone.entry_standoff_pose is None:
            return self._base_result(abstained=True, abstention_reason="zone_missing_entry_standoff", standoff_pose=None, **meta)
        pose = self._decorate_standoff(zone.entry_standoff_pose)
        if not self._is_pose_safe(pose["x"], pose["y"]):
            return self._base_result(abstained=True, abstention_reason="no_safe_standoff_pose", standoff_pose=None, **meta)
        return self._base_result(abstained=False, standoff_pose=pose, **meta)

    @staticmethod
    def _entity_summary(record: _SyncedEntityRecord) -> dict[str, Any]:
        return {
            "entity_id": record.entity_id, "canonical_name": record.canonical_name,
            "entity_kind": record.entity_kind, "entity_status": record.entity_status,
            "zone_id": record.zone_id, "zone_name": record.zone_name,
            "pose": {"frame_id": MAP_FRAME_ID, "x": record.x, "y": record.y} if record.x is not None and record.y is not None else None,
            "last_seen_at": record.last_seen_at,
        }

    @classmethod
    def _is_shadow_artifact_record(cls, record: _SyncedEntityRecord) -> bool:
        return bool(_SHADOW_ARTIFACT_RE.search(record.canonical_name))

    @classmethod
    def _strip_anchor_and_spatial_clause(
        cls,
        query: str,
        *,
        anchor_name: str,
        anchor: _SyncedEntityRecord,
    ) -> str:
        stripped = query.strip()
        anchor_terms = [term for term in dict.fromkeys((anchor_name.strip(), *anchor.self_labels)) if term]
        for term in sorted(anchor_terms, key=len, reverse=True):
            if stripped.startswith(term):
                stripped = stripped[len(term) :].strip()
                break
        stripped = _strip_spatial_modifier(stripped)
        stripped = _CN_REFERENT_FILLER_PREFIX_RE.sub("", stripped).strip()
        stripped = _CN_VIEWPOINT_SUFFIX_RE.sub("", stripped).strip() or stripped
        return stripped or query.strip()

    @classmethod
    def _score_entity_query(cls, query: str, record: _SyncedEntityRecord, *, allow_spatial_clause_match: bool) -> float:
        score = _score_label_match(query, record.self_labels)
        if score <= 0.0 and allow_spatial_clause_match and _has_spatial_clause(query):
            score = _score_label_match(query, record.labels) * 0.9
        if score > 0.0 and cls._is_shadow_artifact_record(record) and not _SHADOW_ARTIFACT_RE.search(query):
            score *= 0.25
        return score

    @staticmethod
    def _record_in_scope(
        rec: _SyncedEntityRecord, *, entity_kind: str | None,
        include_zone_ids: set[str] | None, exclude_zone_ids: set[str] | None,
    ) -> bool:
        return not (
            (entity_kind is not None and rec.entity_kind != entity_kind)
            or (include_zone_ids is not None and rec.zone_id not in include_zone_ids)
            or (exclude_zone_ids is not None and rec.zone_id in exclude_zone_ids)
            or rec.x is None or rec.y is None
        )

    def _match_entities_by_query(
        self, query: str, *, include_stale: bool, include_zone_ids: set[str] | None,
        exclude_zone_ids: set[str] | None, entity_kind: str | None,
        allow_blocked: bool = False, allow_spatial_clause_match: bool = True,
    ) -> tuple[list[tuple[float, _SyncedEntityRecord]], list[_SyncedEntityRecord], list[_SyncedEntityRecord]]:
        active_matches: list[tuple[float, _SyncedEntityRecord]] = []
        stale_matches: list[_SyncedEntityRecord] = []
        blocked_matches: list[_SyncedEntityRecord] = []
        for rec in self._entities:
            if not self._record_in_scope(rec, entity_kind=entity_kind, include_zone_ids=include_zone_ids, exclude_zone_ids=exclude_zone_ids):
                continue
            score = self._score_entity_query(query, rec, allow_spatial_clause_match=allow_spatial_clause_match)
            if score <= 0.0:
                continue
            if not rec.active and not include_stale:
                stale_matches.append(rec)
            elif rec.blocked and not allow_blocked:
                blocked_matches.append(rec)
            else:
                active_matches.append((score, rec))
        return active_matches, stale_matches, blocked_matches

    def _filter_and_order_standoff_poses(
        self,
        raw_candidates: Sequence[tuple[float, float]],
        *,
        target: _SyncedEntityRecord,
        robot_xy: tuple[float, float] | None,
        check_all_entities: bool,
        source: str,
    ) -> list[dict[str, Any]]:
        assert target.x is not None and target.y is not None
        tx, ty = target.x, target.y
        valid: list[tuple[float, float]] = []
        seen: set[tuple[float, float]] = set()
        for sx, sy in raw_candidates:
            rx, ry = round(sx, 4), round(sy, 4)
            if (rx, ry) in seen:
                continue
            seen.add((rx, ry))
            if self._is_pose_safe(rx, ry, check_all_entities=check_all_entities):
                valid.append((rx, ry))

        def _order_key(pt: tuple[float, float]) -> tuple[int, float]:
            zone = self.find_zone_for_pose(pt[0], pt[1])
            cross_zone = (
                0
                if (target.zone_id is None or (zone is not None and zone.zone_id == target.zone_id))
                else 1
            )
            dist = math.hypot(pt[0] - robot_xy[0], pt[1] - robot_xy[1]) if robot_xy is not None else 0.0
            return (cross_zone, dist)

        valid.sort(key=_order_key)
        return [
            self._decorate_standoff(
                {"x": rx, "y": ry, "yaw": round(math.atan2(ty - ry, tx - rx), 4)},
                source=source,
            )
            for rx, ry in valid
        ]

    def _compute_entity_lateral_standoff_poses(
        self,
        target: _SyncedEntityRecord,
        *,
        sightline: tuple[float, float] = (1.0, 0.0),
        robot_xy: tuple[float, float] | None = None,
        check_all_entities: bool = True,
    ) -> list[dict[str, Any]]:
        """Return safe lateral standoff poses around target, preferring the target's zone before robot proximity."""
        if target.x is None or target.y is None:
            return []
        tx, ty, (ux, uy) = target.x, target.y, sightline
        lateral = [
            (tx - DEFAULT_LATERAL_OFFSET_M * uy, ty + DEFAULT_LATERAL_OFFSET_M * ux),
            (tx + DEFAULT_LATERAL_OFFSET_M * uy, ty - DEFAULT_LATERAL_OFFSET_M * ux),
        ]
        return self._filter_and_order_standoff_poses(
            lateral,
            target=target,
            robot_xy=robot_xy,
            check_all_entities=check_all_entities,
            source="semantic_zone_lateral_standoff",
        )

    def _compute_anchor_standoff_poses(
        self,
        target: _SyncedEntityRecord,
        *,
        anchor_sightline: tuple[float, float] = (1.0, 0.0),
        robot_xy: tuple[float, float] | None = None,
        require_lateral_view: bool = False,
        check_all_entities: bool = True,
    ) -> list[dict[str, Any]]:
        """Return deterministic safe standoff candidates along anchor->target axis."""
        if target.x is None or target.y is None:
            return []
        if require_lateral_view:
            return self._compute_entity_lateral_standoff_poses(
                target,
                sightline=anchor_sightline,
                robot_xy=robot_xy,
                check_all_entities=check_all_entities,
            )
        tx, ty, (ux, uy) = target.x, target.y, anchor_sightline
        return self._filter_and_order_standoff_poses(
            self._four_way_candidates(tx, ty, ux, uy),
            target=target,
            robot_xy=robot_xy,
            check_all_entities=check_all_entities,
            source="semantic_zone_standoff",
        )

    @staticmethod
    def _cardinal_axis(vec: tuple[float, float]) -> tuple[float, float]:
        return (1.0, 0.0) if abs(vec[0]) >= abs(vec[1]) else (0.0, 1.0)

    @staticmethod
    def _four_way_candidates(tx: float, ty: float, ux: float, uy: float) -> list[tuple[float, float]]:
        off = DEFAULT_LATERAL_OFFSET_M
        return [
            (tx - off * ux, ty - off * uy),
            (tx - off * uy, ty + off * ux),
            (tx + off * uy, ty - off * ux),
            (tx + off * ux, ty + off * uy),
        ]

    def _compute_entity_standoff_poses(
        self, target: _SyncedEntityRecord, *, sightline: tuple[float, float] = (1.0, 0.0),
        robot_xy: tuple[float, float] | None = None, require_lateral_view: bool = False, check_all_entities: bool = True,
    ) -> list[dict[str, Any]]:
        if target.x is None or target.y is None:
            return []
        if require_lateral_view:
            return self._compute_entity_lateral_standoff_poses(
                target,
                sightline=self._cardinal_axis(sightline),
                robot_xy=robot_xy,
                check_all_entities=check_all_entities,
            )
        return self._filter_and_order_standoff_poses(
            self._four_way_candidates(target.x, target.y, 1.0, 0.0),
            target=target,
            robot_xy=robot_xy,
            check_all_entities=check_all_entities,
            source="semantic_zone_standoff",
        )

    def _compute_entity_standoff_pose(
        self, target: _SyncedEntityRecord, *, sightline: tuple[float, float] = (1.0, 0.0),
        robot_xy: tuple[float, float] | None = None, require_lateral_view: bool = False, check_all_entities: bool = True,
    ) -> dict[str, Any] | None:
        poses = self._compute_entity_standoff_poses(
            target,
            sightline=sightline,
            robot_xy=robot_xy,
            require_lateral_view=require_lateral_view,
            check_all_entities=check_all_entities,
        )
        return poses[0] if poses else None

    def _finalize_entity_resolution(
        self, winner: _SyncedEntityRecord, *, sightline: tuple[float, float],
        robot_xy: tuple[float, float] | None, require_lateral_view: bool, extra: Mapping[str, Any] = (),
        use_anchor_candidates: bool = False,
    ) -> dict[str, Any]:
        extra_fields = dict(extra)
        if winner.zone_id is not None and self._zones_by_id[winner.zone_id].hazard_level == "fire":
            return self._base_result(
                abstained=True, abstention_reason="zone_has_active_fire", entity_id=winner.entity_id,
                canonical_name=winner.canonical_name, zone_id=winner.zone_id, standoff_pose=None, **extra_fields,
            )
        if use_anchor_candidates:
            anchor_poses = self._compute_anchor_standoff_poses(
                winner,
                anchor_sightline=sightline,
                robot_xy=robot_xy,
                require_lateral_view=require_lateral_view,
                check_all_entities=True,
            )
            pose = anchor_poses[0] if anchor_poses else None
        else:
            pose = self._compute_entity_standoff_pose(
                winner, sightline=sightline, robot_xy=robot_xy, require_lateral_view=require_lateral_view, check_all_entities=True,
            )
        if pose is None:
            return self._base_result(
                abstained=True, abstention_reason="no_safe_lateral_standoff" if require_lateral_view else "no_safe_standoff_pose",
                entity_id=winner.entity_id, canonical_name=winner.canonical_name, zone_id=winner.zone_id, standoff_pose=None, **extra_fields,
            )
        return self._base_result(
            abstained=False, entity_id=winner.entity_id, canonical_name=winner.canonical_name,
            entity_kind=winner.entity_kind, entity_status=winner.entity_status,
            zone_id=winner.zone_id, zone_name=winner.zone_name, standoff_pose=pose, **extra_fields,
        )

    def _rank_relative_candidates(
        self, *, anchor: _SyncedEntityRecord, sightline: tuple[float, float], relative_relation: str,
        target_description: str | None, include_zone_ids: set[str] | None,
        exclude_zone_ids: set[str] | None, include_stale: bool, entity_kind: str | None,
    ) -> list[tuple[float, float, float, _SyncedEntityRecord]]:
        assert anchor.x is not None and anchor.y is not None
        ux, uy = sightline
        named_matches: list[tuple[float, float, float, _SyncedEntityRecord]] = []
        description_matches: list[tuple[float, float, float, _SyncedEntityRecord]] = []
        pool = _collapse_colocated_candidate_matches(
            [rec for rec in self._entities if (rec.active or include_stale) and not _are_colocated_candidate_pair(rec, anchor)]
        )
        for rec in pool:
            if (
                rec.entity_id == anchor.entity_id or rec.blocked or (not rec.active and not include_stale)
                or not self._record_in_scope(rec, entity_kind=entity_kind, include_zone_ids=include_zone_ids, exclude_zone_ids=exclude_zone_ids)
            ):
                continue
            desc_score = 1.0
            matches = named_matches
            if target_description is not None:
                desc_score = _score_label_match(target_description, rec.names)
                if self._is_shadow_artifact_record(rec) and not _SHADOW_ARTIFACT_RE.search(target_description):
                    desc_score = 0.0
                if desc_score <= 0.0:
                    if rec.entity_kind == "room_or_zone":
                        # Background descriptions can mention nearby objects.
                        continue
                    matches = description_matches
                    desc_score = self._score_entity_query(target_description, rec, allow_spatial_clause_match=True)
                    if desc_score <= 0.0:
                        continue
            elif rec.entity_kind in {"obstacle", "fire_source", "smoke_source"}:
                continue

            assert rec.x is not None and rec.y is not None
            d_anchor = math.hypot(rec.x - anchor.x, rec.y - anchor.y)
            if d_anchor <= max(1e-6, anchor.uncertainty_radius_m, rec.uncertainty_radius_m):
                # A nominal direction inside either localization radius cannot
                # distinguish the target from the anchor's own location.
                continue
            if d_anchor > _MAX_RELATIVE_ANCHOR_DISTANCE_M:
                continue
            dot = ((rec.x - anchor.x) / d_anchor) * ux + ((rec.y - anchor.y) / d_anchor) * uy
            if relative_relation == "behind" and dot >= 0.5:
                align = -dot
            elif relative_relation == "in_front_of" and dot <= -0.5:
                align = dot
            elif relative_relation == "beside" and abs(dot) <= 0.5:
                align = abs(dot)
            else:
                continue
            matches.append((-desc_score, d_anchor, align, rec))
        ranked = named_matches or description_matches
        ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3].entity_id))
        return ranked

    def _resolve_relative_anchor_target(
        self, *, anchor_name: str, relative_relation: str, target_description: str | None,
        include_zone_ids: set[str] | None, exclude_zone_ids: set[str] | None,
        robot_xy: tuple[float, float] | None, require_lateral_view: bool, include_stale: bool, entity_kind: str | None,
    ) -> dict[str, Any]:
        if relative_relation not in {"behind", "beside", "in_front_of"}:
            raise ValueError(f"Unsupported anchor relative_relation: {relative_relation}")
        anchor_matches, stale_anchors, _ = self._match_entities_by_query(
            anchor_name, include_stale=include_stale, include_zone_ids=None, exclude_zone_ids=None,
            entity_kind=None, allow_blocked=True, allow_spatial_clause_match=False,
        )
        top_anchors = _collapse_colocated_candidate_matches(_top_tied_matches(anchor_matches))
        if not top_anchors:
            if not stale_anchors and target_description:
                anchor_zone_ids = self._resolve_zone_filter(anchor_name)
                if anchor_zone_ids:
                    scoped_include = (
                        (include_zone_ids & anchor_zone_ids)
                        if include_zone_ids is not None
                        else anchor_zone_ids
                    )
                    if exclude_zone_ids is not None:
                        scoped_include = scoped_include - exclude_zone_ids
                    if not scoped_include:
                        return self._base_result(abstained=True, abstention_reason="anchor_not_found")
                    zone_res = self._resolve_entity_description_target(
                        target_description=target_description,
                        include_zone_ids=scoped_include,
                        exclude_zone_ids=exclude_zone_ids,
                        robot_xy=robot_xy,
                        require_lateral_view=require_lateral_view,
                        include_stale=include_stale,
                        entity_kind=entity_kind,
                    )
                    if not zone_res.get("abstained"):
                        zone_res["matched_zone_anchor"] = True
                    return zone_res
            return self._base_result(abstained=True, abstention_reason="only_stale_anchor_matches" if stale_anchors else "anchor_not_found")
        if len(top_anchors) > 1:
            return self._base_result(
                abstained=True, abstention_reason="ambiguous_anchor_entity", ambiguous=True,
                candidates_summary=[self._entity_summary(rec) for rec in top_anchors],
            )
        anchor = top_anchors[0]
        assert anchor.x is not None and anchor.y is not None
        robot_sightline = _unit_sightline(robot_xy, (anchor.x, anchor.y))
        object_description = (
            self._strip_anchor_and_spatial_clause(target_description, anchor_name=anchor_name, anchor=anchor)
            if target_description else None
        )
        ranked = self._rank_relative_candidates(
            anchor=anchor, sightline=robot_sightline, relative_relation=relative_relation,
            target_description=object_description, include_zone_ids=include_zone_ids,
            exclude_zone_ids=exclude_zone_ids, include_stale=include_stale, entity_kind=entity_kind,
        )
        if not ranked:
            return self._base_result(abstained=True, abstention_reason="no_relative_target_found", anchor_entity_id=anchor.entity_id)

        best = ranked[0]
        tied = _collapse_colocated_candidate_matches([
            item[3] for item in ranked
            if math.isclose(item[0], best[0], abs_tol=1e-6)
            and math.isclose(item[1], best[1], abs_tol=1e-3)
            and math.isclose(item[2], best[2], abs_tol=1e-3)
        ])
        if len(tied) >= 2:
            return self._base_result(
                abstained=True, abstention_reason="ambiguous_spatial_target", ambiguous=True,
                anchor_entity_id=anchor.entity_id, candidates_summary=[self._entity_summary(rec) for rec in tied],
            )
        winner = tied[0]
        assert winner.x is not None and winner.y is not None
        anchor_sightline = (
            _unit_sightline((anchor.x, anchor.y), (winner.x, winner.y))
            if math.hypot(winner.x - anchor.x, winner.y - anchor.y) > 1e-6
            else robot_sightline
        )
        return self._finalize_entity_resolution(
            winner,
            sightline=anchor_sightline,
            robot_xy=robot_xy,
            require_lateral_view=require_lateral_view,
            extra={"anchor_entity_id": anchor.entity_id, "relative_relation": relative_relation},
            use_anchor_candidates=True,
        )

    def _resolve_entity_description_target(
        self, *, target_description: str, include_zone_ids: set[str] | None, exclude_zone_ids: set[str] | None,
        robot_xy: tuple[float, float] | None, require_lateral_view: bool, include_stale: bool, entity_kind: str | None,
    ) -> dict[str, Any]:
        active_matches, stale_matches, blocked_matches = self._match_entities_by_query(
            target_description, include_stale=include_stale, include_zone_ids=include_zone_ids,
            exclude_zone_ids=exclude_zone_ids, entity_kind=entity_kind,
        )
        if not active_matches:
            reason = "only_stale_entity_matches" if (stale_matches and not include_stale) else (
                "target_blocked" if blocked_matches else "target_not_found"
            )
            extra: dict[str, Any] = {}
            if reason == "only_stale_entity_matches":
                extra["stale_match_count"] = len(stale_matches)
            elif reason == "target_not_found" and include_zone_ids and len(include_zone_ids) == 1:
                observed = self._observed_entity_names(
                    next(iter(include_zone_ids)), exclude_zone_ids, entity_kind
                )
                if observed:
                    extra["observed_entities_in_zone"] = observed
            return self._base_result(abstained=True, abstention_reason=reason, **extra)

        top_records = _collapse_colocated_candidate_matches(_top_tied_matches(active_matches, tol=0.05))
        if len(top_records) >= 2:
            return self._base_result(
                abstained=True, abstention_reason="ambiguous_spatial_target", ambiguous=True,
                candidates_summary=[self._entity_summary(rec) for rec in top_records],
            )
        winner = top_records[0]
        assert winner.x is not None and winner.y is not None
        return self._finalize_entity_resolution(
            winner, sightline=_unit_sightline(robot_xy, (winner.x, winner.y)),
            robot_xy=robot_xy, require_lateral_view=require_lateral_view,
        )

    def _observed_entity_names(
        self, zone_id: str, exclude_zone_ids: set[str] | None, entity_kind: str | None
    ) -> list[dict[str, Any]]:
        """Expose grounded names for reformulating a failed lookup within a known zone."""
        if exclude_zone_ids and zone_id in exclude_zone_ids:
            return []
        observed = [
            rec for rec in self._entities
            if rec.zone_id == zone_id and rec.active and not rec.blocked
            and rec.entity_kind != "room_or_zone"
            and (entity_kind is None or rec.entity_kind == entity_kind)
            and not self._is_shadow_artifact_record(rec)
        ]
        recent = sorted(
            _collapse_colocated_candidate_matches(observed),
            key=lambda rec: (rec.last_seen_at or "", rec.entity_id),
            reverse=True,
        )
        return [
            {"canonical_name": rec.canonical_name, "entity_kind": rec.entity_kind, "zone_id": zone_id}
            for rec in recent[:5]
        ]

    def to_belief_observations(self) -> list[WorldStateObservation]:
        """Project dynamic portal passability and zone hazard levels as WorldStateObservations."""
        default_ts = self._last_synced_at or DEFAULT_MAP_OBSERVED_AT
        map_evidence = (f"map:{self.world_scope.map_id}:{self.world_scope.map_revision}",)
        return [
            *(
                WorldStateObservation(
                    observation_id=f"zone-graph:{p.portal_id}:passage_open", subject_id=p.portal_id,
                    kind="passage_open", value=p.status != "blocked", source="semantic_zone_graph",
                    observed_at=p.last_updated_at or default_ts, evidence_ids=p.blocking_entity_ids or map_evidence,
                    confidence=0.9 if p.blocking_entity_ids else 0.8,
                )
                for p in self._zone_map.portals
            ),
            *(
                WorldStateObservation(
                    observation_id=f"zone-graph:{z.zone_id}:hazard_level", subject_id=z.zone_id,
                    kind="hazard_level", value=z.hazard_level, source="semantic_zone_graph",
                    observed_at=z.last_updated_at or default_ts, evidence_ids=z.hazard_entity_ids or map_evidence,
                    confidence=0.9 if z.hazard_entity_ids else 0.8,
                )
                for z in self._zone_map.zones
            ),
        ]

    def list_standoff_targets(self) -> list[dict[str, Any]]:
        """Return deterministic active standoff target entries for target-binding projection."""
        targets: list[dict[str, Any]] = []

        for portal in sorted(self._zone_map.portals, key=lambda p: p.portal_id):
            if portal.status == "blocked":
                continue
            seen_portal_poses: set[tuple[str | None, float, float]] = set()
            for raw_map in (portal.outside_standoff_poses, portal.inside_standoff_poses):
                for zone_id, raw_pose in sorted(raw_map.items()):
                    zone = self._zones_by_id.get(zone_id)
                    if zone is not None and zone.hazard_level == "fire":
                        continue
                    pose = self._decorate_standoff(raw_pose)
                    if not self._is_pose_safe(pose["x"], pose["y"]):
                        continue
                    pose_key = (zone_id, round(pose["x"], 4), round(pose["y"], 4))
                    if pose_key in seen_portal_poses:
                        continue
                    seen_portal_poses.add(pose_key)
                    targets.append({
                        "entity_id": portal.portal_id, "portal_id": portal.portal_id, "zone_id": zone_id,
                        "canonical_name": portal.aliases[0] if portal.aliases else portal.portal_id,
                        "aliases": list(portal.searchable_labels()), "anchor_entity_id": None,
                        "entity_status": "active", "source": "semantic_zone_graph", "standoff_pose": pose,
                    })

        for zone in sorted(self._zone_map.zones, key=lambda z: z.zone_id):
            if zone.hazard_level != "fire" and zone.entry_standoff_pose is not None:
                pose = self._decorate_standoff(zone.entry_standoff_pose)
                if self._is_pose_safe(pose["x"], pose["y"]):
                    targets.append({
                        "entity_id": zone.zone_id, "portal_id": None, "zone_id": zone.zone_id,
                        "canonical_name": zone.canonical_name, "aliases": list(zone.searchable_labels()),
                        "anchor_entity_id": None, "entity_status": "active",
                        "source": "semantic_zone_graph", "standoff_pose": pose,
                    })

        sorted_entities = sorted(self._entities, key=lambda r: r.entity_id)
        for rec in sorted_entities:
            if (
                not rec.active or rec.blocked or rec.entity_kind in {"fire_source", "smoke_source"}
                or (rec.zone_id is not None and self._zones_by_id[rec.zone_id].hazard_level == "fire")
            ):
                continue
            for pose in self._compute_entity_standoff_poses(rec, check_all_entities=True):
                targets.append({
                    "entity_id": rec.entity_id, "portal_id": None, "zone_id": rec.zone_id,
                    "canonical_name": rec.canonical_name, "aliases": list(rec.labels),
                    "anchor_entity_id": None, "entity_status": "active",
                    "source": "semantic_zone_graph", "standoff_pose": pose,
                })
            if rec.x is None or rec.y is None:
                continue
            for anchor in sorted_entities:
                if (
                    anchor.entity_id == rec.entity_id
                    or not anchor.active
                    or anchor.x is None
                    or anchor.y is None
                ):
                    continue
                dist = math.hypot(rec.x - anchor.x, rec.y - anchor.y)
                if dist <= 1e-6 or dist > _MAX_RELATIVE_ANCHOR_DISTANCE_M:
                    continue
                anchor_sightline = _unit_sightline((anchor.x, anchor.y), (rec.x, rec.y))
                for anchor_pose in self._compute_anchor_standoff_poses(
                    rec,
                    anchor_sightline=anchor_sightline,
                    require_lateral_view=False,
                    check_all_entities=True,
                ):
                    targets.append({
                        "entity_id": rec.entity_id, "portal_id": None, "zone_id": rec.zone_id,
                        "canonical_name": rec.canonical_name, "aliases": list(rec.labels),
                        "anchor_entity_id": anchor.entity_id, "entity_status": "active",
                        "source": "semantic_zone_graph", "standoff_pose": anchor_pose,
                    })

        return targets
