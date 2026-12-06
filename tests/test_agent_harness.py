from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from fireclaw_core.agent.harness import (
    AgentHarnessAttempt,
    AgentHarnessError,
    ProviderAgentHarness,
    TOOL_PROTOCOL_REPAIR_MARKER,
    run_single_tool_attempt,
)
from fireclaw_core.context.manager import (
    ContextManagementPolicy,
    HuggingFaceTokenCounter,
    ModelAwareContextManager,
)
from fireclaw_core.provider.model_catalog import ModelDescriptor
from fireclaw_core.provider.provider import (
    ChatCompletion,
    ProviderAPIError,
    ProviderResponseError,
    TokenUsage,
    ToolCall,
)


def test_harness_error_keeps_safe_response_summary_not_model_prose():
    response = replace(
        _response(), content="private response prose", tool_calls=[],
        finish_reason="length",
    )
    runtime = _Runtime(response)
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    with pytest.raises(AgentHarnessError) as caught:
        harness.run_attempt(_attempt())
    details = caught.value.to_dict()
    assert details["code"] == "invalid_tool_call_count"
    assert details["model"] == "test-model"
    assert details["finish_reason"] == "length"
    assert details["tool_call_count"] == 0
    assert details["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert "private response prose" not in json.dumps(details)


def test_harness_error_keeps_http_status_and_redacts_provider_detail():
    runtime = _Runtime(_response())

    def reject(**kwargs):
        raise ProviderAPIError(429, "Rate limit: sk-or-v1-dummy-secret-for-test")

    runtime.chat_completion = reject
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    with pytest.raises(AgentHarnessError) as caught:
        harness.run_attempt(_attempt())
    details = caught.value.to_dict()
    assert details["http_status"] == 429
    assert details["code"] == "provider_api_error"
    assert details["model"] == "test-model"
    assert "dummy-secret-for-test" not in details["message"]


def test_harness_preserves_truncation_metadata_in_error_and_trace():
    runtime = _Runtime(_response())

    def reject(**kwargs):
        raise ProviderResponseError(200, "Output length limit reached.", code="provider_response_truncated",
                                    diagnostics={"model": "test-model", "finish_reason": "tool_calls",
                                                 "native_finish_reason": "length",
                                                 "usage": {"completion_tokens": 3072}})

    runtime.chat_completion = reject
    traces = []
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime), trace_sink=traces.append)
    with pytest.raises(AgentHarnessError) as caught:
        run_single_tool_attempt(harness, _attempt())
    details = caught.value.to_dict()
    assert details["code"] == "provider_response_truncated" and details["http_status"] == 200
    assert details["native_finish_reason"] == "length" and details["usage"]["completion_tokens"] == 3072
    assert "provider_response_truncated" in json.dumps(traces)
    assert '"native_finish_reason": "length"' in json.dumps(traces)


def test_truncated_tool_response_gets_one_fresh_complete_attempt():
    runtime = _Runtime(_response())
    partial = ProviderResponseError(200, "Incomplete output.", code="provider_response_truncated",
        diagnostics={"model": "test-model", "finish_reason": "length", "usage": {"completion_tokens": 300}})
    runtime.chat_completion = MagicMock(side_effect=[partial, _response()])
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    attempt = _attempt()
    result = run_single_tool_attempt(harness, attempt)
    first, second = runtime.chat_completion.call_args_list
    assert first.kwargs["tools"] == second.kwargs["tools"]
    assert first.kwargs["max_tokens"] == second.kwargs["max_tokens"] == 300
    assert first.kwargs["tool_choice"] == second.kwargs["tool_choice"] == "required"
    assert "discarded in full" in second.kwargs["messages"][0]["content"]
    assert "Do not continue" in second.kwargs["messages"][0]["content"]
    assert result.managed_context.authoritative == attempt.authoritative
    assert result.context_manifest["tool_protocol_repair"]["first_error"]["code"] == "provider_response_truncated"
    assert result.context_manifest["tool_protocol_repair"]["status"] == "succeeded"
    assert runtime.chat_completion.call_count == 2


