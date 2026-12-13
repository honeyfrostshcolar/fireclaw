"""Shared model/tool turn boundary for Mission and Robot agents."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Protocol, Sequence, Tuple

from fireclaw_core.context.manager import (
    ContextBudgetExceeded,
    ManagedContextResult,
    ModelAwareContextManager,
)
from fireclaw_core.infra.log_redaction import redact_secrets
from fireclaw_core.memory.context_sources import ContextSourceReader
from fireclaw_core.provider.provider import (
    ChatCompletion,
    ProviderAPIError,
    ProviderError,
    ProviderResponseError,
    ProviderTimeoutError,
    ToolCall,
)
from fireclaw_core.provider.provider_runtime import (
    FallbackSummaryError,
    ProviderRuntime,
)


AgentRequestBuilder = Callable[
    [
        Mapping[str, Any],
        Mapping[str, Any],
        Mapping[str, Sequence[Mapping[str, Any]]],
        Mapping[str, Any],
    ],
    Tuple[List[Dict[str, Any]], List[Dict[str, Any]]],
]
AgentHarnessTraceSink = Callable[[Mapping[str, Any]], None]
AgentHarnessStageSink = Callable[[str, Mapping[str, Any]], None]

TOOL_PROTOCOL_REPAIR_MARKER = "fireclaw_tool_protocol_repair"


class AgentHarnessError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        managed_context: ManagedContextResult | None = None,
        response: ChatCompletion | None = None,
    ) -> None:
        self.code = code
        self.managed_context = managed_context
        self.response = response
        self.tool_protocol_repair: dict[str, Any] | None = None
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Bounded diagnostics, never raw prompts, response prose or credentials."""
        details: dict[str, Any] = {
            "code": self.code,
            "message": redact_secrets(str(self))[:1000],
            "error_type": type(self).__name__,
        }
        if self.managed_context is not None:
            manifest = self.managed_context.manifest
            details["model"] = redact_secrets(manifest.model_id)[:200]
            details["context_id"] = redact_secrets(manifest.context_id)[:200]
            details["output_reserve_tokens"] = manifest.output_reserve_tokens
        cause = self.__cause__
        # Provider wrappers retain the original HTTP status in their cause.
        seen: set[int] = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            status = getattr(cause, "status_code", None)
            if isinstance(status, int):
                details.setdefault("http_status", status)
            if isinstance(cause, ProviderResponseError):
                details.update({key: cause.diagnostics[key] for key in (
                    "model", "finish_reason", "native_finish_reason", "usage",
                ) if key in cause.diagnostics})
                for key in ("model", "finish_reason", "native_finish_reason"):
                    if key in details:
                        details[key] = redact_secrets(str(details[key]))[:200]
                break
            cause = cause.__cause__
        if self.response is not None:
            details.update(
                model=redact_secrets(str(self.response.model))[:200],
                finish_reason=redact_secrets(str(self.response.finish_reason))[:100],
                tool_call_count=len(self.response.tool_calls or ()),
                tool_names=[
                    redact_secrets(call.name)[:100]
                    for call in (self.response.tool_calls or ())[:10]
                ],
                usage={
                    "prompt_tokens": self.response.usage.prompt_tokens,
                    "completion_tokens": self.response.usage.completion_tokens,
                    "total_tokens": self.response.usage.total_tokens,
                },
            )
        if self.tool_protocol_repair is not None:
            details["tool_protocol_repair"] = dict(self.tool_protocol_repair)
        return details


@dataclass(frozen=True)
class AgentHarnessSupport:
    supported: bool
    reason: str | None = None
    priority: int = 0


@dataclass(frozen=True)
class AgentHarnessAttempt:
    role: str
    run_id: str
    scope: str
    context_id: str
    authoritative: dict[str, Any]
    continuity: dict[str, Any]
    advisory: dict[str, Iterable[dict[str, Any]]]
    build_request: AgentRequestBuilder
    compact_sections: tuple[str, ...] = ()
    minimum_tool_calls: int = 1
    maximum_tool_calls: int | None = 1
    allowed_tool_names: frozenset[str] | None = None
    cancellation_requested: Callable[[], bool] | None = None
    temperature: float = 0.0
    seed: int | None = None
    # Optional non-authoritative timing hook.  It is deliberately attached to
    # one attempt rather than the harness instance so Mission and Robot agent
    # runs can observe their own provider stages without sharing state.
    stage_sink: AgentHarnessStageSink | None = None
    source_reader: ContextSourceReader | None = None


