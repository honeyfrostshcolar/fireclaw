"""Scoped original-source snapshots and recoverable advisory projections.

Like OpenClaw's exact memory reads and full-output references, retain an exact
sanitized source when reducing its prompt representation. This cache also covers
transient RAG/Tool values that do not expose a canonical get-by-ID backend. It is
not shared-world memory or physical authority. Every read rechecks host access.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Iterable
from uuid import uuid4

from fireclaw_core.infra.log_redaction import redact_dict
from fireclaw_core.memory.evidence_reads import (
    EvidenceReadSnapshots, bounded_evidence_read, canonical_json, content_hash,
)


READ_CONTEXT_SOURCE_TOOL = "read_context_source"
SOURCE_INDEX_SECTION = "context_source_index"
_MAX_SOURCE_BYTES = 16 * 1024 * 1024


def context_source_tool_schema() -> dict[str, Any]:
    return {
        "type": "function", "function": {
            "name": READ_CONTEXT_SOURCE_TOOL,
            "description": "按source_ref展开授权的聊天、任务记录或知识原文。field为JSON pointer，空值读整条；长内容按next_read续读。摘要不代替原文，历史证据不授权动作。",
            "parameters": {"type": "object", "properties": {
                "source_ref": {"type": "string", "minLength": 64, "maxLength": 64},
                "field": {"type": "string", "maxLength": 1024},
                "offset": {"type": "integer", "minimum": 0},
            }, "required": ["source_ref"], "additionalProperties": False},
        },
        "x-fireclaw": {"category": "memory.read", "read_only": True,
                       "advisory_only": True, "scope": "host_bound_source",
                       "can_trigger_robot_action": False},
    }


def sanitize_source(value: Any) -> Any:
    """Keep recorded values/types, but never archive credentials/action grants."""
    sensitive = {"authorization", "api_key", "password", "secret", "cookie", "token", "execution_authorization",
                 "raw_model_reasoning", "raw_reasoning", "reasoning_content", "reasoning_details", "hidden_reasoning"}

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: "***" if str(key).lower() in sensitive or str(key).lower().endswith("_token")
                    else clean(nested) for key, nested in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(nested) for nested in item]
        return item

    return json.loads(canonical_json(clean(redact_dict({"value": value})["value"])))


def source_card(item: dict[str, Any]) -> dict[str, Any]:
    """A small navigation view, NEVER claimed to contain all original fields."""
    result: dict[str, Any] = {}
    for key in ("record_id", "knowledge_id", "mission_id", "source_mission_id", "record_type",
                "source_kind", "created_at", "historical_only", "knowledge_scope"):
        value = item.get(key)
        if isinstance(value, (str, int, float, bool)) or value is None and key in item:
            result[key] = value[:160] if isinstance(value, str) else value
    content = item.get("content", {})
    for key in ("role", "status", "title", "summary", "command", "excerpt", "message"):
        value = item.get(key, content.get(key) if isinstance(content, dict) else None)
        if isinstance(value, str):
            result[key] = value[:180]
    fields = item.get("available_fields")
    if not isinstance(fields, list):
        fields = sorted(key for key in item if key not in {"source_ref", "details_complete"})
    visible_fields = []
    for name in fields:
        if isinstance(name, str) and len(visible_fields) < 32 and len(canonical_json([*visible_fields, name])) <= 512:
            visible_fields.append(name)
    result.update(source_ref=item["source_ref"], available_fields=visible_fields, field_count=len(fields),
                  details_complete=False, advisory_only=True, can_authorize_action=False)
    # Preview text is navigation only; it can be removed without losing access.
    if len(canonical_json(result)) > 1600:
        for key in ("summary", "command", "excerpt", "message", "title"):
            result.pop(key, None)
    return result


class ContextSourceReader:
    """A host-bound read capability, not model-selected identity or permissions.

    Source snapshots are principal-bound and immutable. A guard revalidates the
    source's lifecycle/visibility on every read; catalog reads check their child
    sources too. Expiration/resource limits fail explicitly, never imply absence.
    """

    def __init__(
        self, *, principal: dict[str, Any], path: Path | None = None,
        authorize: Callable[[dict[str, Any]], None] | None = None,
        snapshots: EvidenceReadSnapshots | None = None,
        read_job_id: str | None = None,
    ) -> None:
        self._principal_value = json.loads(canonical_json(principal))
        self.principal = content_hash(principal)
        self.snapshots = snapshots or EvidenceReadSnapshots(path, max_snapshots=2048)
        self.authorize = authorize
        self.read_job_id = read_job_id or uuid4().hex

    def for_job(self, read_job_id: str) -> ContextSourceReader:
        """Keep source identities, but separate delivery progress between jobs."""
        return type(self)(principal=self._principal_value, snapshots=self.snapshots,
                          authorize=self.authorize, read_job_id=read_job_id)

    def register(self, value: Any, *, kind: str, locator: dict[str, Any] | None = None) -> str:
        safe = sanitize_source(value)
        if len(canonical_json(safe).encode("utf-8")) > _MAX_SOURCE_BYTES:
            raise ValueError("Context source exceeds the 16 MiB snapshot budget; narrow the source query.")
        dependencies: set[str] = set()

        def collect(item: Any) -> None:
            if isinstance(item, dict):
                reference = item.get("source_ref")
                if isinstance(reference, str):
                    try:
                        self.snapshots.load(reference, self.principal)
                        dependencies.add(reference)
                    except ValueError:
                        pass  # Untrusted text is not a granted source capability.
                for nested in item.values():
                    collect(nested)
            elif isinstance(item, list):
                for nested in item:
                    collect(nested)

        collect(safe)
        descriptor = {"source_version": 1, "source_kind": kind, "locator": locator or {},
                      "dependencies": sorted(dependencies), "value": safe}
        if self.authorize is not None and kind != "source_catalog":
            self.authorize(descriptor)
        if self.snapshots.path is not None:
            self.snapshots.path.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(self.snapshots.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(handle)
            self.snapshots.path.chmod(0o600)
        return self.snapshots.create(self.principal, descriptor)

    def _load(self, reference: str, *, seen: set[str] | None = None,
              validated: set[str] | None = None) -> dict[str, Any]:
        descriptor = self.snapshots.load(reference, self.principal)
        if descriptor.get("source_version") != 1:
            raise ValueError("Context source version changed; repeat the source query.")
        checked = set(seen or ())
        validated = validated if validated is not None else set()
        if reference in checked or len(checked) >= 32 or len(validated) >= 4096:
            raise ValueError("Context source dependency chain exceeds the validation budget.")
        checked.add(reference)
        if descriptor["source_kind"] != "source_catalog" and self.authorize is not None:
            self.authorize(descriptor)
        for dependency in descriptor.get("dependencies", []):
            if dependency not in validated:
                self._load(dependency, seen=checked, validated=validated)
        validated.add(reference)
        return descriptor

    def attach(self, value: dict[str, Any], *, kind: str) -> dict[str, Any]:
        """Retain existing trusted source links on overview/derived wrappers."""
        reference = value.get("source_ref")
        if isinstance(reference, str):
            try:
                self._load(reference)
                return dict(value)
            except ValueError:
                # Foreign/expired refs must not authorize a source or replace
                # a retained original with an incomplete prompt card.
                if value.get("details_complete") is False:
                    raise ValueError("Original context source is unavailable; repeat its source query.")
        original = sanitize_source(value)
        reference = self.register(original, kind=kind)
        return {**original, "source_ref": reference, "available_fields": sorted(original), "details_complete": True}

    def project(self, value: dict[str, Any], *, kind: str, max_chars: int) -> dict[str, Any]:
        full = self.attach(value, kind=kind)
        return full if len(canonical_json(full)) <= max_chars else source_card(full)

    def prepare(self, advisory: dict[str, Iterable[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
        """Preserve originals before count/character/token filtering occurs."""
        prepared: dict[str, list[dict[str, Any]]] = {}
        sources = []
        for section, items in advisory.items():
            if section == SOURCE_INDEX_SECTION:
                prepared[section] = list(items)
                continue
            prepared[section] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                linked = self.attach(item, kind=section)
                prepared[section].append(linked)
                sources.append({"section": section, "source_ref": linked["source_ref"]})
        if SOURCE_INDEX_SECTION in prepared:
            return {SOURCE_INDEX_SECTION: prepared.pop(SOURCE_INDEX_SECTION), **prepared}
        if sources:
            reference = self.register({"sources": sources}, kind="source_catalog")
            return {SOURCE_INDEX_SECTION: [{"record_id": "context-source-index", "source_ref": reference,
                    "source_count": len(sources), "details_complete": False, "advisory_only": True,
                    "can_authorize_action": False,
                    "note": "Read this catalog to recover sources not admitted to the current context; delivery is not understanding."}],
                    **prepared}
        return prepared

    def __call__(self, *, source_ref: str, field: str = "", offset: int = 0, max_chars: int = 5500) -> dict[str, Any]:
        descriptor = self._load(source_ref)
        value = descriptor["value"]
        identity = value if isinstance(value, dict) else {}
        def coverage(start: int, end: int, total: int) -> dict[str, Any]:
            target = canonical_json(["context_source", self.read_job_id, field])
            before = self.snapshots.delivered(source_ref, target, 0, 0, total)["delivered"]
            result = self.snapshots.delivered(source_ref, target, start, end, total)
            return {**result, "newly_delivered": result["delivered"] - before}

        return bounded_evidence_read(
            value, field=field, offset=offset, max_chars=max_chars,
            metadata={"source_ref": source_ref, "snapshot_id": source_ref,
                      "read_job_id": self.read_job_id,
                      "record_kind": "context_source", "source_kind": descriptor["source_kind"],
                      "record_id": str(identity.get("record_id") or identity.get("knowledge_id") or source_ref)[:256],
                      "advisory_only": True, "historical_only": True, "can_authorize_action": False,
                      "can_assert_current_state": False},
            continuation={"source_ref": source_ref},
            coverage=coverage,
        )