@pytest.mark.parametrize("second_code", ["provider_response_truncated", "invalid_tool_call_count"])
def test_truncation_and_tool_count_share_one_repair_budget(second_code):
    harness = MagicMock()
    harness.run_attempt.side_effect = [
        AgentHarnessError("provider_response_truncated", "discarded"),
        AgentHarnessError(second_code, "still invalid"),
    ]
    with pytest.raises(AgentHarnessError) as caught:
        run_single_tool_attempt(harness, _attempt())
    assert harness.run_attempt.call_count == 2
    assert caught.value.code == second_code
    assert caught.value.tool_protocol_repair["status"] == "failed"


def test_truncation_repair_honors_cancellation():
    harness = MagicMock()
    harness.run_attempt.side_effect = AgentHarnessError("provider_response_truncated", "discarded")
    with pytest.raises(AgentHarnessError):
        run_single_tool_attempt(harness, _attempt(cancellation_requested=lambda: True))
    assert harness.run_attempt.call_count == 1


def test_truncation_repair_can_be_owned_by_the_caller():
    harness = MagicMock()
    harness.run_attempt.side_effect = AgentHarnessError("provider_response_truncated", "discarded")
    with pytest.raises(AgentHarnessError):
        run_single_tool_attempt(harness, _attempt(), allow_truncation_repair=False)
    assert harness.run_attempt.call_count == 1


@pytest.mark.parametrize("count", [0, 2])
def test_single_tool_repair_keeps_context_and_only_retries_once(count):
    invalid = replace(_response(), tool_calls=[_response().tool_calls[0]] * count)
    runtime = _Runtime(invalid)
    runtime.chat_completion = MagicMock(side_effect=[invalid, _response()])
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    attempt = _attempt()
    # The strict boundary still rejects the same bad response without repair.
    with pytest.raises(AgentHarnessError, match="exactly one"):
        harness.run_attempt(attempt)
    runtime.chat_completion.reset_mock(side_effect=True)
    runtime.chat_completion.side_effect = [invalid, _response()]

    result = run_single_tool_attempt(harness, attempt)

    assert runtime.chat_completion.call_count == 2
    assert len(result.tool_calls) == 1
    repair = result.context_manifest["tool_protocol_repair"]
    assert repair["status"] == "succeeded"
    assert repair["received_tool_call_count"] == count
    assert repair["first_error"]["code"] == "invalid_tool_call_count"
    first, second = runtime.chat_completion.call_args_list
    assert TOOL_PROTOCOL_REPAIR_MARKER not in json.dumps(first.kwargs["messages"])
    assert TOOL_PROTOCOL_REPAIR_MARKER in json.dumps(second.kwargs["messages"])
    assert first.kwargs["tools"] == second.kwargs["tools"]
    assert result.managed_context.authoritative == attempt.authoritative
    assert "tool_protocol_repair" not in attempt.continuity


@pytest.mark.parametrize("code", [
    "provider_api_error", "provider_timeout", "unexpected_tool_name", "malformed_tool_arguments",
])
def test_single_tool_repair_does_not_retry_other_failures(code):
    harness = MagicMock()
    harness.run_attempt.side_effect = AgentHarnessError(code, "rejected")
    with pytest.raises(AgentHarnessError) as caught:
        run_single_tool_attempt(harness, _attempt())
    assert caught.value.code == code
    assert harness.run_attempt.call_count == 1


def test_single_tool_repair_stops_after_second_rejection():
    invalid = replace(_response(), tool_calls=[_response().tool_calls[0]] * 2)
    runtime = _Runtime(invalid)
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    with pytest.raises(AgentHarnessError) as caught:
        run_single_tool_attempt(harness, _attempt())
    assert len(runtime.calls) == 2
    details = caught.value.to_dict()
    assert details["code"] == "invalid_tool_call_count"
    assert details["tool_protocol_repair"]["status"] == "failed"
    assert details["tool_protocol_repair"]["received_tool_call_count"] == 2