@dataclass(frozen=True)
class AgentHarnessAttemptResult:
    response: ChatCompletion
    tool_calls: tuple[ToolCall, ...]
    managed_context: ManagedContextResult
    classification: str
    latency_ms: float
    tool_protocol_repair: dict[str, Any] | None = None

    @property
    def context_manifest(self) -> dict[str, Any]:
        manifest = self.managed_context.manifest.to_dict()
        if self.tool_protocol_repair is not None:
            manifest["tool_protocol_repair"] = dict(self.tool_protocol_repair)
        return manifest


class AgentHarness(Protocol):
    id: str
    label: str

    def supports(self, *, role: str, runtime: ProviderRuntime) -> AgentHarnessSupport:
        ...

    def run_attempt(self, attempt: AgentHarnessAttempt) -> AgentHarnessAttemptResult:
        ...

    def dispose(self) -> None:
        ...


def run_single_tool_attempt(
    harness: AgentHarness,
    attempt: AgentHarnessAttempt,
    *,
    allow_truncation_repair: bool = True,
) -> AgentHarnessAttemptResult:
    """One shared repair allowance for Tool count or incomplete output.

    Neither the rejected batch nor a prefix of it is executed. Only the next
    validated single operation may reach the role's ordinary safety/runtime
    path. HTTP, schema and unexposed-Tool errors are not retried here. A
    truncated response is discarded in full, never stitched or executed.
    """
    if attempt.minimum_tool_calls != 1 or attempt.maximum_tool_calls != 1:
        raise ValueError("Single-Tool repair requires exactly one Tool call.")
    started = time.monotonic()
    try:
        return harness.run_attempt(attempt)
    except AgentHarnessError as error:
        if error.code not in {"invalid_tool_call_count", "provider_response_truncated"}:
            raise
        if error.code == "provider_response_truncated" and not allow_truncation_repair:
            raise
        if attempt.cancellation_requested and attempt.cancellation_requested():
            raise
        repair_attempt = _tool_protocol_repair_attempt(attempt, error)
        repair_context = dict(repair_attempt.continuity["tool_protocol_repair"])
        repair_context["first_error"] = error.to_dict()
        try:
            result = harness.run_attempt(repair_attempt)
        except AgentHarnessError as repair_error:
            repair_error.tool_protocol_repair = {
                **repair_context, "status": "failed",
            }
            raise
        return replace(
            result,
            latency_ms=round((time.monotonic() - started) * 1000, 2),
            tool_protocol_repair={**repair_context, "status": "succeeded"},
        )


def _tool_protocol_repair_attempt(
    attempt: AgentHarnessAttempt,
    error: AgentHarnessError,
) -> AgentHarnessAttempt:
    calls = tuple(error.response.tool_calls or ()) if error.response else ()
    repair_context = {
        "policy": "one_immediate_retry_then_escalate",
        "error_code": error.code,
        "repair_attempt": 1,
        "required_tool_call_count": 1,
        "received_tool_call_count": len(calls),
        "received_tool_names": [redact_secrets(call.name)[:100] for call in calls],
    }
    base_builder = attempt.build_request

    def build_repair_request(authoritative, continuity, advisory, context_policy):
        messages, tools = base_builder(authoritative, continuity, advisory, context_policy)
        repaired_messages = deepcopy(messages)
        rejection = (
            "The immediately prior response reached its output limit and was "
            "discarded in full without executing any Tool. Generate a new, "
            "complete, concise Tool call from the authoritative context. "
            "Do not continue, quote or reconstruct the truncated response. "
            "Preserve the operator's robot, target and other constraints. "
            if error.code == "provider_response_truncated" else
            "The immediately prior response was rejected without executing "
            "any Tool because its Tool-call count was invalid. "
        )
        repair_instruction = (
            "\n\n## Host-enforced Tool protocol repair\n"
            f"marker={TOOL_PROTOCOL_REPAIR_MARKER}\n"
            + rejection +
            "This is the only repair attempt. Return exactly one exposed "
            "Tool call and no second Tool call. Do not repeat a state "
            "inspection already present in authoritative observations."
        )
        if repaired_messages and repaired_messages[0].get("role") == "system":
            repaired_messages[0]["content"] = (
                str(repaired_messages[0].get("content") or "") + repair_instruction
            )
        else:
            repaired_messages.insert(0, {"role": "system", "content": repair_instruction.strip()})
        return repaired_messages, tools

    return replace(
        attempt,
        run_id=f"{attempt.run_id}:tool-protocol-repair-1",
        context_id=f"{attempt.context_id}:tool-protocol-repair-1",
        continuity={**attempt.continuity, "tool_protocol_repair": repair_context},
        build_request=build_repair_request,
    )


