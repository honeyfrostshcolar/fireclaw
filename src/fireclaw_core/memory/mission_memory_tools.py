"""LLM tool schemas and dispatch for mission-level memory reads."""
from __future__ import annotations

from typing import Any

from fireclaw_core.memory.embodied_memory import (
    EMBODIED_EVENT_TYPES,
    MEMORY_RELATION_TYPES,
)
from fireclaw_core.memory.entity_memory import ENTITY_KINDS, ENTITY_STATUSES
from fireclaw_core.memory.mission_memory_facade import (
    MemoryAccessContext,
    MissionMemoryFacade,
    SPATIAL_MEMORY_TYPES,
)
from fireclaw_core.memory.memory_lifecycle import REUSABLE_KNOWLEDGE_TYPES


CURRENT_CONTEXT_TOOL = "get_mission_memory_context"
EPISODE_SUMMARY_TOOL = "get_mission_episode_summary"
QUERY_GISTS_TOOL = "query_mission_memory_gists"
QUERY_TIMELINE_TOOL = "query_mission_memory_timeline"
QUERY_AREA_TOOL = "query_mission_memory_area"
QUERY_NEAREST_TOOL = "query_mission_memory_nearest"
QUERY_ENTITIES_TOOL = "query_mission_memory_entities"
QUERY_WORLD_ENTITIES_TOOL = "query_world_memory_entities"
READ_WORLD_EVIDENCE_TOOL = "read_world_memory_evidence"
QUERY_RELATED_CONTEXT_TOOL = "query_mission_memory_related_context"
QUERY_IDENTITY_PROPOSALS_TOOL = "query_mission_entity_identity_proposals"
LOCATE_ENTITY_TOOL = "locate_mission_memory_entity"
GET_KEYFRAMES_TOOL = "get_entity_keyframes"
SUGGEST_REVISIT_TARGETS_TOOL = "suggest_revisit_targets"
QUERY_SEMANTIC_ZONES_TOOL = "query_semantic_zones"
RESOLVE_SEMANTIC_TARGET_TOOL = "resolve_semantic_spatial_target"
ROBOT_STATUS_TOOL = "get_mission_robot_status"
QUERY_REUSABLE_KNOWLEDGE_TOOL = "query_reusable_firefighting_knowledge"


def _entity_kind_schema(*, warn_vlm: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "enum": sorted(ENTITY_KINDS)}
    if warn_vlm:
        schema["description"] = "VLM识别的箱体/危化桶/伤员常记为unknown或obstacle，检索时请省略"
    return schema


def world_entity_tool_schema(max_results: int = 100) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": QUERY_WORLD_ENTITIES_TOOL,
            "description": "查授权地图历史实体，默认5条。用next_query在同一快照续读；structured_scan为全量字段检查，catalog_coverage只指已返回目录。详情用detail_ref读原文，记忆不授权动作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 256},
                    "entity_id": {"type": "string", "minLength": 1, "maxLength": 256},
                    "entity_kind": _entity_kind_schema(),
                    "limit": {"type": "integer", "minimum": 1, "maximum": max_results},
                    "offset": {"type": "integer", "minimum": 0},
                    "snapshot_id": {"type": "string", "minLength": 64, "maxLength": 64},
                    "view": {"type": "string", "enum": ["auto", "summary"]},
                },
                "additionalProperties": False,
            },
        },
        "x-fireclaw": {
            "category": "memory.read", "read_only": True, "advisory_only": True,
            "scope": "host_bound_world", "can_trigger_robot_action": False,
        },
    }


def world_evidence_tool_schema() -> dict[str, Any]:
    return {
        "type": "function", "function": {
            "name": READ_WORLD_EVIDENCE_TOOL,
            "description": "按detail_ref精确读取实体完整字段或其来源事件。field为JSON pointer如/attributes，空值读全部。长字段按next_read续读；text按offset拼接，摘要不替代原文。不授权动作。",
            "parameters": {
                "type": "object", "properties": {
                    "snapshot_id": {"type": "string", "minLength": 64, "maxLength": 64},
                    "entity_id": {"type": "string", "minLength": 1, "maxLength": 256},
                    "event_id": {"type": "string", "minLength": 1, "maxLength": 256},
                    "field": {"type": "string", "maxLength": 1024},
                    "offset": {"type": "integer", "minimum": 0},
                }, "required": ["snapshot_id"], "additionalProperties": False,
            },
        },
        "x-fireclaw": {"category": "memory.read", "read_only": True, "advisory_only": True,
                       "scope": "host_bound_world", "can_trigger_robot_action": False},
    }


