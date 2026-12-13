"""Offline regression tests for the companion wizard shipped separately from 0.1.0."""
from __future__ import annotations

import json

import pytest

from fireclaw_core.infra import ai_setup as wizard


@pytest.mark.parametrize("bad", [
    "http://example.org/v1", "https://key@example.org", "https://example.org/v1?key=private",
    "https://example.org/v1/chat/completions", "file:///tmp/model", "https://example.org/#test",
    "http://localhost.evil.invalid/v1", "https://example.org\n/v1",
])
def test_invalid_destination(bad):
    with pytest.raises(ValueError):
        wizard.check_url(bad)


@pytest.mark.parametrize("url", [url for _, url in wizard.PRESETS.values() if url])
def test_presets(url):
    wizard.check_url(url)


def answers(monkeypatch, *lines):
    inputs = iter(lines)
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
    monkeypatch.setattr(wizard, "getpass", lambda prompt: "dummy-api-secret")


def test_cancel_or_decline_never_contacts_provider(monkeypatch, tmp_path):
    store = wizard.SecretManager(tmp_path / "isolated" / "credentials.json")
    monkeypatch.setattr(wizard, "complete", lambda *_: pytest.fail("No consent to send"))
    answers(monkeypatch, "q")
    wizard.run(store)
    answers(monkeypatch, "3", "model-id", "")
    wizard.run(store)
    assert not store.credentials_file.exists()


def test_only_saved_after_test_and_opt_in(monkeypatch, tmp_path, capsys):
    store = wizard.SecretManager(tmp_path / "isolated" / "credentials.json")
    monkeypatch.setattr(wizard, "complete", lambda settings, question: "OK")
    answers(monkeypatch, "3", "model-id", "y", "", "q")
    wizard.run(store)
    assert not store.credentials_file.exists()
    answers(monkeypatch, "3", "model-id", "y", "y", "q")
    wizard.run(store)
    old = store.credentials_file.read_bytes()
    assert store.credentials_file.stat().st_mode & 0o777 == 0o600

    def denied(*_):
        raise wizard.ProviderAPIError(401, "dummy-api-secret")

    monkeypatch.setattr(wizard, "complete", denied)
    answers(monkeypatch, "3", "1", "different-model", "y", "q")
    wizard.run(store)
    assert store.credentials_file.read_bytes() == old
    output = capsys.readouterr().out
    assert "401" in output and "dummy-api-secret" not in output
    answers(monkeypatch, "4", "y")
    wizard.run(store)
    assert json.loads(store.credentials_file.read_text()) == {}


def test_planner_uses_only_the_virtual_robot(monkeypatch, capsys):
    settings = wizard.Settings("https://example.invalid/v1", "demo", "dummy-api-secret")
    from fireclaw_core.provider.provider import ChatCompletion, TokenUsage, ToolCall

    def respond(self, messages, model, **kwargs):
        assert model == "demo"
        assert "preview-1" in str(messages)
        assert kwargs["tools"][0]["function"]["name"] == "create_mission_plan"
        return ChatCompletion(
            content=None, model=model, usage=TokenUsage(10, 10, 20), finish_reason="tool_calls",
            tool_calls=[ToolCall(id="fixture", name="create_mission_plan", arguments={
                "intent": "search", "subtasks": [{
                    "robot_id": "preview-1", "command": "前往坐标 (2, 1) 搜索受困人员",
                    "capability_required": "victim_search", "execution_group": 0,
                    "target": {"frame_id": "map", "pose": {"x": 2.0, "y": 1.0, "yaw": 0.0}},
                }],
            })],
        )

    monkeypatch.setattr(wizard.OpenAICompatProvider, "chat_completion", respond)
    wizard.preview(settings, "前往坐标 (2, 1) 搜索受困人员")
    assert "任务规划通过" in capsys.readouterr().out
