from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any, Callable, Iterator
from uuid import uuid4

from fireclaw_core.agent.loop_checkpoint import (
    AgentLoopCheckpoint,
    JsonlAgentLoopCheckpointStore,
)
from fireclaw_core.monitoring.event_ledger import EventLedger
from fireclaw_core.task.task_queue import (
    JsonlTaskQueue,
    TERMINAL_TASK_STATUSES,
    TaskQueueRecord,
)


class StaleRuntimeStateWrite(RuntimeError):
    """Raised when a caller tries to update an obsolete authoritative revision."""


class ResourceLeaseConflict(RuntimeError):
    """Raised when another operation owns a required robot resource."""

    def __init__(
        self,
        *,
        robot_id: str,
        resource_name: str,
        owner_id: str,
        operation_id: str,
    ) -> None:
        super().__init__(
            f"Robot resource {robot_id}:{resource_name} is held by "
            f"owner={owner_id} operation={operation_id}"
        )
        self.robot_id = robot_id
        self.resource_name = resource_name
        self.owner_id = owner_id
        self.operation_id = operation_id


class ResourceAdmissionRecoveryError(RuntimeError):
    """Raised when a frozen resource-admission gate cannot be recovered safely."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ResourceLease:
    robot_id: str
    resource_name: str
    owner_id: str
    operation_id: str
    generation: int
    acquired_at: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "robot_id": self.robot_id,
            "resource_name": self.resource_name,
            "owner_id": self.owner_id,
            "operation_id": self.operation_id,
            "generation": self.generation,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }


class SqliteAuthoritativeRuntimeStore:
    """Shared SQLite WAL authority for one Robot Gateway.

    JSONL files remain audit/export mirrors. Runtime decisions are made only
    from rows committed in this database.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_seconds: float = 5.0,
        max_page_count: int | None = None,
    ) -> None:
        if (
            isinstance(busy_timeout_seconds, bool)
            or not isinstance(busy_timeout_seconds, (int, float))
            or not math.isfinite(float(busy_timeout_seconds))
            or float(busy_timeout_seconds) < 0
        ):
            raise ValueError(
                "busy_timeout_seconds must be a finite non-negative number"
            )
        if (
            max_page_count is not None
            and (
                isinstance(max_page_count, bool)
                or not isinstance(max_page_count, int)
                or max_page_count <= 0
            )
        ):
            raise ValueError("max_page_count must be a positive integer")
        self.path = Path(path)
        self.busy_timeout_seconds = float(busy_timeout_seconds)
        self.max_page_count = max_page_count
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._audit_lock = threading.RLock()
        self._visibility_lock = threading.RLock()
        self._initialize()
        self.path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_seconds,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            f"PRAGMA busy_timeout = {int(self.busy_timeout_seconds * 1000)}"
        )
        if self.max_page_count is not None:
            connection.execute(
                f"PRAGMA max_page_count = {self.max_page_count}"
            )
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    command TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    ended_at TEXT,
                    dedupe_key TEXT,
                    error TEXT,
                    result_json TEXT,
                    revision INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS tasks_dedupe_idx
                    ON tasks(dedupe_key, status);
                CREATE TABLE IF NOT EXISTS task_transitions (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    task_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_task_idx
                    ON events(task_id, sequence);
                CREATE INDEX IF NOT EXISTS events_session_idx
                    ON events(session_id, sequence);
                CREATE TABLE IF NOT EXISTS loop_checkpoints (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    checkpoint_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS loop_checkpoints_key_idx
                    ON loop_checkpoints(checkpoint_key, sequence);
                CREATE TABLE IF NOT EXISTS authorization_requests (
                    request_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    revision INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS authorization_session_idx
                    ON authorization_requests(session_id, status);
                CREATE TABLE IF NOT EXISTS execution_authorizations (
                    authorization_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS authorization_uses (
                    authorization_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    action_hash TEXT NOT NULL,
                    used_at TEXT NOT NULL,
                    PRIMARY KEY(authorization_id, operation_id),
                    FOREIGN KEY(authorization_id)
                        REFERENCES execution_authorizations(authorization_id)
                );
                CREATE TABLE IF NOT EXISTS resource_leases (
                    robot_id TEXT NOT NULL,
                    resource_name TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY(robot_id, resource_name)
                );
                CREATE TABLE IF NOT EXISTS runtime_flags (
                    key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS resource_admission_recovery_requests (
                    request_id TEXT PRIMARY KEY,
                    robot_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    revision INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS resource_admission_recovery_robot_idx
                    ON resource_admission_recovery_requests(robot_id, status);
                CREATE TABLE IF NOT EXISTS runtime_secrets (
                    name TEXT PRIMARY KEY,
                    value BLOB NOT NULL
                );
                """
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        active = getattr(self._local, "connection", None)
        if active is not None:
            self._local.depth += 1
            try:
                yield active
            finally:
                self._local.depth -= 1
            return

        with self._visibility_lock:
            connection = self._connect()
            self._local.connection = connection
            self._local.depth = 1
            self._local.after_commit = []
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
                callbacks = list(self._local.after_commit)
            except Exception:
                connection.rollback()
                raise
            finally:
                self._local.connection = None
                self._local.depth = 0
                self._local.after_commit = []
                connection.close()
            for callback in callbacks:
                callback()

    def after_commit(self, callback: Callable[[], None]) -> None:
        if getattr(self._local, "connection", None) is None:
            callback()
            return
        self._local.after_commit.append(callback)

    def read(self, query: str, parameters: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        active = getattr(self._local, "connection", None)
        if active is not None:
            return list(active.execute(query, parameters))
        with self._visibility_lock:
            with self._connect() as connection:
                return list(connection.execute(query, parameters))

    def append_audit_jsonl(self, path: Path, payload: dict[str, Any]) -> None:
        encoded = (
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8")
        with self._audit_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("ab") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            path.chmod(0o600)

    def get_or_create_secret(self, name: str, *, size: int = 32) -> bytes:
        if not name.strip():
            raise ValueError("runtime secret name must not be empty")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT value FROM runtime_secrets WHERE name = ?",
                (name,),
            ).fetchone()
            if row is not None:
                return bytes(row["value"])
            value = secrets.token_bytes(size)
            connection.execute(
                "INSERT INTO runtime_secrets(name, value) VALUES (?, ?)",
                (name, value),
            )
            return value

    def set_flag(self, key: str, payload: dict[str, Any]) -> int:
        encoded = _json(payload)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT revision FROM runtime_flags WHERE key = ?",
                (key,),
            ).fetchone()
            revision = int(row["revision"]) + 1 if row is not None else 1
            connection.execute(
                """
                INSERT INTO runtime_flags(key, payload_json, revision)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    revision = excluded.revision
                """,
                (key, encoded, revision),
            )
            return revision

    def get_flag(self, key: str) -> dict[str, Any] | None:
        rows = self.read(
            "SELECT payload_json FROM runtime_flags WHERE key = ?",
            (key,),
        )
        return _object(rows[0]["payload_json"]) if rows else None

    def create_authorization_request(self, payload: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO authorization_requests(
                    request_id, session_id, task_id, status,
                    payload_json, revision
                ) VALUES (?, ?, ?, ?, ?, 1)
                """,
                (
                    str(payload["request_id"]),
                    str(payload["session_id"]),
                    str(payload["task_id"]),
                    str(payload.get("status") or "pending"),
                    _json(payload),
                ),
            )

    def pending_authorization_request(
        self,
        session_id: str,
    ) -> dict[str, Any] | None:
        rows = self.read(
            """
            SELECT payload_json
            FROM authorization_requests
            WHERE session_id = ? AND status = 'pending'
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (session_id,),
        )
        return _object(rows[0]["payload_json"]) if rows else None

    def pending_authorization_request_for_task(
        self,
        task_id: str,
    ) -> dict[str, Any] | None:
        rows = self.read(
            """
            SELECT payload_json
            FROM authorization_requests
            WHERE task_id = ? AND status = 'pending'
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (task_id,),
        )
        return _object(rows[0]["payload_json"]) if rows else None

    def resolve_authorization_request(
        self,
        request_id: str,
        *,
        status: str,
        decided_by: dict[str, Any],
        decided_at: str,
        expected_revision: int = 1,
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT payload_json, revision, status
                FROM authorization_requests
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Authorization request not found: {request_id}")
            if int(row["revision"]) != expected_revision or row["status"] != "pending":
                raise StaleRuntimeStateWrite(
                    "Authorization request changed before the decision was committed"
                )
            payload = _object(row["payload_json"])
            payload.update(
                {
                    "status": status,
                    "decided_by": dict(decided_by),
                    "decided_at": decided_at,
                }
            )
            connection.execute(
                """
                UPDATE authorization_requests
                SET status = ?, payload_json = ?, revision = revision + 1
                WHERE request_id = ? AND revision = ?
                """,
                (status, _json(payload), request_id, expected_revision),
            )
            return payload

    def persist_execution_authorization(self, payload: dict[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO execution_authorizations(
                    authorization_id, status, payload_json, revision
                ) VALUES (?, 'active', ?, 1)
                """,
                (str(payload["authorization_id"]), _json(payload)),
            )

    def record_authorization_use(
        self,
        *,
        authorization_id: str,
        operation_id: str,
        action_hash: str,
        used_at: str,
    ) -> bool:
        """Consume one authorized physical operation before its side effect.

        A repeated operation id fails closed even when its action hash is
        unchanged. Physical effects are not assumed to be idempotent; crash
        recovery must reconcile the prepared operation instead of replaying it.
        """

        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT action_hash
                FROM authorization_uses
                WHERE authorization_id = ? AND operation_id = ?
                """,
                (authorization_id, operation_id),
            ).fetchone()
            if row is not None:
                return False
            auth = connection.execute(
                """
                SELECT status
                FROM execution_authorizations
                WHERE authorization_id = ?
                """,
                (authorization_id,),
            ).fetchone()
            if auth is None or auth["status"] != "active":
                return False
            connection.execute(
                """
                INSERT INTO authorization_uses(
                    authorization_id, operation_id, action_hash, used_at
                ) VALUES (?, ?, ?, ?)
                """,
                (authorization_id, operation_id, action_hash, used_at),
            )
            return True


class SqliteTaskQueue:
    def __init__(
        self,
        store: SqliteAuthoritativeRuntimeStore,
        *,
        audit_path: str | Path,
    ) -> None:
        self.store = store
        self.path = Path(audit_path)
        self._import_legacy()

    def _import_legacy(self) -> None:
        if self.store.read("SELECT task_id FROM tasks LIMIT 1") or not self.path.exists():
            return
        for record in JsonlTaskQueue(self.path).list_records():
            self._insert_imported(record)

    def _insert_imported(self, record: TaskQueueRecord) -> None:
        payload = record.to_dict()
        with self.store.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO tasks(
                    task_id, session_id, command, status, created_at,
                    started_at, ended_at, dedupe_key, error, result_json,
                    revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                _task_values(record, revision=False),
            )
            connection.execute(
                """
                INSERT INTO task_transitions(task_id, revision, payload_json)
                VALUES (?, 1, ?)
                """,
                (record.task_id, _json(payload)),
            )

    def create(
        self,
        *,
        task_id: str,
        session_id: str,
        command: str,
        created_at: str,
        dedupe_key: str | None = None,
    ) -> TaskQueueRecord:
        record = TaskQueueRecord(
            task_id=task_id,
            session_id=session_id,
            command=command,
            status="accepted",
            created_at=created_at,
            dedupe_key=dedupe_key,
        )
        with self.store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO tasks(
                    task_id, session_id, command, status, created_at,
                    started_at, ended_at, dedupe_key, error, result_json,
                    revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                _task_values(record, revision=False),
            )
            connection.execute(
                """
                INSERT INTO task_transitions(task_id, revision, payload_json)
                VALUES (?, 1, ?)
                """,
                (task_id, _json(record.to_dict())),
            )
            self.store.after_commit(
                lambda: self.store.append_audit_jsonl(
                    self.path,
                    record.to_dict(),
                )
            )
        return record

    def update(
        self,
        task_id: str,
        *,
        status: str,
        started_at: str | None = None,
        ended_at: str | None = None,
        error: str | None = None,
        result: dict[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> TaskQueueRecord:
        with self.store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task queue record not found: {task_id}")
            current_revision = int(row["revision"])
            if (
                expected_revision is not None
                and expected_revision != current_revision
            ):
                raise StaleRuntimeStateWrite(
                    f"Task {task_id} revision changed before update"
                )
            current = _task_record(row)
            if current.is_terminal and status != current.status:
                raise StaleRuntimeStateWrite(
                    f"Task {task_id} is already terminal: {current.status}"
                )
            record = TaskQueueRecord(
                task_id=current.task_id,
                session_id=current.session_id,
                command=current.command,
                status=status,
                created_at=current.created_at,
                started_at=(
                    started_at if started_at is not None else current.started_at
                ),
                ended_at=ended_at if ended_at is not None else current.ended_at,
                dedupe_key=current.dedupe_key,
                error=error if error is not None else current.error,
                result=result if result is not None else current.result,
            )
            revision = current_revision + 1
            changed = connection.execute(
                """
                UPDATE tasks SET
                    status = ?, started_at = ?, ended_at = ?,
                    error = ?, result_json = ?, revision = ?
                WHERE task_id = ? AND revision = ?
                """,
                (
                    record.status,
                    record.started_at,
                    record.ended_at,
                    record.error,
                    _json(record.result) if record.result is not None else None,
                    revision,
                    task_id,
                    current_revision,
                ),
            )
            if changed.rowcount != 1:
                raise StaleRuntimeStateWrite(
                    f"Task {task_id} changed during update"
                )
            connection.execute(
                """
                INSERT INTO task_transitions(task_id, revision, payload_json)
                VALUES (?, ?, ?)
                """,
                (task_id, revision, _json(record.to_dict())),
            )
            self.store.after_commit(
                lambda: self.store.append_audit_jsonl(
                    self.path,
                    record.to_dict(),
                )
            )
            return record

    def revision(self, task_id: str) -> int | None:
        rows = self.store.read(
            "SELECT revision FROM tasks WHERE task_id = ?",
            (task_id,),
        )
        return int(rows[0]["revision"]) if rows else None

    def get(self, task_id: str) -> TaskQueueRecord | None:
        rows = self.store.read(
            "SELECT * FROM tasks WHERE task_id = ?",
            (task_id,),
        )
        return _task_record(rows[0]) if rows else None

    def list_records(self) -> list[TaskQueueRecord]:
        return [
            _task_record(row)
            for row in self.store.read(
                "SELECT * FROM tasks ORDER BY rowid"
            )
        ]

    def find_non_terminal_by_dedupe_key(
        self,
        dedupe_key: str | None,
    ) -> TaskQueueRecord | None:
        if not dedupe_key:
            return None
        placeholders = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
        rows = self.store.read(
            f"""
            SELECT * FROM tasks
            WHERE dedupe_key = ? AND status NOT IN ({placeholders})
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (dedupe_key, *sorted(TERMINAL_TASK_STATUSES)),
        )
        return _task_record(rows[0]) if rows else None

    def mark_non_terminal_lost(
        self,
        *,
        ended_at: str,
        error: str,
    ) -> list[TaskQueueRecord]:
        lost: list[TaskQueueRecord] = []
        for record in self.list_records():
            if not record.is_terminal:
                lost.append(
                    self.update(
                        record.task_id,
                        status="lost",
                        ended_at=ended_at,
                        error=error,
                    )
                )
        return lost

    def compact(self, keep_terminal: int = 100) -> int:
        terminal = [record for record in self.list_records() if record.is_terminal]
        terminal.sort(key=lambda record: record.created_at)
        remove = terminal[: max(0, len(terminal) - keep_terminal)]
        if not remove:
            return 0
        with self.store.transaction() as connection:
            for record in remove:
                connection.execute(
                    "DELETE FROM task_transitions WHERE task_id = ?",
                    (record.task_id,),
                )
                connection.execute(
                    "DELETE FROM tasks WHERE task_id = ?",
                    (record.task_id,),
                )
        return len(remove)

    def summary(self) -> dict[str, Any]:
        records = self.list_records()
        active = [record for record in records if not record.is_terminal]
        return {
            "task_count": len(records),
            "active_task_count": len(active),
            "terminal_task_count": len(records) - len(active),
            "active_tasks": [record.to_dict() for record in active],
        }


class SqliteEventLedger:
    def __init__(
        self,
        store: SqliteAuthoritativeRuntimeStore,
        *,
        audit_path: str | Path,
    ) -> None:
        self.store = store
        self.path = Path(audit_path)
        self._import_legacy()

    def _import_legacy(self) -> None:
        if self.store.read("SELECT event_id FROM events LIMIT 1") or not self.path.exists():
            return
        for event in EventLedger(self.path).list_events():
            with self.store.transaction() as connection:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO events(
                        event_id, task_id, session_id, type,
                        timestamp, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(event.get("event_id") or f"evt-{uuid4().hex}"),
                        str(event.get("task_id") or ""),
                        str(event.get("session_id") or ""),
                        str(event.get("type") or ""),
                        str(event.get("timestamp") or ""),
                        _json(
                            event.get("payload")
                            if isinstance(event.get("payload"), dict)
                            else {}
                        ),
                    ),
                )

    def append(
        self,
        *,
        task_id: str,
        session_id: str,
        type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        event = {
            "event_id": f"evt-{uuid4().hex}",
            "task_id": task_id,
            "session_id": session_id,
            "type": type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": dict(payload),
        }
        with self.store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO events(
                    event_id, task_id, session_id, type,
                    timestamp, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event["event_id"],
                    task_id,
                    session_id,
                    type,
                    event["timestamp"],
                    _json(event["payload"]),
                ),
            )
            self.store.after_commit(
                lambda: self.store.append_audit_jsonl(self.path, event)
            )
        return event

    def list_events(self) -> list[dict[str, Any]]:
        return [_event(row) for row in self.store.read("SELECT * FROM events ORDER BY sequence")]

    def events_for_task(self, task_id: str) -> list[dict[str, Any]]:
        return [
            _event(row)
            for row in self.store.read(
                "SELECT * FROM events WHERE task_id = ? ORDER BY sequence",
                (task_id,),
            )
        ]

    def latest_events(
        self,
        *,
        limit: int = 20,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        if session_id is None:
            rows = self.store.read(
                "SELECT * FROM events ORDER BY sequence DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = self.store.read(
                """
                SELECT * FROM events
                WHERE session_id = ?
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (session_id, limit),
            )
        return [_event(row) for row in rows]


class SqliteAgentLoopCheckpointStore:
    def __init__(
        self,
        store: SqliteAuthoritativeRuntimeStore,
        *,
        audit_path: str | Path,
    ) -> None:
        self.store = store
        self.path = Path(audit_path)
        self._import_legacy()

    def _import_legacy(self) -> None:
        if (
            self.store.read("SELECT checkpoint_key FROM loop_checkpoints LIMIT 1")
            or not self.path.exists()
        ):
            return
        for checkpoint in JsonlAgentLoopCheckpointStore(
            self.path
        ).latest_by_key().values():
            with self.store.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO loop_checkpoints(checkpoint_key, payload_json)
                    VALUES (?, ?)
                    """,
                    (checkpoint.checkpoint_key, _json(checkpoint.to_dict())),
                )

    def append(self, checkpoint: AgentLoopCheckpoint) -> None:
        payload = checkpoint.to_dict()
        with self.store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO loop_checkpoints(checkpoint_key, payload_json)
                VALUES (?, ?)
                """,
                (checkpoint.checkpoint_key, _json(payload)),
            )
            self.store.after_commit(
                lambda: self.store.append_audit_jsonl(self.path, payload)
            )

    def latest(self, checkpoint_key: str) -> AgentLoopCheckpoint | None:
        rows = self.store.read(
            """
            SELECT payload_json FROM loop_checkpoints
            WHERE checkpoint_key = ?
            ORDER BY sequence DESC
            LIMIT 1
            """,
            (checkpoint_key,),
        )
        return (
            AgentLoopCheckpoint.from_dict(_object(rows[0]["payload_json"]))
            if rows
            else None
        )

    def latest_by_key(self) -> dict[str, AgentLoopCheckpoint]:
        result: dict[str, AgentLoopCheckpoint] = {}
        for row in self.store.read(
            "SELECT checkpoint_key, payload_json FROM loop_checkpoints ORDER BY sequence"
        ):
            result[str(row["checkpoint_key"])] = AgentLoopCheckpoint.from_dict(
                _object(row["payload_json"])
            )
        return result

    def recoverable(self) -> dict[str, AgentLoopCheckpoint]:
        return {
            key: checkpoint
            for key, checkpoint in self.latest_by_key().items()
            if checkpoint.is_recoverable
        }


class SqliteResourceLeaseManager:
    def __init__(self, store: SqliteAuthoritativeRuntimeStore) -> None:
        self.store = store

    def acquire(
        self,
        *,
        robot_id: str,
        resource_names: tuple[str, ...],
        owner_id: str,
        operation_id: str,
        ttl_seconds: float,
    ) -> tuple[ResourceLease, ...]:
        resources = tuple(sorted(set(resource_names)))
        if not resources:
            return ()
        if not robot_id.strip() or not owner_id.strip() or not operation_id.strip():
            raise ValueError("resource lease identity must be complete")
        now = datetime.now(timezone.utc)
        acquired_at = now.isoformat()
        expires_at = (
            now + timedelta(seconds=max(1.0, ttl_seconds))
        ).isoformat()
        leases: list[ResourceLease] = []
        with self.store.transaction() as connection:
            flag = connection.execute(
                "SELECT payload_json FROM runtime_flags WHERE key = 'resource_admission'"
            ).fetchone()
            if flag is not None and _object(flag["payload_json"]).get("closed"):
                raise ResourceLeaseConflict(
                    robot_id=robot_id,
                    resource_name="resource_admission",
                    owner_id="emergency-stop",
                    operation_id="emergency-stop",
                )
            for resource_name in resources:
                row = connection.execute(
                    """
                    SELECT * FROM resource_leases
                    WHERE robot_id = ? AND resource_name = ?
                    """,
                    (robot_id, resource_name),
                ).fetchone()
                generation = 1
                if row is not None:
                    current = _resource_lease(row)
                    if (
                        current.owner_id == owner_id
                        and current.operation_id == operation_id
                        and datetime.fromisoformat(current.expires_at) > now
                    ):
                        generation = current.generation
                    elif datetime.fromisoformat(current.expires_at) > now:
                        raise ResourceLeaseConflict(
                            robot_id=robot_id,
                            resource_name=resource_name,
                            owner_id=current.owner_id,
                            operation_id=current.operation_id,
                        )
                    else:
                        generation = current.generation + 1
                lease = ResourceLease(
                    robot_id=robot_id,
                    resource_name=resource_name,
                    owner_id=owner_id,
                    operation_id=operation_id,
                    generation=generation,
                    acquired_at=acquired_at,
                    expires_at=expires_at,
                )
                connection.execute(
                    """
                    INSERT INTO resource_leases(
                        robot_id, resource_name, owner_id, operation_id,
                        generation, acquired_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(robot_id, resource_name) DO UPDATE SET
                        owner_id = excluded.owner_id,
                        operation_id = excluded.operation_id,
                        generation = excluded.generation,
                        acquired_at = excluded.acquired_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        lease.robot_id,
                        lease.resource_name,
                        lease.owner_id,
                        lease.operation_id,
                        lease.generation,
                        lease.acquired_at,
                        lease.expires_at,
                    ),
                )
                leases.append(lease)
        return tuple(leases)

    def release(
        self,
        *,
        robot_id: str,
        owner_id: str,
        operation_id: str,
        resource_names: tuple[str, ...] | None = None,
        generations: dict[str, int] | None = None,
    ) -> int:
        with self.store.transaction() as connection:
            if generations is not None:
                released = 0
                selected = (
                    set(resource_names)
                    if resource_names is not None
                    else set(generations)
                )
                for resource_name in sorted(selected):
                    generation = generations.get(resource_name)
                    if generation is None:
                        continue
                    result = connection.execute(
                        """
                        DELETE FROM resource_leases
                        WHERE robot_id = ? AND resource_name = ?
                          AND owner_id = ? AND operation_id = ?
                          AND generation = ?
                        """,
                        (
                            robot_id,
                            resource_name,
                            owner_id,
                            operation_id,
                            generation,
                        ),
                    )
                    released += int(result.rowcount)
                return released
            parameters: list[Any] = [robot_id, owner_id, operation_id]
            resource_clause = ""
            if resource_names:
                names = tuple(sorted(set(resource_names)))
                resource_clause = (
                    " AND resource_name IN ("
                    + ",".join("?" for _ in names)
                    + ")"
                )
                parameters.extend(names)
            result = connection.execute(
                """
                DELETE FROM resource_leases
                WHERE robot_id = ? AND owner_id = ? AND operation_id = ?
                """
                + resource_clause,
                tuple(parameters),
            )
            return int(result.rowcount)

    def active(self, *, robot_id: str | None = None) -> list[ResourceLease]:
        now = datetime.now(timezone.utc).isoformat()
        if robot_id is None:
            rows = self.store.read(
                """
                SELECT * FROM resource_leases
                WHERE expires_at > ?
                ORDER BY robot_id, resource_name
                """,
                (now,),
            )
        else:
            rows = self.store.read(
                """
                SELECT * FROM resource_leases
                WHERE robot_id = ? AND expires_at > ?
                ORDER BY resource_name
                """,
                (robot_id, now),
            )
        return [_resource_lease(row) for row in rows]

    def close_admission(
        self,
        *,
        reason: str | None,
        task_id: str,
        closed_at: str,
        source: str = "runtime_failure",
    ) -> int:
        if source not in {"runtime_failure", "operator_emergency"}:
            raise ValueError("invalid resource admission freeze source")
        with self.store.transaction() as connection:
            previous = self.admission_state()
            operator_stop = previous.get("closed") and (
                previous.get("source") == "operator_emergency"
                or str(previous.get("task_id") or "").startswith("emergency-")
            )
            payload = {
                "closed": True,
                "reason": reason,
                "task_id": task_id,
                "closed_at": closed_at,
                "source": source,
            }
            if operator_stop and source != "operator_emergency":
                # Cancellation/lost callbacks may arrive after an operator
                # stop. They must not turn it into an auto-recoverable fault.
                payload = {**previous, "source": "operator_emergency"}
            revision = self.store.set_flag(
                "resource_admission",
                payload,
            )
            self._supersede_pending_recovery_requests(
                connection=connection,
                superseded_at=closed_at,
                reason="resource_admission_reclosed",
            )
            return revision

    def admission_state(self) -> dict[str, Any]:
        return self.store.get_flag("resource_admission") or {"closed": False}

    def has_unrecovered_operator_stop(self) -> bool:
        # Older versions could overwrite the freeze flag in a late lost
        # callback. The committed event order retains the operator's intent.
        rows = self.store.read(
            "SELECT type FROM events WHERE type IN "
            "('emergency_stop.activated', 'resource_admission.recovered') "
            "ORDER BY sequence DESC LIMIT 1"
        )
        return bool(rows and rows[0]["type"] == "emergency_stop.activated")

    def admission_snapshot(self) -> dict[str, Any]:
        rows = self.store.read(
            "SELECT payload_json, revision FROM runtime_flags WHERE key = ?",
            ("resource_admission",),
        )
        if not rows:
            return {"closed": False, "revision": 0}
        return {
            **_object(rows[0]["payload_json"]),
            "revision": int(rows[0]["revision"]),
        }

    def create_recovery_request(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        request_id = str(payload.get("request_id") or "").strip()
        robot_id = str(payload.get("robot_id") or "").strip()
        requested_at = str(payload.get("requested_at") or "").strip()
        expires_at = str(payload.get("expires_at") or "").strip()
        confirmation_phrase = str(
            payload.get("confirmation_phrase") or ""
        ).strip()
        if not all(
            (request_id, robot_id, requested_at, expires_at, confirmation_phrase)
        ):
            raise ValueError("resource admission recovery identity is incomplete")
        try:
            requested_time = datetime.fromisoformat(requested_at)
            expiry_time = datetime.fromisoformat(expires_at)
        except ValueError as exc:
            raise ValueError(
                "resource admission recovery timestamps are invalid"
            ) from exc
        if (
            requested_time.tzinfo is None
            or expiry_time.tzinfo is None
            or expiry_time <= requested_time
        ):
            raise ValueError(
                "resource admission recovery expiry must follow its request"
            )

        with self.store.transaction() as connection:
            flag = connection.execute(
                """
                SELECT payload_json, revision FROM runtime_flags
                WHERE key = 'resource_admission'
                """
            ).fetchone()
            if flag is None or not _object(flag["payload_json"]).get("closed"):
                raise ResourceAdmissionRecoveryError(
                    "resource_admission_not_frozen",
                    "Resource admission is not frozen.",
                )
            self._supersede_pending_recovery_requests(
                connection=connection,
                robot_id=robot_id,
                superseded_at=requested_at,
                reason="newer_recovery_request",
            )
            request = {
                **dict(payload),
                "request_id": request_id,
                "robot_id": robot_id,
                "status": "pending",
                "requested_at": requested_at,
                "expires_at": expires_at,
                "confirmation_phrase": confirmation_phrase,
                "frozen_admission": {
                    **_object(flag["payload_json"]),
                    "revision": int(flag["revision"]),
                },
            }
            connection.execute(
                """
                INSERT INTO resource_admission_recovery_requests(
                    request_id, robot_id, status, requested_at,
                    expires_at, payload_json, revision
                ) VALUES (?, ?, 'pending', ?, ?, ?, 1)
                """,
                (
                    request_id,
                    robot_id,
                    requested_at,
                    expires_at,
                    _json(request),
                ),
            )
            return request

    def recovery_request(self, request_id: str) -> dict[str, Any] | None:
        rows = self.store.read(
            """
            SELECT payload_json, revision
            FROM resource_admission_recovery_requests
            WHERE request_id = ?
            """,
            (request_id,),
        )
        if not rows:
            return None
        return {
            **_object(rows[0]["payload_json"]),
            "revision": int(rows[0]["revision"]),
        }

    def pending_recovery_request(
        self,
        *,
        robot_id: str,
    ) -> dict[str, Any] | None:
        rows = self.store.read(
            """
            SELECT payload_json, revision
            FROM resource_admission_recovery_requests
            WHERE robot_id = ? AND status = 'pending'
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (robot_id,),
        )
        if not rows:
            return None
        return {
            **_object(rows[0]["payload_json"]),
            "revision": int(rows[0]["revision"]),
        }

    def expire_recovery_request(
        self,
        *,
        request_id: str,
        expired_at: str,
    ) -> dict[str, Any]:
        with self.store.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM resource_admission_recovery_requests
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_not_found",
                    "Resource admission recovery request was not found.",
                )
            payload = _object(row["payload_json"])
            if row["status"] != "pending":
                return {
                    **payload,
                    "revision": int(row["revision"]),
                    "transitioned": False,
                }
            expired_time = datetime.fromisoformat(expired_at)
            deadline = datetime.fromisoformat(str(row["expires_at"]))
            if expired_time < deadline:
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_not_expired",
                    "Resource admission recovery request has not expired.",
                )
            self._set_recovery_request_status(
                connection,
                row=row,
                payload=payload,
                status="expired",
                changed_at=expired_at,
                reason="confirmation_deadline_elapsed",
            )
            return {
                **payload,
                "status": "expired",
                "expired_at": expired_at,
                "expired_reason": "confirmation_deadline_elapsed",
                "revision": int(row["revision"]) + 1,
                "transitioned": True,
            }

    def recover_admission(
        self,
        *,
        request_id: str,
        confirmation_phrase: str,
        confirmed_by: dict[str, Any],
        confirmed_at: str,
        stop_evidence: dict[str, Any],
    ) -> dict[str, Any]:
        with self.store.transaction() as connection:
            row = connection.execute(
                """
                SELECT robot_id, status, expires_at, payload_json, revision
                FROM resource_admission_recovery_requests
                WHERE request_id = ?
                """,
                (request_id,),
            ).fetchone()
            if row is None:
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_not_found",
                    "Resource admission recovery request was not found.",
                )
            if row["status"] != "pending":
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_not_pending",
                    "Resource admission recovery request is no longer pending.",
                )
            request = _object(row["payload_json"])
            if datetime.fromisoformat(confirmed_at) >= datetime.fromisoformat(
                str(row["expires_at"])
            ):
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_expired",
                    "Resource admission recovery request has expired.",
                )
            expected_phrase = str(request.get("confirmation_phrase") or "")
            if not expected_phrase or not secrets.compare_digest(
                confirmation_phrase,
                expected_phrase,
            ):
                raise ResourceAdmissionRecoveryError(
                    "recovery_confirmation_mismatch",
                    "Resource admission recovery confirmation does not match.",
                )

            flag = connection.execute(
                """
                SELECT payload_json, revision FROM runtime_flags
                WHERE key = 'resource_admission'
                """
            ).fetchone()
            frozen = request.get("frozen_admission")
            expected_flag_revision = (
                int(frozen.get("revision", -1))
                if isinstance(frozen, dict)
                else -1
            )
            if (
                flag is None
                or not _object(flag["payload_json"]).get("closed")
                or int(flag["revision"]) != expected_flag_revision
            ):
                raise ResourceAdmissionRecoveryError(
                    "resource_admission_changed",
                    "Resource admission changed after the recovery request.",
                )

            robot_id = str(row["robot_id"])
            active_lease = connection.execute(
                """
                SELECT resource_name, owner_id, operation_id
                FROM resource_leases
                WHERE robot_id = ? AND expires_at > ?
                ORDER BY resource_name
                LIMIT 1
                """,
                (robot_id, confirmed_at),
            ).fetchone()
            if active_lease is not None:
                raise ResourceAdmissionRecoveryError(
                    "resource_lease_still_active",
                    "A robot resource lease is still active.",
                )
            self._validate_stop_evidence(
                stop_evidence,
                robot_id=robot_id,
                confirmed_at=confirmed_at,
            )

            previous_flag = _object(flag["payload_json"])
            opened = {
                "closed": False,
                "recovered_at": confirmed_at,
                "recovery_request_id": request_id,
                "recovered_by": dict(confirmed_by),
                "previous_freeze": previous_flag,
            }
            flag_update = connection.execute(
                """
                UPDATE runtime_flags
                SET payload_json = ?, revision = revision + 1
                WHERE key = 'resource_admission' AND revision = ?
                """,
                (_json(opened), expected_flag_revision),
            )
            if flag_update.rowcount != 1:
                raise ResourceAdmissionRecoveryError(
                    "resource_admission_changed",
                    "Resource admission changed before recovery committed.",
                )

            resolved = {
                **request,
                "status": "confirmed",
                "confirmed_at": confirmed_at,
                "confirmed_by": dict(confirmed_by),
                "confirmation_stop_evidence": dict(stop_evidence),
            }
            request_update = connection.execute(
                """
                UPDATE resource_admission_recovery_requests
                SET status = 'confirmed', payload_json = ?, revision = revision + 1
                WHERE request_id = ? AND status = 'pending' AND revision = ?
                """,
                (_json(resolved), request_id, int(row["revision"])),
            )
            if request_update.rowcount != 1:
                raise ResourceAdmissionRecoveryError(
                    "recovery_request_changed",
                    "Resource admission recovery request changed before commit.",
                )
            return {
                **resolved,
                "admission": {
                    **opened,
                    "revision": expected_flag_revision + 1,
                },
            }

    def recover_simulation_admission(
        self,
        *,
        robot_id: str,
        runtime_mode: str,
        expected_revision: int,
        runtime_instance: dict[str, Any],
        stop_evidence: dict[str, Any],
        recovered_at: str,
    ) -> dict[str, Any]:
        """Atomically retire an old simulation generation, without replaying it.

        This is an internal startup policy, not an operator confirmation bypass
        exposed through HTTP. Real mode and operator emergency stops are never
        eligible. Active leases created in the new instance remain blockers.
        """

        from fireclaw_core.safety.simulation_restart import validate_simulation_restart

        if runtime_mode != "simulation":
            raise ResourceAdmissionRecoveryError(
                "simulation_recovery_mode_required", "Automatic recovery requires simulation mode."
            )
        with self.store.transaction() as connection:
            frozen = self.admission_snapshot()
            if frozen["revision"] != expected_revision:
                raise ResourceAdmissionRecoveryError(
                    "resource_admission_changed", "Resource admission changed during startup checks."
                )
            if self.has_unrecovered_operator_stop():
                raise ResourceAdmissionRecoveryError(
                    "freeze_requires_manual_recovery", "An operator emergency stop still requires manual recovery."
                )
            try:
                started = validate_simulation_restart(
                    runtime_instance, robot_id=robot_id, admission=frozen,
                    now=datetime.fromisoformat(recovered_at),
                )
            except ValueError as exc:
                raise ResourceAdmissionRecoveryError(str(exc), str(exc)) from exc
            self._validate_stop_evidence(
                stop_evidence, robot_id=robot_id, confirmed_at=recovered_at,
            )
            if stop_evidence.get("gateway_active_task_ids") or stop_evidence.get("active_leases"):
                raise ResourceAdmissionRecoveryError(
                    "simulation_resources_still_active", "New simulation resources are still active."
                )
            rows = connection.execute(
                "SELECT * FROM resource_leases WHERE robot_id = ? AND expires_at > ?",
                (robot_id, recovered_at),
            ).fetchall()
            leases = [_resource_lease(row) for row in rows]
            if any(datetime.fromisoformat(lease.acquired_at) >= started for lease in leases):
                raise ResourceAdmissionRecoveryError(
                    "resource_lease_still_active", "A resource lease belongs to the new runtime."
                )
            # Preserve the rows so acquire() advances the generation and stale
            # releases cannot affect a newly acquired resource.
            for lease in leases:
                connection.execute(
                    "UPDATE resource_leases SET expires_at = ? WHERE robot_id = ? AND resource_name = ?",
                    (recovered_at, robot_id, lease.resource_name),
                )
            opened = {
                "closed": False,
                "recovered_at": recovered_at,
                "recovered_by": {"source": "simulation_startup", "role": "system"},
                "recovery_mode": "simulation_restart",
                "runtime_instance": runtime_instance,
                "previous_freeze": frozen,
            }
            updated = connection.execute(
                "UPDATE runtime_flags SET payload_json = ?, revision = revision + 1 "
                "WHERE key = 'resource_admission' AND revision = ?",
                (_json(opened), expected_revision),
            )
            if updated.rowcount != 1:
                raise ResourceAdmissionRecoveryError(
                    "resource_admission_changed", "Resource admission changed before recovery committed."
                )
            self._supersede_pending_recovery_requests(
                connection=connection, superseded_at=recovered_at,
                reason="simulation_runtime_restarted", robot_id=robot_id,
            )
            return {
                "admission": {**opened, "revision": expected_revision + 1},
                "retired_leases": [lease.to_dict() for lease in leases],
            }

    def _validate_stop_evidence(
        self,
        evidence: dict[str, Any],
        *,
        robot_id: str,
        confirmed_at: str,
    ) -> None:
        if evidence.get("status") != "stopped":
            raise ResourceAdmissionRecoveryError(
                "stop_evidence_not_confirmed",
                "Trusted stop evidence does not confirm a stopped runtime.",
            )
        if str(evidence.get("robot_id") or "") != robot_id:
            raise ResourceAdmissionRecoveryError(
                "stop_evidence_robot_mismatch",
                "Trusted stop evidence belongs to another robot.",
            )
        try:
            observed_at = datetime.fromisoformat(str(evidence["observed_at"]))
            expires_at = datetime.fromisoformat(str(evidence["expires_at"]))
            confirmed = datetime.fromisoformat(confirmed_at)
        except (KeyError, TypeError, ValueError) as exc:
            raise ResourceAdmissionRecoveryError(
                "stop_evidence_invalid",
                "Trusted stop evidence timestamps are invalid.",
            ) from exc
        if observed_at > confirmed or expires_at <= confirmed:
            raise ResourceAdmissionRecoveryError(
                "stop_evidence_stale",
                "Trusted stop evidence is stale or not yet valid.",
            )

    def _supersede_pending_recovery_requests(
        self,
        *,
        connection: sqlite3.Connection,
        superseded_at: str,
        reason: str,
        robot_id: str | None = None,
    ) -> None:
        query = (
            "SELECT * FROM resource_admission_recovery_requests "
            "WHERE status = 'pending'"
        )
        parameters: tuple[Any, ...] = ()
        if robot_id is not None:
            query += " AND robot_id = ?"
            parameters = (robot_id,)
        for row in connection.execute(query, parameters).fetchall():
            payload = _object(row["payload_json"])
            self._set_recovery_request_status(
                connection,
                row=row,
                payload=payload,
                status="superseded",
                changed_at=superseded_at,
                reason=reason,
            )

    @staticmethod
    def _set_recovery_request_status(
        connection: sqlite3.Connection,
        *,
        row: sqlite3.Row,
        payload: dict[str, Any],
        status: str,
        changed_at: str,
        reason: str,
    ) -> None:
        updated = {
            **payload,
            "status": status,
            f"{status}_at": changed_at,
            f"{status}_reason": reason,
        }
        connection.execute(
            """
            UPDATE resource_admission_recovery_requests
            SET status = ?, payload_json = ?, revision = revision + 1
            WHERE request_id = ? AND revision = ?
            """,
            (
                status,
                _json(updated),
                str(row["request_id"]),
                int(row["revision"]),
            ),
        )


def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _object(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("authoritative runtime payload must be an object")
    return parsed


def _task_values(
    record: TaskQueueRecord,
    *,
    revision: bool,
) -> tuple[Any, ...]:
    values: tuple[Any, ...] = (
        record.task_id,
        record.session_id,
        record.command,
        record.status,
        record.created_at,
        record.started_at,
        record.ended_at,
        record.dedupe_key,
        record.error,
        _json(record.result) if record.result is not None else None,
    )
    return (*values, 1) if revision else values


def _task_record(row: sqlite3.Row) -> TaskQueueRecord:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    return TaskQueueRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        command=str(row["command"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        dedupe_key=row["dedupe_key"],
        error=row["error"],
        result=result if isinstance(result, dict) else None,
    )


def _event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "event_id": str(row["event_id"]),
        "task_id": str(row["task_id"]),
        "session_id": str(row["session_id"]),
        "type": str(row["type"]),
        "timestamp": str(row["timestamp"]),
        "payload": _object(row["payload_json"]),
    }


def _resource_lease(row: sqlite3.Row) -> ResourceLease:
    return ResourceLease(
        robot_id=str(row["robot_id"]),
        resource_name=str(row["resource_name"]),
        owner_id=str(row["owner_id"]),
        operation_id=str(row["operation_id"]),
        generation=int(row["generation"]),
        acquired_at=str(row["acquired_at"]),
        expires_at=str(row["expires_at"]),
    )
