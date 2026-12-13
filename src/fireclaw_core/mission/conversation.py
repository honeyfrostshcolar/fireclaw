"""Principal-scoped conversation transcripts, separate from physical task state.

Like OpenClaw's SessionManager, retain original messages and replay a bounded
chronological tail. Mission links let the host join execution evidence without
copying old robot state into a new mission's authoritative snapshot.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import RLock
from typing import Any
from uuid import uuid4

from fireclaw_core.infra.log_redaction import redact_dict
from fireclaw_core.mission.mission_memory import MissionMemoryRecord, MissionMemoryStore
from fireclaw_core.memory.context_sources import ContextSourceReader


def sanitize_conversation_content(content: dict[str, Any]) -> dict[str, Any]:
    """Never replay credentials or one-use action grants as model context."""
    sensitive_keys = {"authorization", "api_key", "password", "secret", "cookie", "token"}

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: "***" if str(key).lower() in sensitive_keys
                or str(key).lower().endswith("_token") else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return clean(redact_dict(content))


class ConversationHistory:
    def __init__(self, path: Path | None = None) -> None:
        # Deliberately not indexed by global mission-memory search. Visibility
        # is the authenticated principal + conversation, never an LLM filter.
        self.store = MissionMemoryStore(path) if path is not None else None
        self._messages: list[MissionMemoryRecord] = []
        self._lock = RLock()

    @staticmethod
    def validate_id(conversation_id: str | None) -> str:
        value = "default" if conversation_id is None else conversation_id
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            raise ValueError("conversation_id must contain 1-128 identifier characters.")
        return value

    @staticmethod
    def _scope(operator_id: str, conversation_id: str) -> str:
        digest = sha256(json.dumps([operator_id, conversation_id]).encode()).hexdigest()
        return f"conversation-{digest}"

    def append(
        self,
        *,
        operator_id: str,
        conversation_id: str,
        role: str,
        content: dict[str, Any],
        planning_session_id: str | None = None,
        mission_id: str | None = None,
    ) -> None:
        if role not in {"user", "assistant", "context"}:
            raise ValueError("Unsupported conversation message role.")
        record = MissionMemoryRecord(
            record_id=uuid4().hex,
            mission_id=self._scope(operator_id, self.validate_id(conversation_id)),
            record_type="conversation_message",
            content={
                "operator_id": operator_id,
                "role": role,
                "content": sanitize_conversation_content(content),
                "planning_session_id": planning_session_id,
                "mission_id": mission_id,
            },
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            if self.store is not None:
                self.store.append(record)
            else:
                self._messages.append(record)

    def records(self, operator_id: str, conversation_id: str) -> list[MissionMemoryRecord]:
        scope = self._scope(operator_id, self.validate_id(conversation_id))
        with self._lock:
            records = (
                self.store.list_records(mission_id=scope)
                if self.store is not None else list(self._messages)
            )
        return [record for record in records if record.mission_id == scope]

    def conversation_for_planning_session(
        self, operator_id: str, session_id: str,
    ) -> str | None:
        # The conversation identifier is stored as data, not derived from a
        # caller-controlled path. Authentication remains part of every lookup.
        with self._lock:
            records = self.store.list_records() if self.store is not None else self._messages[:]
        for record in reversed(records):
            item = record.content
            if item.get("planning_session_id") != session_id:
                continue
            conversation_id = item.get("content", {}).get("conversation_id")
            if isinstance(conversation_id, str) and record.mission_id == self._scope(operator_id, conversation_id):
                return conversation_id
        return None

    def mission_ids(self, operator_id: str, conversation_id: str, *, include_answered: bool = False) -> list[str]:
        result: list[str] = []
        records = self.records(operator_id, conversation_id)
        answered = {
            record.content.get("mission_id") for record in records
            if record.content.get("content", {}).get("status") == "answered"
        }
        for record in records:
            mission_id = record.content.get("mission_id")
            if isinstance(mission_id, str) and (include_answered or mission_id not in answered):
                if mission_id in result:
                    result.remove(mission_id)
                result.append(mission_id)
        return result

    def linked_conversations(self, mission_id: str) -> list[tuple[str, str]]:
        with self._lock:
            records = self.store.list_records() if self.store is not None else self._messages[:]
        result: set[tuple[str, str]] = set()
        for record in records:
            item = record.content
            if item.get("mission_id") != mission_id:
                continue
            operator_id = item.get("operator_id")
            conversation_id = item.get("content", {}).get("conversation_id")
            if isinstance(operator_id, str) and isinstance(conversation_id, str):
                if record.mission_id == self._scope(operator_id, conversation_id):
                    result.add((operator_id, conversation_id))
        return sorted(result)

    def recent(
        self,
        operator_id: str,
        conversation_id: str,
        *,
        limit: int = 12,
        exclude_latest: bool = False,
        source_reader: ContextSourceReader | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("Conversation history limit must be positive.")
        records = self.records(operator_id, conversation_id)
        if exclude_latest:
            records = records[:-1]
        projected = []
        # Newest first for budget admission; the model renderer reverses this
        # back to chronology. Disk records themselves are never truncated.
        for record in reversed(records[-limit:]):
            item = record.to_dict()
            original_ref = source_reader.register(item, kind="conversation_history") if source_reader is not None else None
            item["content"] = dict(record.content)
            item["mission_id"] = record.content.get("mission_id")
            item["content"].pop("operator_id", None)
            encoded = json.dumps(item["content"], ensure_ascii=False)
            if len(encoded) > 5000 and source_reader is None:
                item["content"] = {
                    "role": record.content["role"],
                    "content": encoded[:5000],
                    "truncated": True,
                    "mission_id": record.content.get("mission_id"),
                }
            item["historical_only"] = True
            item["history_omitted_count"] = max(0, len(records) - limit)
            if source_reader is not None:
                item.update(source_ref=original_ref, available_fields=sorted(record.to_dict()), details_complete=False)
                item = source_reader.project(item, kind="conversation_history", max_chars=5000)
            projected.append(item)
        return projected
