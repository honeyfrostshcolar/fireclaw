from __future__ import annotations

import json

import pytest

from fireclaw_core.mission.conversation import ConversationHistory


def test_transcript_survives_restart_and_is_principal_and_conversation_scoped(tmp_path):
    path = tmp_path / "conversation.jsonl"
    history = ConversationHistory(path)
    history.append(operator_id="alice", conversation_id="demo", role="user",
                   content={"text": "检查点 (1.48, -1.58)", "conversation_id": "demo"},
                   mission_id="preview-first", planning_session_id="planning-first")
    history.append(operator_id="alice", conversation_id="demo", role="assistant",
                   content={"text": "规划失败：目标校验拒绝。", "conversation_id": "demo"},
                   mission_id="preview-first")
    restarted = ConversationHistory(path)
    recent = restarted.recent("alice", "demo")
    assert len(recent) == 2
    assert "规划失败" in json.dumps(recent, ensure_ascii=False)
    assert restarted.recent("bob", "demo") == []
    assert restarted.recent("alice", "another") == []
    assert restarted.conversation_for_planning_session("bob", "planning-first") is None
    assert restarted.conversation_for_planning_session("alice", "planning-first") == "demo"


def test_recent_context_is_bounded_without_discarding_stored_messages(tmp_path):
    history = ConversationHistory(tmp_path / "conversation.jsonl")
    for index in range(30):
        history.append(operator_id="alice", conversation_id="demo", role="user",
                       content={"text": f"message-{index}:" + "x" * 9000})
    recent = history.recent("alice", "demo")
    assert len(recent) == 12
    assert all(item["content"]["truncated"] for item in recent)
    assert recent[0]["history_omitted_count"] == 18
    assert len(history.records("alice", "demo")) == 30
    assert len(history.records("alice", "demo")[0].content["content"]["text"]) > 9000


def test_answering_a_question_does_not_replace_the_discussed_task():
    history = ConversationHistory()
    for mission_id, status in [("mission-task", "failed"), ("preview-question", "answered")]:
        history.append(operator_id="alice", conversation_id="demo", role="assistant",
                       content={"status": status}, mission_id=mission_id)
    assert history.mission_ids("alice", "demo") == ["mission-task"]


def test_transcript_and_replay_do_not_expose_nested_execution_grants(tmp_path):
    path = tmp_path / "conversation.jsonl"
    history = ConversationHistory(path)
    history.append(operator_id="alice", conversation_id="demo", role="context", content={
        "nested": [{"plan_token": "one-use-physical-grant", "api_key": "private-provider-credential"}],
    })
    raw = path.read_text(encoding="utf-8")
    assert "one-use-physical-grant" not in raw
    assert "private-provider-credential" not in raw
    assert "***" in raw


@pytest.mark.parametrize("value", ["../other", "", 123, "a" * 129])
def test_invalid_conversation_identifiers_are_rejected(value):
    with pytest.raises(ValueError):
        ConversationHistory.validate_id(value)