class ProviderAgentHarness:
    """One host-enforced provider/tool round used by every LLM agent role."""

    id = "fireclaw.provider"
    label = "FireClaw Provider Harness"

    def __init__(
        self,
        *,
        provider_runtime: ProviderRuntime,
        context_manager: ModelAwareContextManager,
        trace_sink: AgentHarnessTraceSink | None = None,
        harness_id: str | None = None,
    ) -> None:
        if harness_id is not None:
            if not harness_id.strip():
                raise ValueError("harness_id must not be empty")
            self.id = harness_id.strip()
        self.provider_runtime = provider_runtime
        self.context_manager = context_manager
        self.trace_sink = trace_sink
        self._disposed = False

    def supports(
        self,
        *,
        role: str,
        runtime: ProviderRuntime,
    ) -> AgentHarnessSupport:
        if self._disposed:
            return AgentHarnessSupport(False, "harness_disposed")
        if runtime is not self.provider_runtime:
            return AgentHarnessSupport(False, "provider_runtime_mismatch")
        if not role.strip():
            return AgentHarnessSupport(False, "role_missing")
        return AgentHarnessSupport(True, priority=100)

    def run_attempt(
        self,
        attempt: AgentHarnessAttempt,
    ) -> AgentHarnessAttemptResult:
        if self._disposed:
            raise AgentHarnessError("harness_disposed", "Agent Harness is disposed.")
        if self._cancelled(attempt):
            raise AgentHarnessError(
                "cancelled_before_provider_call",
                "Agent turn was cancelled before the provider call.",
            )
        started = time.monotonic()
        managed: ManagedContextResult | None = None
        response: ChatCompletion | None = None
        try:
            context_started = time.monotonic()
            try:
                managed = self.context_manager.fit(
                    scope=attempt.scope,
                    context_id=attempt.context_id,
                    authoritative=attempt.authoritative,
                    continuity=attempt.continuity,
                    advisory=attempt.advisory,
                    build_request=attempt.build_request,
                    compact_sections=attempt.compact_sections,
                    **({"source_reader": attempt.source_reader} if attempt.source_reader is not None else {}),
                )
            except Exception as exc:
                self._emit_stage(
                    attempt,
                    "context_fit",
                    context_started,
                    status="error",
                    details={"error_type": type(exc).__name__},
                )
                raise
            self._emit_stage(
                attempt,
                "context_fit",
                context_started,
                details={
                    "input_tokens": managed.manifest.used_input_tokens,
                    "output_reserve_tokens": managed.manifest.output_reserve_tokens,
                },
            )
            visible_tool_names = _normalize_tool_schemas(managed.tools)
            if attempt.allowed_tool_names is not None:
                undeclared = attempt.allowed_tool_names - visible_tool_names
                if undeclared:
                    raise AgentHarnessError(
                        "tool_policy_mismatch",
                        (
                            "Agent tool policy references tools absent from the "
                            f"projected schema: {sorted(undeclared)}"
                        ),
                        managed_context=managed,
                    )
                allowed_tool_names = set(attempt.allowed_tool_names)
            else:
                allowed_tool_names = visible_tool_names
            if self._cancelled(attempt):
                raise AgentHarnessError(
                    "cancelled_before_provider_call",
                    "Agent turn was cancelled before the provider call.",
                    managed_context=managed,
                )
            provider_request: dict[str, Any] = {
                "messages": managed.messages,
                "tools": managed.tools,
                "temperature": attempt.temperature,
                "max_tokens": managed.manifest.output_reserve_tokens,
            }
            if attempt.seed is not None:
                provider_request["seed"] = attempt.seed
            if managed.tools and attempt.minimum_tool_calls > 0:
                provider_request["tool_choice"] = "required"
            provider_started = time.monotonic()
            try:
                response = self.provider_runtime.chat_completion(
                    **provider_request
                )
            except Exception as exc:
                self._emit_stage(
                    attempt,
                    "provider_request",
                    provider_started,
                    status="error",
                    details={"error_type": type(exc).__name__},
                )
                raise
            provider_status: Mapping[str, Any] = {}
            try:
                status = self.provider_runtime.status()
                if isinstance(status, dict):
                    provider_status = status
            except Exception:
                provider_status = {}
            self._emit_stage(
                attempt,
                "provider_request",
                provider_started,
                details={"model": provider_status.get("model")},
            )
            if self._cancelled(attempt):
                raise AgentHarnessError(
                    "cancelled_after_provider_call",
                    "Agent turn was cancelled after the provider call.",
                    managed_context=managed,
                    response=response,
                )
            calls = tuple(response.tool_calls or ())
            _validate_tool_calls(
                calls,
                minimum=attempt.minimum_tool_calls,
                maximum=attempt.maximum_tool_calls,
                allowed_names=allowed_tool_names,
                managed_context=managed,
                response=response,
            )
            result = AgentHarnessAttemptResult(
                response=response,
                tool_calls=calls,
                managed_context=managed,
                classification="ok",
                latency_ms=round((time.monotonic() - started) * 1000, 2),
            )
            self._trace(attempt, result=result)
            return result
        except AgentHarnessError as exc:
            self._trace(attempt, error=exc, started=started)
            raise
        except ContextBudgetExceeded as exc:
            error = AgentHarnessError("context_budget_exceeded", str(exc))
            self._trace(attempt, error=error, started=started)
            raise error from exc
        except ProviderTimeoutError as exc:
            error = AgentHarnessError(
                "provider_timeout",
                "Provider call timed out.",
                managed_context=managed,
            )
            self._trace(attempt, error=error, started=started)
            raise error from exc
        except ProviderAPIError as exc:
            error = AgentHarnessError(
                exc.code if isinstance(exc, ProviderResponseError) else "provider_api_error",
                f"Provider API error: {exc}",
                managed_context=managed,
            )
            error.__cause__ = exc
            self._trace(attempt, error=error, started=started)
            raise error from exc
        except FallbackSummaryError as exc:
            error = AgentHarnessError(
                "provider_fallback_exhausted",
                f"Provider fallback exhausted: {exc}",
                managed_context=managed,
            )
            self._trace(attempt, error=error, started=started)
            raise error from exc
        except ProviderError as exc:
            error = AgentHarnessError(
                "provider_error",
                f"Provider call failed: {exc}",
                managed_context=managed,
            )
            self._trace(attempt, error=error, started=started)
            raise error from exc

    def dispose(self) -> None:
        self._disposed = True

    @staticmethod
    def _emit_stage(
        attempt: AgentHarnessAttempt,
        stage: str,
        started: float,
        *,
        status: str = "completed",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        sink = attempt.stage_sink
        if sink is None:
            return
        payload: dict[str, Any] = {
                "duration_ms": round(
                max(0.0, (time.monotonic() - started) * 1000),
                2,
                ),
                "status": status,
                "harness_run_id": attempt.run_id,
            }
        if details:
            payload.update({key: value for key, value in details.items() if value is not None})
        try:
            sink(stage, payload)
        except Exception:
            # Timing is observability only; a broken consumer must never alter
            # the provider/tool safety boundary.
            return

    def _trace(
        self,
        attempt: AgentHarnessAttempt,
        *,
        result: AgentHarnessAttemptResult | None = None,
        error: AgentHarnessError | None = None,
        started: float | None = None,
    ) -> None:
        if self.trace_sink is None:
            return
        latency_ms = (
            result.latency_ms
            if result is not None
            else round((time.monotonic() - (started or time.monotonic())) * 1000, 2)
        )
        self.trace_sink(
            {
                "harness_id": self.id,
                "role": attempt.role,
                "run_id": attempt.run_id,
                "scope": attempt.scope,
                "context_id": attempt.context_id,
                "status": "ok" if error is None else "error",
                "classification": (
                    result.classification
                    if result is not None
                    else error.code if error is not None else "unknown"
                ),
                "latency_ms": latency_ms,
                "temperature": attempt.temperature,
                "seed": attempt.seed,
                "tool_names": (
                    [call.name for call in result.tool_calls]
                    if result is not None
                    else []
                ),
                "context_manifest": (
                    result.context_manifest if result is not None else None
                ),
                "error": error.to_dict() if error is not None else None,
            }
        )

    @staticmethod
    def _cancelled(attempt: AgentHarnessAttempt) -> bool:
        return bool(
            attempt.cancellation_requested is not None
            and attempt.cancellation_requested()
        )


def _normalize_tool_schemas(tools: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise AgentHarnessError(
                "malformed_tool_schema",
                f"Tool schema at index {index} is not a function tool.",
            )
        function = tool.get("function")
        if not isinstance(function, dict):
            raise AgentHarnessError(
                "malformed_tool_schema",
                f"Tool schema at index {index} has no function object.",
            )
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            raise AgentHarnessError(
                "malformed_tool_schema",
                f"Tool schema at index {index} has no valid name.",
            )
        normalized = name.strip()
        if normalized in names:
            raise AgentHarnessError(
                "duplicate_tool_name",
                f"Tool {normalized!r} is projected more than once.",
            )
        parameters = function.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise AgentHarnessError(
                "malformed_tool_schema",
                f"Tool {normalized!r} must declare an object parameter schema.",
            )
        names.add(normalized)
    return names


def _validate_tool_calls(
    calls: tuple[ToolCall, ...],
    *,
    minimum: int,
    maximum: int | None,
    allowed_names: set[str],
    managed_context: ManagedContextResult,
    response: ChatCompletion,
) -> None:
    if len(calls) < minimum or (maximum is not None and len(calls) > maximum):
        if minimum == maximum == 1:
            expected = "exactly one"
        elif maximum is not None:
            expected = f"between {minimum} and {maximum}"
        else:
            expected = f"at least {minimum}"
        raise AgentHarnessError(
            "invalid_tool_call_count",
            (
                f"Agent must return {expected} tool call"
                f"{'' if minimum == maximum == 1 else 's'}; "
                f"received {len(calls)}."
            ),
            managed_context=managed_context,
            response=response,
        )
    for call in calls:
        if call.name not in allowed_names:
            raise AgentHarnessError(
                "unexpected_tool_name",
                f"Agent returned unexposed tool {call.name!r}.",
                managed_context=managed_context,
                response=response,
            )
        if not isinstance(call.arguments, dict):
            raise AgentHarnessError(
                "malformed_tool_arguments",
                f"Tool {call.name!r} returned non-object arguments.",
                managed_context=managed_context,
                response=response,
            )


def register_agent_harness(
    plugin_host: Any,
    harness: AgentHarness,
    *,
    owner_plugin_id: str,
) -> None:
    existing = plugin_host.get("agent_harness", harness.id)
    if existing is not None:
        if existing.value is harness:
            return
        raise ValueError(
            f"Agent Harness {harness.id!r} is already owned by "
            f"{existing.owner_plugin_id!r}."
        )
    plugin_host.activate(
        owner_plugin_id,
        lambda api: api.register_agent_harness(harness),
        name=harness.label,
        source="agent_harness",
        trust_level="trusted",
    )
