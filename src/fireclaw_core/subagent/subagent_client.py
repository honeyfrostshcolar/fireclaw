from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from urllib import request
from urllib.error import HTTPError
from urllib.parse import urlencode

from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.gateway.transport import (
    DEFAULT_GATEWAY_RESPONSE_BYTES,
    GatewayHttpTransport,
    GatewayTlsClientConfig,
    read_bounded_gateway_response,
    validate_gateway_response_limit,
)
from fireclaw_core.subagent.subagent_registry import JsonlSubagentRegistry, TERMINAL_SUBAGENT_STATUSES
from fireclaw_core.task.terminal_outcome import (
    robot_task_status_from_trace,
)


class RobotSubagentClient:
    """Client for a persistent Robot Agent.

    The class name is retained for API compatibility. A Robot Agent is not an
    ephemeral delegated subagent; it is a long-lived robot-side runtime
    coordinated by the Mission Coordinator.
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        api_token: str | None = None,
        registry: JsonlSubagentRegistry | None = None,
        replication_identity: Any | None = None,
        replication_key_provider: Any | None = None,
        tls: GatewayTlsClientConfig | None = None,
        allow_plaintext_loopback: bool = True,
        max_response_bytes: int = DEFAULT_GATEWAY_RESPONSE_BYTES,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.api_token = api_token
        self.registry = registry
        self.replication_identity = replication_identity
        self.replication_key_provider = replication_key_provider
        self.max_response_bytes = validate_gateway_response_limit(
            max_response_bytes
        )
        self._transport = GatewayHttpTransport(
            tls,
            allow_plaintext_loopback=allow_plaintext_loopback,
        )

    def get_state(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        return self._request_json("GET", entry.base_url, "/state")

    def get_health(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        """Read process liveness metadata; this is not robot readiness."""

        return self._request_json("GET", entry.base_url, "/health")

    def get_resource_admission(
        self,
        entry: RobotRegistryEntry,
    ) -> dict[str, Any]:
        return self._request_json(
            "GET",
            entry.base_url,
            "/resource-admission",
        )

    def request_resource_admission_recovery(
        self,
        entry: RobotRegistryEntry,
        *,
        reason: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"reason": reason}
        if session_id is not None:
            payload["session_id"] = session_id
        return self._request_json(
            "POST",
            entry.base_url,
            "/resource-admission/recovery/request",
            payload,
        )

    def confirm_resource_admission_recovery(
        self,
        entry: RobotRegistryEntry,
        *,
        request_id: str,
        confirmation_phrase: str,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            entry.base_url,
            "/resource-admission/recovery/confirm",
            {
                "request_id": request_id,
                "confirmation_phrase": confirmation_phrase,
            },
        )

    def submit_task(
        self,
        entry: RobotRegistryEntry,
        *,
        command: str,
        session_id: str | None = None,
        dedupe_key: str | None = None,
        operator: dict[str, Any] | None = None,
        mission: dict[str, Any] | None = None,
        structured_task: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"command": command}
        if session_id is not None:
            payload["session_id"] = session_id
        if dedupe_key is not None:
            payload["dedupe_key"] = dedupe_key
        # Retain the argument for source compatibility, but never transmit a
        # caller-declared operator identity across the Gateway trust boundary.
        _ = operator
        if mission is not None:
            payload["mission"] = mission
        if structured_task is not None:
            payload["structured_task"] = structured_task
        result = self._request_json("POST", entry.base_url, "/tasks", payload)
        result.setdefault("robot_id", entry.robot_id)

        if self.registry is not None:
            task_id = result.get("task_id")
            if isinstance(task_id, str) and task_id:
                mission_id = ""
                subtask_id = None
                if isinstance(mission, dict):
                    mission_id = str(mission.get("mission_id") or "")
                    subtask_id = mission.get("subtask_id")
                    if isinstance(subtask_id, str) and subtask_id:
                        pass
                    else:
                        subtask_id = None
                self.registry.create(
                    parent_mission_id=mission_id,
                    parent_subtask_id=subtask_id,
                    robot_id=entry.robot_id,
                    child_task_id=task_id,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )

        return result

    def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
        result = self._request_json("GET", entry.base_url, f"/tasks/{task_id}")
        result.setdefault("robot_id", entry.robot_id)
        if self.registry is not None:
            status = _status_from_trace(result)
            if status in TERMINAL_SUBAGENT_STATUSES:
                record = self.registry.get_by_child_task_id(task_id)
                if record is not None:
                    self.registry.update(
                        record.run_id,
                        status=status,
                        delivery_status="delivered",
                        updated_at=datetime.now(timezone.utc).isoformat(),
                        error=_error_from_trace(result),
                    )
        return result

    def confirm_task(
        self,
        entry: RobotRegistryEntry,
        task_id: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Relay approval for one exact Robot task in one Mission session."""

        result = self._request_json(
            "POST",
            entry.base_url,
            "/confirm",
            {
                "task_id": task_id,
                "session_id": session_id,
            },
        )
        result.setdefault("task_id", task_id)
        result.setdefault("session_id", session_id)
        result.setdefault("robot_id", entry.robot_id)
        return result

    def cancel_task(
        self,
        entry: RobotRegistryEntry,
        task_id: str,
        *,
        operator: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        _ = operator
        result = self._request_json("POST", entry.base_url, f"/tasks/{task_id}/cancel", payload)
        result.setdefault("robot_id", entry.robot_id)

        if self.registry is not None:
            record = self.registry.get_by_child_task_id(task_id)
            if record is not None:
                status = str(result.get("status") or "cancel_requested")
                self.registry.update(
                    record.run_id,
                    status=status,
                    updated_at=datetime.now(timezone.utc).isoformat(),
                )

        return result

    def get_events(
        self,
        entry: RobotRegistryEntry,
        task_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        path = f"/events?limit={limit}"
        if task_id:
            path += f"&task_id={task_id}"
        result = self._request_json("GET", entry.base_url, path)
        return result.get("events", [])

    def get_memory_replication(
        self,
        entry: RobotRegistryEntry,
        *,
        cursor: int,
        limit: int,
        mission_id: str,
        runtime_mode: str,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        request_value = self._build_memory_replication_request(
            entry,
            cursor=cursor,
            limit=limit,
            mission_id=mission_id,
            runtime_mode=runtime_mode,
        )
        try:
            with self._transport.open(
                request_value,
                timeout=self.timeout_seconds if timeout_seconds is None else min(self.timeout_seconds, timeout_seconds),
            ) as response:
                return _decode_json_response(
                    read_bounded_gateway_response(
                        response,
                        max_bytes=self.max_response_bytes,
                    )
                )
        except HTTPError as exc:
            body = _decode_json_response(
                read_bounded_gateway_response(
                    exc,
                    max_bytes=self.max_response_bytes,
                )
            )
            body.setdefault("status", "error")
            body.setdefault("http_status", exc.code)
            return body

    def _build_memory_replication_request(
        self,
        entry: RobotRegistryEntry,
        *,
        cursor: int,
        limit: int,
        mission_id: str,
        runtime_mode: str,
    ) -> request.Request:
        from fireclaw_core.memory.replication_security import (
            REPLICATION_AUTH_HEADER,
            ReplicationRequestScope,
            encode_auth_header,
            sign_request,
        )

        if self.replication_identity is None or self.replication_key_provider is None:
            raise ValueError("replication signing configuration is required")
        if runtime_mode == "real" and not entry.base_url.startswith("https://"):
            raise ValueError("real runtime requires HTTPS robot endpoint")
        query: dict[str, str | int] = {
            "cursor": cursor,
            "limit": limit,
            "mission_id": mission_id,
            "runtime_mode": runtime_mode,
        }
        scope = ReplicationRequestScope(
            mission_id=mission_id,
            runtime_mode=runtime_mode,
            cursor=cursor,
            limit=limit,
        )
        auth = sign_request(
            body={},
            scope=scope,
            key_provider=self.replication_key_provider,
            peer_id=self.replication_identity.peer_id,
            key_id=self.replication_identity.key_id,
        )
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            REPLICATION_AUTH_HEADER: encode_auth_header(auth),
        }
        if self.api_token is not None:
            headers["Authorization"] = f"Bearer {self.api_token}"
        url = f"{entry.base_url.rstrip('/')}/memory/replication?{urlencode(query)}"
        return request.Request(url, method="GET", headers=headers)

    def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
        try:
            state = self.get_state(entry)
            if state.get("http_status"):
                raise ValueError(f"Robot Gateway rejected the state probe (HTTP {state['http_status']}).")
            robot_state = state.get("robot_state")
            reported_id = robot_state.get("robot_id") if isinstance(robot_state, dict) else None
            if reported_id is not None and reported_id != entry.robot_id:
                raise ValueError("Robot Gateway reported an unexpected robot_id.")
            now = datetime.now(timezone.utc).isoformat()
            return {
                "robot_id": entry.robot_id,
                "online": True,
                "last_seen_at": now,
                "state": state,
            }
        except Exception as exc:
            return {
                "robot_id": entry.robot_id,
                "online": False,
                "error": str(exc),
            }

    def _request_json(
        self,
        method: str,
        base_url: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
        }
        if self.api_token is not None:
            headers["Authorization"] = f"Bearer {self.api_token}"
        req = request.Request(
            f"{base_url.rstrip('/')}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with self._transport.open(
                req,
                timeout=self.timeout_seconds,
            ) as response:
                return _decode_json_response(
                    read_bounded_gateway_response(
                        response,
                        max_bytes=self.max_response_bytes,
                    )
                )
        except HTTPError as exc:
            body = _decode_json_response(
                read_bounded_gateway_response(
                    exc,
                    max_bytes=self.max_response_bytes,
                )
            )
            body.setdefault("status", "error")
            body.setdefault("http_status", exc.code)
            return body


def _decode_json_response(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Robot Agent response must be a JSON object.")
    return value


def _status_from_trace(trace: dict[str, Any]) -> str | None:
    return robot_task_status_from_trace(trace)


def _error_from_trace(trace: dict[str, Any]) -> str | None:
    result = trace.get("result")
    if isinstance(result, dict):
        error = result.get("error")
        if isinstance(error, str) and error:
            return error
    error = trace.get("error")
    return error if isinstance(error, str) and error else None