MISSION_MEMORY_TOOL_NAMES = frozenset({
    QUERY_WORLD_ENTITIES_TOOL,
    READ_WORLD_EVIDENCE_TOOL,
    CURRENT_CONTEXT_TOOL,
    EPISODE_SUMMARY_TOOL,
    QUERY_GISTS_TOOL,
    QUERY_TIMELINE_TOOL,
    QUERY_AREA_TOOL,
    QUERY_NEAREST_TOOL,
    QUERY_ENTITIES_TOOL,
    QUERY_RELATED_CONTEXT_TOOL,
    QUERY_IDENTITY_PROPOSALS_TOOL,
    LOCATE_ENTITY_TOOL,
    GET_KEYFRAMES_TOOL,
    SUGGEST_REVISIT_TARGETS_TOOL,
    QUERY_SEMANTIC_ZONES_TOOL,
    RESOLVE_SEMANTIC_TARGET_TOOL,
    ROBOT_STATUS_TOOL,
    QUERY_REUSABLE_KNOWLEDGE_TOOL,
})


class MissionMemoryTools:
    """Read-only tools that never accept mission, runtime, or permission scope."""

    def __init__(self, facade: MissionMemoryFacade) -> None:
        self._facade = facade

    @property
    def facade(self) -> MissionMemoryFacade:
        return self._facade

    def tool_schemas(self) -> list[dict[str, Any]]:
        schemas = mission_memory_tool_schemas(
            max_results=self._facade.config.max_results,
            max_spatial_radius_m=self._facade.config.max_spatial_radius_m,
            max_relation_depth=self._facade.config.max_relation_depth,
            max_relation_edges=self._facade.config.max_relation_edges,
        )
        if self._facade.world_scope is None:
            schemas = [schema for schema in schemas
                       if schema["function"]["name"] not in {QUERY_WORLD_ENTITIES_TOOL, READ_WORLD_EVIDENCE_TOOL}]
        return schemas

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        access: MemoryAccessContext,
        max_chars: int = 5500,
    ) -> dict[str, Any]:
        if name not in MISSION_MEMORY_TOOL_NAMES:
            raise ValueError(f"Unknown mission memory tool: {name}")
        if not isinstance(arguments, dict):
            raise ValueError("mission memory tool arguments must be an object")

        if name == QUERY_WORLD_ENTITIES_TOOL:
            allowed = {"name", "entity_id", "entity_kind", "limit", "offset", "snapshot_id", "view"}
            _reject_unknown(arguments, allowed)
            query = _provided(arguments, allowed)
            query.setdefault("limit", min(5, self._facade.config.max_results))
            return self._facade.query_world_entities(access, max_chars=max_chars, **query)

        if name == READ_WORLD_EVIDENCE_TOOL:
            allowed = {"snapshot_id", "entity_id", "event_id", "field", "offset"}
            _reject_unknown(arguments, allowed)
            return self._facade.read_world_evidence(access, max_chars=max_chars, **_provided(arguments, allowed))

        if name == CURRENT_CONTEXT_TOOL:
            allowed = {
                "robot_id", "recent_minutes", "limit",
                "include_nearby_context", "nearby_radius_m", "nearby_limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.get_current_context(access, **_provided(arguments, allowed))
        if name == GET_KEYFRAMES_TOOL:
            allowed = {"entity_id", "trigger", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.get_entity_keyframes(access, **_provided(arguments, allowed))
        if name == EPISODE_SUMMARY_TOOL:
            allowed = {"episode_id", "robot_id", "subtask_id", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.get_episode_summary(access, **_provided(arguments, allowed))
        if name == QUERY_GISTS_TOOL:
            allowed = {
                "episode_id", "robot_id", "frame_id", "floor",
                "near_x", "near_y", "near_z", "radius_m",
                "start_at", "end_at", "limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.query_gists(access, **_provided(arguments, allowed))
        if name == QUERY_TIMELINE_TOOL:
            allowed = {"start_at", "end_at", "event_types", "robot_id", "subtask_id", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.query_temporal(access, **_provided(arguments, allowed))
        if name == QUERY_AREA_TOOL:
            allowed = {
                "frame_id", "x", "y", "z", "radius_m", "floor",
                "event_types", "robot_id", "limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.query_spatial(access, **_provided(arguments, allowed))
        if name == QUERY_NEAREST_TOOL:
            allowed = {
                "frame_id", "x", "y", "z", "floor", "max_distance_m",
                "memory_types", "entity_kinds", "entity_statuses", "limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.query_nearest(access, **_provided(arguments, allowed))
        if name == QUERY_ENTITIES_TOOL:
            allowed = {
                "entity_kind", "status", "name", "frame_id", "near_x",
                "near_y", "near_z", "radius_m", "floor",
                "last_seen_after", "include_stale", "limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.query_entities(access, **_provided(arguments, allowed))
        if name == QUERY_RELATED_CONTEXT_TOOL:
            allowed = {
                "entity_id",
                "episode_id",
                "direction",
                "relation_types",
                "max_depth",
                "max_nodes",
                "max_edges",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.query_related_context(
                access,
                **_provided(arguments, allowed),
            )
        if name == QUERY_IDENTITY_PROPOSALS_TOOL:
            allowed = {"entity_kind", "entity_id", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.query_entity_identity_proposals(
                access,
                **_provided(arguments, allowed),
            )
        if name == LOCATE_ENTITY_TOOL:
            allowed = {"entity_id", "name", "entity_kind", "include_stale", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.locate_entity(access, **_provided(arguments, allowed))
        if name == QUERY_REUSABLE_KNOWLEDGE_TOOL:
            allowed = {"knowledge_type", "tags", "limit"}
            _reject_unknown(arguments, allowed)
            return self._facade.query_reusable_knowledge(
                access, **_provided(arguments, allowed)
            )
        if name == SUGGEST_REVISIT_TARGETS_TOOL:
            allowed = {
                "frame_id", "robot_x", "robot_y", "floor", "max_distance_m",
                "query", "reference_at", "include_stale", "include_blocked",
                "w_temporal", "w_semantic", "stale_decay_seconds", "distance_scale_m",
                "limit",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.suggest_revisit_targets(access, **_provided(arguments, allowed))
        if name == QUERY_SEMANTIC_ZONES_TOOL:
            allowed = {"zone_query", "portal_query"}
            _reject_unknown(arguments, allowed)
            return self._facade.query_semantic_zones(access, **_provided(arguments, allowed))
        if name == RESOLVE_SEMANTIC_TARGET_TOOL:
            allowed = {
                "portal_query",
                "zone_query",
                "anchor_name",
                "relative_relation",
                "target_description",
                "include_zone",
                "exclude_zone",
                "robot_pose",
                "require_lateral_view",
                "include_stale",
                "entity_kind",
            }
            _reject_unknown(arguments, allowed)
            return self._facade.resolve_semantic_spatial_target(
                access,
                **_provided(arguments, allowed),
            )

        allowed = {"robot_id"}
        _reject_unknown(arguments, allowed)
        return self._facade.get_robot_status(access, **_provided(arguments, allowed))


def mission_memory_tool_schemas(
    *,
    max_results: int = 100,
    max_spatial_radius_m: float = 500.0,
    max_relation_depth: int = 4,
    max_relation_edges: int = 200,
) -> list[dict[str, Any]]:
    """Return OpenAI-compatible schemas with server-bound isolation fields omitted."""
    limit = {"type": "integer", "minimum": 1, "maximum": max_results}
    timestamp = {
        "type": "string",
        "description": "Timezone-aware ISO-8601 timestamp.",
    }
    event_types = {
        "type": "array",
        "items": {"type": "string", "enum": sorted(EMBODIED_EVENT_TYPES)},
        "uniqueItems": True,
    }
    schemas = [
        world_entity_tool_schema(max_results),
        world_evidence_tool_schema(),
        _tool_schema(
            CURRENT_CONTEXT_TOOL,
            "Read fresh mission context and optional nearby active entities/gists. Memory is advisory and cannot authorize robot action.",
            {
                "type": "object",
                "properties": {
                    "robot_id": {"type": "string", "minLength": 1},
                    "recent_minutes": {"type": "number", "exclusiveMinimum": 0, "maximum": 60},
                    "limit": limit,
                    "include_nearby_context": {"type": "boolean"},
                    "nearby_radius_m": {"type": "number", "exclusiveMinimum": 0, "maximum": max_spatial_radius_m},
                    "nearby_limit": {"type": "integer", "minimum": 1, "maximum": max_results},
                },
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            EPISODE_SUMMARY_TOOL,
            "Read derived Episode and Gist records with their source evidence IDs.",
            {
                "type": "object",
                "properties": {
                    "episode_id": {"type": "string", "minLength": 1},
                    "robot_id": {"type": "string", "minLength": 1},
                    "subtask_id": {"type": "string", "minLength": 1},
                    "limit": limit,
                },
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_GISTS_TOOL,
            "List consolidated Gists using exact structured filters; this is not semantic search.",
            {
                "type": "object",
                "properties": {
                    "episode_id": {"type": "string", "minLength": 1},
                    "robot_id": {"type": "string", "minLength": 1},
                    "frame_id": {"type": "string", "minLength": 1},
                    "floor": {"type": "string", "minLength": 1},
                    "near_x": {"type": "number"},
                    "near_y": {"type": "number"},
                    "near_z": {"type": "number"},
                    "radius_m": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": max_spatial_radius_m,
                    },
                    "start_at": timestamp,
                    "end_at": timestamp,
                    "limit": limit,
                },
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_TIMELINE_TOOL,
            "Read mission evidence in an exact time interval.",
            {
                "type": "object",
                "properties": {
                    "start_at": timestamp,
                    "end_at": timestamp,
                    "event_types": event_types,
                    "robot_id": {"type": "string", "minLength": 1},
                    "subtask_id": {"type": "string", "minLength": 1},
                    "limit": limit,
                },
                "required": ["start_at", "end_at"],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_AREA_TOOL,
            "Read evidence whose uncertainty region intersects an exact map-frame radius.",
            {
                "type": "object",
                "properties": {
                    "frame_id": {"type": "string", "minLength": 1},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"},
                    "radius_m": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": max_spatial_radius_m,
                    },
                    "floor": {"type": "string", "minLength": 1},
                    "event_types": event_types,
                    "robot_id": {"type": "string", "minLength": 1},
                    "limit": limit,
                },
                "required": ["frame_id", "x", "y", "radius_m"],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_NEAREST_TOOL,
            "Find nearest Observation, Gist, or Entity uncertainty regions in one exact map frame.",
            {
                "type": "object",
                "properties": {
                    "frame_id": {"type": "string", "minLength": 1},
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "z": {"type": "number"},
                    "floor": {"type": "string", "minLength": 1},
                    "max_distance_m": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": max_spatial_radius_m,
                    },
                    "memory_types": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": sorted(SPATIAL_MEMORY_TYPES),
                        },
                        "minItems": 1,
                        "maxItems": len(SPATIAL_MEMORY_TYPES),
                        "uniqueItems": True,
                    },
                    "entity_kinds": {
                        "type": "array",
                        "items": {"type": "string", "enum": sorted(ENTITY_KINDS)},
                        "minItems": 1,
                        "maxItems": len(ENTITY_KINDS),
                        "uniqueItems": True,
                    },
                    "entity_statuses": {
                        "type": "array",
                        "items": {"type": "string", "enum": sorted(ENTITY_STATUSES)},
                        "minItems": 1,
                        "maxItems": len(ENTITY_STATUSES),
                        "uniqueItems": True,
                    },
                    "limit": limit,
                },
                "required": ["frame_id", "x", "y"],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_ENTITIES_TOOL,
            "Query reconciled firefighting entities using exact identity, type, state, time, or space filters.",
            {
                "type": "object",
                "properties": {
                    "entity_kind": _entity_kind_schema(),
                    "status": {"type": "string", "enum": sorted(ENTITY_STATUSES)},
                    "name": {"type": "string", "minLength": 1},
                    "frame_id": {"type": "string", "minLength": 1},
                    "near_x": {"type": "number"},
                    "near_y": {"type": "number"},
                    "near_z": {"type": "number"},
                    "radius_m": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": max_spatial_radius_m,
                    },
                    "floor": {"type": "string", "minLength": 1},
                    "last_seen_after": timestamp,
                    "include_stale": {"type": "boolean"},
                    "limit": limit,
                },
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_RELATED_CONTEXT_TOOL,
            "Traverse a bounded relation graph from one Entity or Episode. "
            "Hidden records are omitted and never used as traversal bridges.",
            {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "minLength": 1},
                    "episode_id": {"type": "string", "minLength": 1},
                    "direction": {
                        "type": "string",
                        "enum": ["incoming", "outgoing", "both"],
                    },
                    "relation_types": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": sorted(MEMORY_RELATION_TYPES),
                        },
                        "minItems": 1,
                        "maxItems": len(MEMORY_RELATION_TYPES),
                        "uniqueItems": True,
                    },
                    "max_depth": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": max_relation_depth,
                    },
                    "max_nodes": limit,
                    "max_edges": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": max_relation_edges,
                    },
                },
                "oneOf": [
                    {
                        "required": ["entity_id"],
                        "not": {"required": ["episode_id"]},
                    },
                    {
                        "required": ["episode_id"],
                        "not": {"required": ["entity_id"]},
                    },
                ],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_IDENTITY_PROPOSALS_TOOL,
            "List bounded cross-robot identity candidates. Candidates are advisory "
            "only and never merge entities automatically.",
            {
                "type": "object",
                "properties": {
                    "entity_kind": _entity_kind_schema(),
                    "entity_id": {"type": "string", "minLength": 1},
                    "limit": limit,
                },
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            LOCATE_ENTITY_TOOL,
            "Locate by exact ID or normalized name (no color/shape synonyms or relative anchors; use resolve_semantic_spatial_target for colloquial/zone/relative queries). Max 4 matches.",
            {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "minLength": 1},
                    "name": {"type": "string", "minLength": 1},
                    "entity_kind": _entity_kind_schema(),
                    "include_stale": {"type": "boolean"},
                    "limit": limit,
                },
                "oneOf": [
                    {"required": ["entity_id"], "not": {"required": ["name"]}},
                    {"required": ["name"], "not": {"required": ["entity_id"]}},
                ],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            GET_KEYFRAMES_TOOL,
            "Read compact linked keyframe descriptors for a mission entity without transferring image bytes.",
            {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string", "minLength": 1},
                    "trigger": {"type": "string", "minLength": 1},
                    "limit": limit,
                },
                "required": ["entity_id"],
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            ROBOT_STATUS_TOOL,
            "Read registry presence and latest mission-recorded robot body state with freshness markers.",
            {
                "type": "object",
                "properties": {"robot_id": {"type": "string", "minLength": 1}},
                "additionalProperties": False,
            },
        ),
        _tool_schema(
            QUERY_REUSABLE_KNOWLEDGE_TOOL,
            "Read operator-approved reusable firefighting knowledge; incident environment memory is excluded.",
            {
                "type": "object",
                "properties": {
                    "knowledge_type": {
                        "type": "string",
                        "enum": sorted(REUSABLE_KNOWLEDGE_TYPES),
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "uniqueItems": True,
                        "maxItems": 20,
                    },
                    "limit": limit,
                },
                "additionalProperties": False,
            },
        ),
        suggest_revisit_targets_tool_schema(
            max_results=max_results,
            max_spatial_radius_m=max_spatial_radius_m,
        ),
        query_semantic_zones_tool_schema(),
        resolve_semantic_spatial_target_tool_schema(),
    ]
    return sorted(schemas, key=lambda item: str(item["function"]["name"]))


def mission_deliberation_memory_tool_schemas(
    *,
    max_results: int = 100,
    max_spatial_radius_m: float = 500.0,
) -> list[dict[str, Any]]:
    """Return mission-scoped P1/P2 memory tools for MissionDeliberation."""
    selected = frozenset({
        SUGGEST_REVISIT_TARGETS_TOOL,
        QUERY_SEMANTIC_ZONES_TOOL,
        RESOLVE_SEMANTIC_TARGET_TOOL,
        LOCATE_ENTITY_TOOL,
        QUERY_ENTITIES_TOOL,
        CURRENT_CONTEXT_TOOL,
        GET_KEYFRAMES_TOOL,
    })
    return [
        schema
        for schema in mission_memory_tool_schemas(
            max_results=max_results,
            max_spatial_radius_m=max_spatial_radius_m,
        )
        if schema["function"]["name"] in selected
    ]


def query_semantic_zones_tool_schema() -> dict[str, Any]:
    """Return the read-only JSON schema for querying semantic zones and portals."""
    return _tool_schema(
        QUERY_SEMANTIC_ZONES_TOOL,
        "Query named 2D semantic zones and connecting portals with current dynamic hazards and passability. Advisory only; requires current sensor revalidation.",
        {
            "type": "object",
            "properties": {
                "zone_query": {"type": "string", "minLength": 1, "maxLength": 256},
                "portal_query": {"type": "string", "minLength": 1, "maxLength": 256},
            },
            "additionalProperties": False,
        },
    )


def resolve_semantic_spatial_target_tool_schema() -> dict[str, Any]:
    """Return the read-only JSON schema for colloquial spatial target grounding."""
    zone_filter = {
        "anyOf": [
            {"type": "string", "minLength": 1, "maxLength": 256},
            {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                "minItems": 1,
                "maxItems": 20,
                "uniqueItems": True,
            },
        ],
    }
    return _tool_schema(
        RESOLVE_SEMANTIC_TARGET_TOOL,
        "Resolve a portal, zone, or object to an advisory 2D map standoff. Revalidate before moving.",
        {
            "type": "object",
            "properties": {
                "portal_query": {"type": "string", "minLength": 1, "maxLength": 256},
                "zone_query": {"type": "string", "minLength": 1, "maxLength": 256},
                "anchor_name": {
                    "type": "string", "minLength": 1, "maxLength": 256,
                    "description": "Physical reference object. Put rooms or corridors in include_zone.",
                },
                "relative_relation": {
                    "type": "string",
                    "enum": ["outside_entry", "inside_entry", "behind", "beside", "in_front_of"],
                },
                "target_description": {
                    "type": "string", "minLength": 1, "maxLength": 256,
                    "description": "Target name or appearance.",
                },
                "include_zone": {
                    **zone_filter,
                    "description": "Current or new target areas. Omit if unused (no []).",
                },
                "exclude_zone": {
                    **zone_filter,
                    "description": "Ruled-out areas. Omit if unused (no []).",
                },
                "robot_pose": {
                    "type": "object",
                    "properties": {
                        "frame_id": {"type": "string", "enum": ["map"]},
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "yaw": {"type": "number"},
                    },
                    "required": ["x", "y"],
                    "additionalProperties": False,
                },
                "require_lateral_view": {"type": "boolean"},
                "include_stale": {"type": "boolean"},
                "entity_kind": _entity_kind_schema(warn_vlm=True),
            },
            "additionalProperties": False,
        },
    )


def suggest_revisit_targets_tool_schema(
    *,
    max_results: int = 100,
    max_spatial_radius_m: float = 500.0,
) -> dict[str, Any]:
    return _tool_schema(
        SUGGEST_REVISIT_TARGETS_TOOL,
        "Score and rank candidate revisit waypoints by temporal staleness V_T, semantic priority V_S, and distance while skipping hard-blocked targets. Advisory only; never authorizes motion.",
        {
            "type": "object",
            "properties": {
                "frame_id": {"type": "string", "minLength": 1},
                "robot_x": {"type": "number"},
                "robot_y": {"type": "number"},
                "floor": {"type": "string", "minLength": 1},
                "max_distance_m": {"type": "number", "minimum": 0, "maximum": max_spatial_radius_m},
                "query": {"type": "string", "minLength": 1, "maxLength": 256},
                "reference_at": {"type": "string", "description": "Timezone-aware ISO-8601 timestamp."},
                "include_stale": {"type": "boolean"},
                "include_blocked": {"type": "boolean"},
                "w_temporal": {"type": "number", "minimum": 0},
                "w_semantic": {"type": "number", "minimum": 0},
                "stale_decay_seconds": {"type": "number", "exclusiveMinimum": 0},
                "distance_scale_m": {"type": "number", "exclusiveMinimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": max_results},
            },
            "additionalProperties": False,
        },
    )


def _tool_schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
        "x-fireclaw": {
            "category": "memory.read",
            "read_only": True,
            "mission_bound": True,
            "runtime_bound": True,
            "advisory_only": True,
            "can_trigger_robot_action": False,
            "requires_safety_gate_for_action": True,
        },
    }


def _provided(arguments: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    return {key: arguments[key] for key in allowed if key in arguments}


def _reject_unknown(arguments: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(arguments) - allowed
    if unknown:
        raise ValueError(f"Unknown mission memory tool arguments: {sorted(unknown)}")
