"""Rebuildable, principal-bound read snapshots and exact evidence excerpts.

World reads cache prefix descriptors and delivered ranges, keeping the original
event store authoritative. Context-source readers may also retain a sanitized
original payload snapshot for backends without a canonical get-by-ID operation.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Any, Callable, Iterator


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def json_pointer(value: Any, pointer: str) -> Any:
    """Select an exact JSON field without interpreting a filesystem path."""
    if not isinstance(pointer, str) or len(pointer) > 1024 or (pointer and not pointer.startswith("/")):
        raise ValueError("field must be an empty string or a JSON pointer of at most 1024 characters.")
    if not pointer:
        return value
    for encoded in pointer[1:].split("/"):
        if any(not part or part[0] not in "01" for part in encoded.split("~")[1:]):
            raise ValueError("Invalid JSON pointer escape.")
        key = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isascii() and key.isdigit() and str(int(key)) == key and int(key) < len(value):
            value = value[int(key)]
        else:
            raise ValueError("Requested evidence field does not exist.")
    return value


def pack_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """A reversible table: shared values once, varying columns, exact extras.

    Missing keys remain missing, and null/false/zero/empty values remain distinct.
    This performs no natural-language summarization or physical identity merging.
    """
    keys = set.intersection(*(set(record) for record in records)) if records else set()
    shared = {key: records[0][key] for key in sorted(keys)
              if all(canonical_json(record[key]) == canonical_json(records[0][key]) for record in records[1:])}
    columns = sorted(keys - shared.keys())
    return {
        "shared": shared, "columns": columns,
        "rows": [[record[key] for key in columns] for record in records],
        "extras": [{key: value for key, value in record.items() if key not in keys} for record in records],
    }


def unpack_records(table: dict[str, Any]) -> list[dict[str, Any]]:
    return [{**table["shared"], **dict(zip(table["columns"], row)), **extra}
            for row, extra in zip(table["rows"], table["extras"])]


def entity_card(entity: dict[str, Any]) -> dict[str, Any]:
    card = {key: entity[key] for key in (
        "entity_id", "entity_kind", "canonical_name", "last_seen_at", "last_observed_pose",
        "latest_confidence", "freshness", "status", "detail_ref", "available_fields",
        "can_authorize_action", "memory_scope", "standoff_pose",
    ) if key in entity}
    for key in ("source_mission_ids", "source_robot_ids", "evidence_event_ids"):
        values = entity.get(key, [])
        card[key] = values[:4]
        if len(values) > 4:
            card[key + "_omitted"] = len(values) - 4
    attributes = entity.get("attributes") or []
    if attributes and isinstance(attributes[-1], dict):
        card.update({key: attributes[-1][key] for key in (
            "position_status", "grounding", "image_sha256", "confidence_calibrated",
        ) if key in attributes[-1]})
    return card


def bounded_entity_page(data: dict[str, Any], *, max_chars: int, summary_only: bool = False) -> dict[str, Any]:
    """Prefer original values, then reversible table layout, then linked cards."""
    entities = data["entities"]
    base = {**data, "entities": [], "count": 0, "entity_encoding": "records", "details_complete": True}

    def render(records: list[dict[str, Any]], *, summary: bool = False) -> dict[str, Any]:
        value = {**base, "entities": [entity_card(item) for item in records] if summary else records,
                 "count": len(records), "details_complete": not summary}
        end = value["offset"] + len(records)
        value.update(next_offset=end if end < value["total_entities"] else None,
                     truncated=end < value["total_entities"])
        ids = list(dict.fromkeys(source for record in records for source in record.get("evidence_event_ids", [])))
        value.update(evidence_event_ids=ids[:4], evidence_event_ids_omitted=max(0, len(ids) - 4), page_bounded=True)
        total = value["total_entities"]
        value["catalog_coverage"] = {"total": total, "delivered": total, "complete": False,
                                     "first_unread": total, "coverage_kind": "host_delivered_not_model_understood"}
        value["resume_query"] = {"snapshot_id": value["snapshot_id"], "offset": total}
        if end < total:
            value["next_query"] = {"snapshot_id": value["snapshot_id"], "offset": end}
        if not summary and len(records) > 1:
            headers = [{key: item[key] for key in (
                "entity_id", "entity_kind", "canonical_name", "last_seen_at", "last_observed_pose",
                "source_mission_ids", "source_robot_ids", "evidence_event_ids", "image_sha256",
            ) if key in item} for item in map(entity_card, records)]
            packed = {**value, "entities": headers,
                      "entity_encoding": "table-v1", "entity_table": pack_records(records)}
            if len(canonical_json(packed)) < len(canonical_json(value)):
                value = packed
        return value

    # Prefer a complete directory with exact-read links to an arbitrary prefix
    # when the requested records do not all fit but their directory does.
    if entities and not summary_only:
        full, cards = render(entities), render(entities, summary=True)
        if len(canonical_json(full)) <= max_chars:
            return full
        if len(canonical_json(cards)) <= max_chars:
            return cards
    selected: list[dict[str, Any]] = []
    result = render([])
    for entity in entities:
        candidate = render([*selected, entity], summary=summary_only)
        if len(canonical_json(candidate)) > max_chars:
            break
        selected.append(entity)
        result = candidate
    # One huge record must still have an exact-read entry, not a dead-end page.
    if not selected and entities and not summary_only:
        for entity in entities:
            candidate = render([*selected, entity], summary=True)
            if len(canonical_json(candidate)) > max_chars:
                break
            selected.append(entity)
            result = candidate
    if entities and not selected:
        raise ValueError("Memory page metadata exceeds the read budget; use a larger max_chars.")
    return result


class EvidenceReadSnapshots:
    """Durable read continuation, bounded independently of source memory."""

    def __init__(self, path: Path | None, *, max_snapshots: int = 128) -> None:
        self.path = path
        self.max_snapshots = max_snapshots
        self._lock = RLock()
        self._memory: dict[str, tuple[str, dict[str, Any]]] = {}
        self._ranges: dict[tuple[str, str], set[tuple[int, int]]] = {}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("CREATE TABLE IF NOT EXISTS snapshots ("
                           "id TEXT PRIMARY KEY, principal TEXT NOT NULL, descriptor TEXT NOT NULL, "
                           "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))")
        connection.execute("CREATE TABLE IF NOT EXISTS delivered ("
                           "snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE, "
                           "target TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, "
                           "PRIMARY KEY(snapshot_id,target,start,end))")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create(self, principal: str, descriptor: dict[str, Any]) -> str:
        snapshot_id = content_hash({"principal": principal, "descriptor": descriptor})
        if self.path is None:
            with self._lock:
                self._memory.setdefault(snapshot_id, (principal, json.loads(canonical_json(descriptor))))
                while len(self._memory) > self.max_snapshots:
                    oldest = next(iter(self._memory))
                    del self._memory[oldest]
                    self._ranges = {key: value for key, value in self._ranges.items() if key[0] != oldest}
            return snapshot_id
        with self._connect() as connection:
            connection.execute("INSERT OR IGNORE INTO snapshots(id,principal,descriptor) VALUES (?,?,?)",
                               (snapshot_id, principal, canonical_json(descriptor)))
            connection.execute("DELETE FROM snapshots WHERE id IN (SELECT id FROM snapshots "
                               "ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)", (self.max_snapshots,))
        return snapshot_id

    def load(self, snapshot_id: str, principal: str) -> dict[str, Any]:
        if not isinstance(snapshot_id, str) or len(snapshot_id) != 64 or any(c not in "0123456789abcdef" for c in snapshot_id):
            raise ValueError("Invalid memory snapshot_id.")
        if self.path is None:
            with self._lock:
                item = self._memory.get(snapshot_id)
                if item is None or item[0] != principal:
                    raise ValueError("Memory snapshot is unavailable or unauthorized; repeat the original query.")
                descriptor = json.loads(canonical_json(item[1]))
                if content_hash({"principal": principal, "descriptor": descriptor}) != snapshot_id:
                    raise ValueError("Memory snapshot integrity check failed; repeat the original query.")
                return descriptor
        with self._connect() as connection:
            row = connection.execute("SELECT descriptor FROM snapshots WHERE id=? AND principal=?",
                                     (snapshot_id, principal)).fetchone()
        if row is None:
            raise ValueError("Memory snapshot is unavailable or unauthorized; repeat the original query.")
        descriptor = json.loads(row[0])
        if content_hash({"principal": principal, "descriptor": descriptor}) != snapshot_id:
            raise ValueError("Memory snapshot integrity check failed; repeat the original query.")
        return descriptor

    def delivered(self, snapshot_id: str, target: str, start: int, end: int, total: int) -> dict[str, Any]:
        if self.path is None:
            with self._lock:
                if snapshot_id not in self._memory:
                    raise ValueError("Memory snapshot is unavailable; repeat the original query.")
                ranges = self._ranges.setdefault((snapshot_id, target), set())
                ranges.add((start, end))
                rows = sorted(ranges)
        else:
            with self._connect() as connection:
                connection.execute("INSERT OR IGNORE INTO delivered VALUES (?,?,?,?)", (snapshot_id, target, start, end))
                rows = connection.execute("SELECT start,end FROM delivered WHERE snapshot_id=? AND target=? ORDER BY start,end",
                                          (snapshot_id, target)).fetchall()
        covered, right, contiguous = 0, 0, 0
        for left, end in rows:
            covered += max(0, end - max(left, right))
            if left <= contiguous:
                contiguous = max(contiguous, end)
            right = max(right, end)
        return {"total": total, "delivered": covered, "complete": covered >= total,
                "first_unread": min(contiguous, total), "coverage_kind": "host_delivered_not_model_understood"}


def bounded_evidence_read(
    value: Any, *, metadata: dict[str, Any], continuation: dict[str, Any],
    coverage: Callable[[int, int, int], dict[str, Any]],
    field: str = "", offset: int = 0, max_chars: int = 5500,
) -> dict[str, Any]:
    """One exact field/chunk contract for world, chat, task and knowledge reads.

    The host supplies authorized source values, response metadata and a durable
    coverage callback. No summary, filesystem path, or permission is interpreted.
    """
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 2048 <= max_chars <= 64_000:
        raise ValueError("max_chars must be an integer between 2048 and 64000.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("Evidence offset must be a non-negative integer.")
    selected = json_pointer(value, field)
    text = selected if isinstance(selected, str) else canonical_json(selected)
    if offset > len(text):
        raise ValueError("Evidence offset exceeds the selected field length.")
    names = sorted(value) if isinstance(value, dict) else []
    visible_names: list[str] = []
    for name in names:
        if len(visible_names) >= 32 or len(canonical_json([*visible_names, name])) > 512:
            continue
        visible_names.append(name)
    base = {**metadata, "field": field, "encoding": "text" if isinstance(selected, str) else "json",
            "source_sha256": content_hash(value), "field_sha256": content_hash(selected),
            "total_chars": len(text), "offset": offset,
            "available_fields": visible_names}
    if len(visible_names) < len(names):
        base["available_fields_omitted"] = len(names) - len(visible_names)
    cursor = {**continuation, "field": field}

    def excerpt(length: int) -> dict[str, Any]:
        end = offset + length
        result = {**base, "text": text[offset:end], "next_offset": end if end < len(text) else None,
                  "field_coverage": {"total": len(text), "delivered": len(text), "complete": False,
                                     "first_unread": len(text), "newly_delivered": len(text),
                                     "coverage_kind": "host_delivered_not_model_understood"},
                  "record_complete": False, "resume_read": {**cursor, "offset": len(text)}}
        if end < len(text):
            result["next_read"] = {**cursor, "offset": end}
        return result

    low, high = 0, min(len(text) - offset, max_chars)
    while low < high:
        length = (low + high + 1) // 2
        if len(canonical_json(excerpt(length))) <= max_chars:
            low = length
        else:
            high = length - 1
    if (not low and offset < len(text)) or len(canonical_json(excerpt(low))) > max_chars:
        raise ValueError("Evidence metadata exceeds the read budget; use a larger max_chars.")
    result = excerpt(low)
    result["field_coverage"] = coverage(offset, offset + low, len(text))
    result["record_complete"] = not field and result["field_coverage"]["complete"]
    if result["field_coverage"]["complete"]:
        result.pop("resume_read", None)
    else:
        result["resume_read"]["offset"] = result["field_coverage"]["first_unread"]
    return result
