"""Image-provider transport deadlines with in-process fake HTTP, no network."""

import asyncio
import json
import time

import httpx
import pytest

from fireclaw_core.provider.provider import OpenAICompatProvider, ProviderError, ProviderTimeoutError


def _provider(transport, **kwargs):
    return OpenAICompatProvider(
        "http://127.0.0.1:9999", "fixture-key", transport=transport,
        total_timeout_seconds=0.2, **kwargs,
    )


@pytest.mark.parametrize("max_tokens", [1600, 4096])
def test_image_message_passthrough_with_deadline_and_no_tools(max_tokens):
    captured = []
    def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "vision-test", "choices": [{"message": {"content": '{"summary":"ok","entities":[]}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })
    parts = [{"type": "text", "text": "test"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,ZmFrZQ=="}}]
    result = _provider(httpx.MockTransport(handler)).chat_completion(
        [{"role": "user", "content": parts}], "vision-test", max_tokens=max_tokens,
    )
    assert result.content == '{"summary":"ok","entities":[]}'
    assert captured[0]["messages"][0]["content"] == parts
    assert captured[0]["max_tokens"] == max_tokens
    assert "tools" not in captured[0]


def test_slow_stream_is_canceled_and_closed_at_total_deadline():
    class Stream(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            yield b"{"
            await asyncio.sleep(2)  # Canceled after 0.2s, no waiting server.
            yield b"}"
        async def aclose(self):
            self.closed = True
    stream = Stream()
    async def handler(request):
        return httpx.Response(200, stream=stream)
    started = time.monotonic()
    with pytest.raises(ProviderTimeoutError, match="deadline"):
        _provider(httpx.MockTransport(handler)).chat_completion([], "vision-test")
    assert time.monotonic() - started < 1.5
    assert stream.closed


@pytest.mark.parametrize("headers", [{"Content-Length": "10000"}, {"Content-Length": "not-a-number"}, {}])
def test_deadline_transport_keeps_response_byte_limit(headers):
    with pytest.raises(ProviderError):
        _provider(httpx.MockTransport(lambda request: httpx.Response(
            200, content=b"x" * 10000, headers=headers,
        )), max_response_bytes=100).chat_completion([], "v")


@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf")])
def test_invalid_total_timeout_rejected(timeout):
    with pytest.raises(ValueError, match="total timeout"):
        OpenAICompatProvider("http://127.0.0.1:9999", "fixture", total_timeout_seconds=timeout)