def test_single_tool_repair_audit_redacts_rejected_tool_names():
    invalid = replace(_response(), tool_calls=[
        ToolCall(id="one", name="sk-or-v1-dummy-secret-for-test", arguments={}),
        ToolCall(id="two", name="propose", arguments={}),
    ])
    runtime = _Runtime(invalid)
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    with pytest.raises(AgentHarnessError) as caught:
        run_single_tool_attempt(harness, _attempt())
    assert "dummy-secret-for-test" not in json.dumps(caught.value.to_dict())


def test_single_tool_repair_honors_cancellation_and_single_tool_contract():
    harness = MagicMock()
    harness.run_attempt.side_effect = AgentHarnessError("invalid_tool_call_count", "rejected")
    with pytest.raises(AgentHarnessError):
        run_single_tool_attempt(harness, _attempt(cancellation_requested=lambda: True))
    assert harness.run_attempt.call_count == 1
    harness.reset_mock()
    with pytest.raises(ValueError, match="exactly one"):
        run_single_tool_attempt(harness, _attempt(maximum_tool_calls=2))
    harness.run_attempt.assert_not_called()


class _CharacterTokenizer:
    def encode(self, text, *, add_special_tokens=False):
        del add_special_tokens
        return list(text)


class _Runtime:
    def __init__(self, response: ChatCompletion) -> None:
        self.response = response
        self.calls: list[dict] = []

    def chat_completion(
        self,
        *,
        messages,
        tools,
        temperature=0.0,
        max_tokens=4096,
        seed=None,
        tool_choice=None,
    ):
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "seed": seed,
                "tool_choice": tool_choice,
            }
        )
        return self.response

    def status(self):
        return {"type": "test", "model": "test-model"}

    def select_model(self, *, task, preferred_model=None):
        del task, preferred_model
        return _descriptor()


def _descriptor() -> ModelDescriptor:
    return ModelDescriptor(
        id="test-model",
        name="Test Model",
        provider="test",
        context_window=4000,
        max_tokens=300,
        supports_tools=True,
        tokenizer_id="test-tokenizer",
    )


def _response(tool_name: str = "propose") -> ChatCompletion:
    return ChatCompletion(
        content=None,
        tool_calls=[
            ToolCall(id="call-1", name=tool_name, arguments={"value": 1})
        ],
        usage=TokenUsage(10, 5, 15),
        model="test-model",
        finish_reason="tool_calls",
    )


def _manager(runtime: _Runtime) -> ModelAwareContextManager:
    return ModelAwareContextManager(
        runtime=runtime,
        task="test",
        policy=ContextManagementPolicy(
            output_reserve_tokens=300,
            minimum_safety_margin_tokens=10,
            safety_margin_ratio=0,
        ),
        token_counter=HuggingFaceTokenCounter(
            _CharacterTokenizer(),
            tokenizer_id="test-tokenizer",
        ),
        model_descriptor=_descriptor(),
    )


def _builder(authoritative, continuity, advisory, context_policy):
    payload = {
        "authoritative": authoritative,
        "continuity": continuity,
        "advisory": advisory,
        "context_policy": context_policy,
    }
    return [
        {"role": "system", "content": "system"},
        {
            "role": "user",
            "content": json.dumps(payload, sort_keys=True),
        },
    ], [
        {
            "type": "function",
            "function": {
                "name": "propose",
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                },
            },
        }
    ]


def _attempt(**overrides) -> AgentHarnessAttempt:
    values = dict(
        role="mission_agent",
        run_id="run-1",
        scope="mission",
        context_id="context-1",
        authoritative={"snapshot_id": "snapshot-1"},
        continuity={"iteration": 1},
        advisory={"memory": [{"record_id": "memory-1"}]},
        build_request=_builder,
    )
    values.update(overrides)
    return AgentHarnessAttempt(**values)


def test_harness_enforces_context_fit_and_returns_manifest() -> None:
    runtime = _Runtime(_response())
    traces: list[dict] = []
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
        trace_sink=traces.append,
    )

    result = harness.run_attempt(_attempt())

    assert result.tool_calls[0].name == "propose"
    assert result.context_manifest["context_id"] == "context-1"
    assert runtime.calls[0]["max_tokens"] == 300
    assert runtime.calls[0]["tool_choice"] == "required"
    sent_payload = json.loads(runtime.calls[0]["messages"][1]["content"])
    assert sent_payload["authoritative"]["snapshot_id"] == "snapshot-1"
    assert traces[0]["harness_id"] == "fireclaw.provider"
    assert traces[0]["classification"] == "ok"


