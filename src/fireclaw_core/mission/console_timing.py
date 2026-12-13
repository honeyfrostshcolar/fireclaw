"""Local console timing without prompts, credentials or action grants."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from typing import Any

_CONFIRMATION_STAGES = {'artifact_validation', 'profile_validation', 'readiness_recheck',
                        'plan_validation', 'artifact_consume', 'enqueue_and_audit'}


class ConsoleTimingRecorder:
    def __init__(self, path: Path):
        self.path = path
        self._lock = Lock()

    def __call__(self, event: dict[str, Any]) -> None:
        allowed = {'event', 'timestamp', 'monotonic_seconds', 'artifact_id', 'session_id',
                   'mission_id', 'duration_ms', 'confirmed', 'status'}
        record = {key: value for key, value in event.items() if key in allowed
                  and isinstance(value, (str, int, float, bool))}
        timing = event.get('server_timing')
        if isinstance(timing, dict):
            record['server_timing'] = {key: value for key, value in timing.items()
                if key in {'server_received_at', 'artifact_consumed_at', 'completed_at', 'total_ms'}
                and isinstance(value, (str, int, float))}
            stages = timing.get('stages_ms')
            record['server_timing']['stages_ms'] = {
                str(key)[:80]: value for key, value in (stages.items() if isinstance(stages, dict) else ())
                if key in _CONFIRMATION_STAGES and isinstance(value, (int, float))}
        encoded = (json.dumps(record, ensure_ascii=False) + '\n').encode()
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                view = memoryview(encoded)
                while view:
                    view = view[os.write(descriptor, view):]
            finally:
                os.close(descriptor)
