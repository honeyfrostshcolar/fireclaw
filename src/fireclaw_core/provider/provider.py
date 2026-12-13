"""LLM provider abstraction for FireClaw.

Defines the ``ModelProvider`` protocol, standard data types for chat
completions, a concrete ``OpenAICompatProvider`` that talks to any
OpenAI-compatible ``/chat/completions`` endpoint via *httpx*, and a
structured error hierarchy.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from math import isfinite
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore[assignment]

from fireclaw_core.gateway.auth import is_loopback_host

ToolChoice = Literal["auto", "none", "required"]


# ---------------------------------------------------------------------------
# Data types (frozen dataclasses)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    """Token usage reported by the model."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class ToolCall:
    """A single tool/function call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ChatCompletion:
    """Structured result of a chat completion request."""

    content: str | None
    tool_calls: list[ToolCall] | None
    usage: TokenUsage
    model: str
    finish_reason: str


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class ProviderError(Exception):
    """Base error for all provider operations."""


class ProviderTimeoutError(ProviderError):
    """The provider request timed out."""


class ProviderAPIError(ProviderError):
    """An HTTP/provider protocol error, retaining the transport status."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"Provider API error {status_code}: {message}")


class ProviderAuthError(ProviderAPIError):
    """Authentication failed (HTTP 401)."""

    def __init__(self, message: str = "Invalid API key") -> None:
        super().__init__(status_code=401, message=message)


class ProviderResponseError(ProviderAPIError):
    """A successful HTTP exchange with an unusable/incomplete model response.

    Diagnostics contain only bounded metadata, never response text, reasoning
    or partially generated Tool arguments.
    """

    def __init__(
        self, status_code: int, message: str, *, code: str,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code, message)
        self.code = code
        self.diagnostics = diagnostics or {}


def _response_diagnostics(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    result: dict[str, Any] = {}
    if isinstance(model := data.get("model"), str):
        result["model"] = model[:200]
    for key in ("finish_reason", "native_finish_reason"):
        if isinstance(value := choice.get(key), str):
            result[key] = value[:100]
    usage = data.get("usage")
    if isinstance(usage, dict):
        result["usage"] = {key: value for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                           if isinstance(value := usage.get(key), int) and not isinstance(value, bool) and value >= 0}
    return result


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class ModelProvider(Protocol):
    """Minimal interface every LLM provider must satisfy."""

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        seed: int | None = None,
        tool_choice: ToolChoice | None = None,
    ) -> ChatCompletion: ...


# ---------------------------------------------------------------------------
# OpenAI-compatible implementation
# ---------------------------------------------------------------------------


