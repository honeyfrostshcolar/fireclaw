"""Local station conversations, deliberately outside the mission and vehicle runtimes."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from fireclaw_core.infra import ai_setup
from fireclaw_core.infra.log_redaction import redact_secrets
from fireclaw_core.infra.user_setup import _atomic_replace_json, _private_child_directory, _safe_child
from fireclaw_core.mission.conversation import ConversationHistory

_INSTRUCTIONS = (
    "你是 FireClaw 上位机的对话助手。当前只提供文字帮助，不能查看车端数据或执行任务。"
    "不要声称已连接、观察或控制机器人。要预览虚拟车任务请提示用户输入 /plan 加任务描述。"
)
_MAX_TURNS = 6
_MAX_CONTEXT_CHARS = 12000
_SESSION_ID = re.compile(r"default|[a-f0-9]{12}")


class StationChat:
    """Keep completed turns scoped to one service, credential, model and conversation."""

    def __init__(self, settings: ai_setup.Settings, root: Path | None) -> None:
        self.settings = settings
        self.folder: Path | None = None
        self.sessions: dict[str, ConversationHistory] = {}
        current = "default"
        if root is not None:
            scope = sha256(json.dumps(
                [settings.base_url, settings.model, settings.api_key]
            ).encode()).hexdigest()
            self.folder = _private_child_directory(_private_child_directory(root, "station-chat"), scope)
            active = _safe_child(self.folder, "active.json")
            if active.exists():
                current = json.loads(active.read_text("utf-8"))["session"]
        self._open(current, remember=False)

    def _open(self, session: str, *, remember: bool) -> None:
        if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
            raise ValueError("Invalid station chat session")
        if self.folder is not None:
            path = _safe_child(self.folder, session + ".jsonl")
            if not path.exists():
                path.touch(mode=0o600, exist_ok=False)
            if not path.is_file():
                raise ValueError("Invalid station chat transcript")
            history = ConversationHistory(path)
            if remember:
                _atomic_replace_json(_safe_child(self.folder, "active.json"), {"session": session})
        else:
            history = self.sessions.setdefault(session, ConversationHistory())
        self.history = history
        self.current = session

    def new(self) -> None:
        self._open(uuid4().hex[:12], remember=True)

    def session_ids(self) -> list[str]:
        if self.folder is None:
            return list(reversed(self.sessions))
        return [
            path.stem for path in sorted(
                (p for p in self.folder.glob("*.jsonl")
                 if not p.is_symlink() and p.is_file() and _SESSION_ID.fullmatch(p.stem)),
                key=lambda p: p.stat().st_mtime_ns, reverse=True,
            )
        ]

    def session_label(self, session: str) -> str:
        if not _SESSION_ID.fullmatch(session):
            raise ValueError("Invalid station chat session")
        if self.folder is None:
            history = self.sessions[session]
        else:
            history = ConversationHistory(_safe_child(self.folder, session + ".jsonl"))
        records = history.records("station", session)
        if not records:
            return "空对话"
        when = datetime.fromisoformat(records[-1].created_at).astimezone().strftime("%m-%d %H:%M")
        title = " ".join(records[0].content["content"]["text"].split())
        return f"{when}  {title[:36]}"

    def resume(self, session: str) -> bool:
        if session not in self.session_ids():
            return False
        self._open(session, remember=True)
        return True

    def turns(self) -> list[tuple[str, str]]:
        # Never replay a partial turn after an interrupted write.
        pending: dict[str, str] = {}
        pairs = []
        for record in self.history.records("station", self.current):
            item = record.content
            content = item["content"]
            turn = content["turn"]
            if item["role"] == "user":
                pending[turn] = content["text"]
            elif item["role"] == "assistant" and turn in pending:
                question, answer = pending.pop(turn), content["text"]
                if not isinstance(question, str) or not isinstance(answer, str):
                    raise ValueError("Invalid station chat turn")
                pairs.append((question, answer))
        return pairs

    def messages(self) -> list[dict[str, str]]:
        turns = []
        remaining = _MAX_CONTEXT_CHARS
        for question, answer in reversed(self.turns()[-_MAX_TURNS:]):
            remaining -= len(question) + len(answer)
            if remaining < 0:
                break
            turns.append((question, answer))
        messages = [{"role": "system", "content": _INSTRUCTIONS}]
        for question, answer in reversed(turns):
            messages.extend([
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer},
            ])
        return messages

    def ask(self, question: str) -> str:
        answer = redact_secrets(ai_setup.complete(self.settings, question, history=self.messages()))
        turn = uuid4().hex
        for role, text in (("user", question), ("assistant", answer)):
            self.history.append(operator_id="station", conversation_id=self.current, role=role,
                                content={"turn": turn, "text": text})
        return answer