@pytest.mark.parametrize("minimum", [0, 1])
def test_native_tool_requirement_reaches_http_without_forcing_optional_reports(minimum):
    import httpx
    from fireclaw_core.provider.provider import OpenAICompatProvider
    from fireclaw_core.provider.provider_runtime import SimpleProviderRuntime

    received = []

    def handler(request):
        body = json.loads(request.content)
        received.append(body)
        message = {"role": "assistant", "content": "read-only report"}
        if body.get("tool_choice") == "required":
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "native-call", "type": "function", "function": {
                    "name": "propose", "arguments": '{"value":1}',
                },
            }]}
        return httpx.Response(200, json={"model": "test-model", "choices": [{
            "finish_reason": "tool_calls" if message.get("tool_calls") else "stop", "message": message,
        }], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})

    provider = OpenAICompatProvider(base_url="http://localhost:8080", api_key="test-only",
                                    transport=httpx.MockTransport(handler))
    runtime = SimpleProviderRuntime(provider, "test-model")
    harness = ProviderAgentHarness(provider_runtime=runtime, context_manager=_manager(runtime))
    result = harness.run_attempt(_attempt(minimum_tool_calls=minimum))
    if minimum:
        assert received[0]["tool_choice"] == "required"
        assert len(result.tool_calls) == 1
    else:
        assert "tool_choice" not in received[0]
        assert result.response.content == "read-only report" and not result.tool_calls


def test_harness_emits_context_and_provider_stage_timings() -> None:
    runtime = _Runtime(_response())
    stages: list[tuple[str, dict]] = []
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
    )

    harness.run_attempt(
        _attempt(
            stage_sink=lambda stage, payload: stages.append(
                (stage, dict(payload))
            )
        )
    )

    assert [stage for stage, _ in stages] == [
        "context_fit",
        "provider_request",
    ]
    assert all(payload["duration_ms"] >= 0 for _, payload in stages)
    assert stages[0][1]["input_tokens"] > 0
    assert stages[1][1]["model"] == "test-model"


def test_harness_forwards_and_traces_optional_seed() -> None:
    runtime = _Runtime(_response())
    traces: list[dict] = []
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
        trace_sink=traces.append,
    )

    harness.run_attempt(_attempt(seed=17, temperature=0.25))

    assert runtime.calls[0]["seed"] == 17
    assert runtime.calls[0]["temperature"] == 0.25
    assert traces[0]["seed"] == 17
    assert traces[0]["temperature"] == 0.25


def test_harness_rejects_unexposed_tool_after_provider_call() -> None:
    runtime = _Runtime(_response("direct_robot_motion"))
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
    )

    with pytest.raises(AgentHarnessError) as error:
        harness.run_attempt(_attempt())

    assert error.value.code == "unexpected_tool_name"
    assert len(runtime.calls) == 1


def test_harness_rejects_malformed_tool_schema_before_provider_call() -> None:
    runtime = _Runtime(_response())
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
    )

    def malformed_builder(*_args):
        return [{"role": "user", "content": "test"}], [
            {"type": "function", "function": {"name": "broken"}}
        ]

    with pytest.raises(AgentHarnessError) as error:
        harness.run_attempt(_attempt(build_request=malformed_builder))

    assert error.value.code == "malformed_tool_schema"
    assert runtime.calls == []


def test_harness_honors_cancellation_before_provider_call() -> None:
    runtime = _Runtime(_response())
    harness = ProviderAgentHarness(
        provider_runtime=runtime,
        context_manager=_manager(runtime),
    )

    with pytest.raises(AgentHarnessError) as error:
        harness.run_attempt(
            _attempt(cancellation_requested=lambda: True)
        )

    assert error.value.code == "cancelled_before_provider_call"
    assert runtime.calls == []