class OpenAICompatProvider:
    """Provider that posts to any OpenAI-compatible ``/chat/completions`` endpoint.

    Uses *httpx* for HTTP — no dependency on the ``openai`` SDK.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: float = 60.0,
        *,
        thinking: bool | None = None,
        provider_name: str | None = None,
        parallel_tool_calls: bool | None = None,
        trust_env: bool = False,
        max_response_bytes: int = 4 * 1024 * 1024,
        transport: httpx.BaseTransport | None = None,
        total_timeout_seconds: float | None = None,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not isfinite(float(timeout))
            or float(timeout) <= 0
        ):
            raise ValueError("Provider timeout must be a positive finite number.")
        self.base_url = base_url.rstrip("/")
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Provider base_url must be an absolute HTTP(S) URL.")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Provider base_url must not contain userinfo.")
        if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
            raise ValueError(
                "Remote model providers require HTTPS; plaintext HTTP is "
                "allowed only for loopback development endpoints."
            )
        if max_response_bytes <= 0 or max_response_bytes > 16 * 1024 * 1024:
            raise ValueError(
                "Provider max_response_bytes must be between 1 and 16777216."
            )
        if thinking is not None and not isinstance(thinking, bool):
            raise ValueError("Provider thinking must be a boolean or None.")
        if provider_name is not None and not isinstance(provider_name, str):
            raise ValueError("Provider name must be a string or None.")
        if parallel_tool_calls is not None and not isinstance(parallel_tool_calls, bool):
            raise ValueError("Provider parallel_tool_calls must be a boolean or None.")
        self.api_key = api_key
        self.timeout = float(timeout)
        # None preserves defaults. Explicit controls use the provider's
        # dialect: thinking.type for MiMo, reasoning.enabled for OpenRouter.
        self.thinking = thinking
        # Preserve the configured family across trusted loopback recording /
        # routing proxies, where the endpoint hostname no longer identifies it.
        self._openrouter_reasoning = (
            (provider_name or "").strip().lower() == "openrouter"
            or parsed.hostname.lower() in {"openrouter.ai", "www.openrouter.ai"}
        )
        self.parallel_tool_calls = parallel_tool_calls
        self.trust_env = trust_env
        self.max_response_bytes = max_response_bytes
        self.transport = transport
        if total_timeout_seconds is not None and (
            isinstance(total_timeout_seconds, bool)
            or not isinstance(total_timeout_seconds, (int, float))
            or not isfinite(float(total_timeout_seconds))
            or total_timeout_seconds <= 0
        ):
            raise ValueError("Provider total timeout must be a positive finite number.")
        self.total_timeout_seconds = total_timeout_seconds

    # -- public API --------------------------------------------------------

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        model: str,
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        seed: int | None = None,
        tool_choice: ToolChoice | None = None,
        json_output: bool = False,
    ) -> ChatCompletion:
        """Send a chat completion request and return a structured result."""

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if not isinstance(json_output, bool):
            raise ValueError("Provider json_output must be a boolean.")
        if json_output:
            body["response_format"] = {"type": "json_object"}
        if tools is not None:
            body["tools"] = tools
        if tools and self.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = self.parallel_tool_calls
        if tool_choice is not None:
            if tool_choice not in ("auto", "none", "required"):
                raise ValueError("Provider tool_choice must be auto, none, required, or None.")
            if tool_choice == "required" and not tools:
                raise ValueError("Provider tool_choice=required requires non-empty tools.")
            if tools:
                body["tool_choice"] = tool_choice
        if seed is not None:
            body["seed"] = seed
        if self.thinking is not None:
            if self._openrouter_reasoning:
                body["reasoning"] = {"enabled": self.thinking}
            else:
                body["thinking"] = {
                    "type": "enabled" if self.thinking else "disabled"
                }

        response = self._post(body)
        return self._parse_response(response, model)

    # -- internal helpers --------------------------------------------------

    def _post(self, body: dict[str, Any]) -> Any:
        """Execute the HTTP POST, translating transport errors."""
        if httpx is None:
            raise RuntimeError("httpx is required to use OpenAICompatProvider.")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            # Some OpenAI-compatible gateways advertise gzip while returning
            # an already-decoded body.  Requesting identity keeps response
            # parsing reliable across those gateways without changing the
            # JSON protocol or exposing provider-specific workarounds.
            "Accept-Encoding": "identity",
        }
        if self.total_timeout_seconds is not None:
            return self._post_with_deadline(body, headers)
        try:
            with httpx.Client(
                timeout=self.timeout,
                trust_env=self.trust_env,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    json=body,
                    headers=headers,
                ) as streaming_response:
                    declared_length = streaming_response.headers.get(
                        "Content-Length"
                    )
                    if declared_length is not None:
                        try:
                            parsed_length = int(declared_length)
                        except ValueError as exc:
                            raise ProviderError(
                                "Provider response Content-Length is invalid."
                            ) from exc
                        if parsed_length < 0:
                            raise ProviderError(
                                "Provider response Content-Length is invalid."
                            )
                        if parsed_length > self.max_response_bytes:
                            raise ProviderError(
                                "Provider response exceeds max_response_bytes."
                            )
                    chunks: list[bytes] = []
                    observed = 0
                    for chunk in streaming_response.iter_bytes():
                        observed += len(chunk)
                        if observed > self.max_response_bytes:
                            raise ProviderError(
                                "Provider response exceeds max_response_bytes."
                            )
                        chunks.append(chunk)
                    return httpx.Response(
                        status_code=streaming_response.status_code,
                        headers=streaming_response.headers,
                        content=b"".join(chunks),
                        request=streaming_response.request,
                    )
        except getattr(httpx, "TimeoutException", ()) as exc:
            raise ProviderTimeoutError(str(exc)) from exc
        except getattr(httpx, "TransportError", ()) as exc:
            raise ProviderError(str(exc)) from exc

    def _post_with_deadline(self, body: dict[str, Any], headers: dict[str, str]) -> Any:
        """Cancelable whole-request deadline for owned background services.

        httpx's usual timeout is per network operation, not a total duration.
        Use an owned async request so cancellation closes the connection rather
        than leaving an abandoned synchronous worker behind after a timeout.
        Existing planner calls keep the synchronous transport by default.
        """
        async def request():
            async with httpx.AsyncClient(
                timeout=self.timeout, trust_env=self.trust_env, follow_redirects=False,
                transport=self.transport,
            ) as client:
                async with client.stream(
                    "POST", f"{self.base_url}/chat/completions", json=body, headers=headers,
                ) as response:
                    declared = response.headers.get("Content-Length")
                    if declared is not None:
                        try:
                            length = int(declared)
                        except ValueError as exc:
                            raise ProviderError("Provider response Content-Length is invalid.") from exc
                        if length < 0 or length > self.max_response_bytes:
                            raise ProviderError("Provider response exceeds max_response_bytes or has invalid length.")
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.max_response_bytes:
                            raise ProviderError("Provider response exceeds max_response_bytes.")
                        chunks.append(chunk)
                    return httpx.Response(
                        status_code=response.status_code, headers=response.headers,
                        content=b"".join(chunks), request=response.request,
                    )

        async def bounded():
            return await asyncio.wait_for(request(), timeout=self.total_timeout_seconds)

        try:
            return asyncio.run(bounded())
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderTimeoutError("Provider total request deadline exceeded.") from exc
        except httpx.TransportError as exc:
            raise ProviderError(str(exc)) from exc

    @staticmethod
    def _parse_response(response: httpx.Response, requested_model: str) -> ChatCompletion:
        """Parse an OpenAI-format JSON response into a ``ChatCompletion``."""

        status = response.status_code
        if status == 401:
            raise ProviderAuthError()
        if status >= 400:
            try:
                data = response.json()
            except (json.JSONDecodeError, ValueError):
                data = {}
            msg = data.get("error", {}).get("message", response.text)
            raise ProviderAPIError(
                status_code=status,
                message=str(msg)[:1_000],
            )

        try:
            data = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProviderResponseError(
                status_code=status,
                code="provider_response_invalid",
                message="Invalid JSON in response body; no model response was accepted.",
            ) from exc

        diagnostics = _response_diagnostics(data)
        if any(diagnostics.get(key) in {"length", "max_tokens", "max_output_tokens"}
               for key in ("finish_reason", "native_finish_reason")):
            raise ProviderResponseError(
                status_code=status, code="provider_response_truncated", diagnostics=diagnostics,
                message="Model output reached its length limit; the incomplete response was not accepted.",
            )
        try:
            choice = data["choices"][0]
            message = choice["message"]
            finish_reason = choice.get("finish_reason", "stop")

            # Parse tool calls (function arguments arrive as a JSON string).
            raw_tool_calls = message.get("tool_calls")
            tool_calls: list[ToolCall] | None = None
            if raw_tool_calls:
                if not isinstance(raw_tool_calls, list):
                    raise ValueError("tool_calls must be a list")
                if len(raw_tool_calls) > 32:
                    raise ValueError("tool_calls exceeds the hard limit")
                tool_calls = []
                for tc in raw_tool_calls:
                    func = tc["function"]
                    args_raw = func.get("arguments", "{}")
                    try:
                        arguments = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                        if not isinstance(arguments, dict):
                            raise ValueError("Tool call arguments must decode to an object")
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        raise ProviderResponseError(
                            status_code=status, code="malformed_tool_arguments", diagnostics=diagnostics,
                            message="Tool call arguments are not a valid JSON object; no Tool call was accepted.",
                        ) from exc
                    tool_calls.append(
                        ToolCall(
                            id=str(tc["id"])[:512],
                            name=str(func["name"])[:512],
                            arguments=arguments,
                        )
                    )

            usage_raw = data.get("usage", {})
            usage = TokenUsage(
                prompt_tokens=usage_raw.get("prompt_tokens", 0),
                completion_tokens=usage_raw.get("completion_tokens", 0),
                total_tokens=usage_raw.get("total_tokens", 0),
            )
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            raise ProviderResponseError(
                status_code=status,
                code="provider_response_invalid", diagnostics=diagnostics,
                message=f"Malformed response body ({type(exc).__name__}); no model response was accepted.",
            ) from exc

        return ChatCompletion(
            content=message.get("content"),
            tool_calls=tool_calls,
            usage=usage,
            model=data.get("model", requested_model),
            finish_reason=finish_reason,
        )
