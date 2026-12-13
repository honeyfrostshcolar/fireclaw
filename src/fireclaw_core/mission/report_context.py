"""Bounded, source-backed views of completed execution for operator reports.

The authoritative terminal facts and raw trace remain owned by their existing
stores. This projection is advisory input only; it never infers success or a
physical stop from missing evidence, and never changes an execution outcome.
"""
from __future__ import annotations

from collections import Counter
from itertools import islice
import json
import math
from typing import Any

from fireclaw_core.memory.context_sources import sanitize_source


REPORT_TRACE_MAX_CHARS = 24_000
_SUCCESS = {"completed", "succeeded"}
_EVENT_TYPES = {
    "action.succeeded", "action.failed", "action.cancelled", "action.timed_out",
    "task.completed", "task.failed", "task.blocked", "task.cancelled", "task.lost",
    "task.timed_out", "task.escalated", "resource.released", "resource.release_failed",
}
_FIRST_FIELDS = (
    "index", "task_id", "robot_id", "action_id", "event_id", "status", "error",
    "reason_code", "reason", "message", "summary", "runtime_stopped",
    "resource_release_safe", "cancellation_acknowledged", "goal_reached",
    "pose", "frame_id", "x", "y", "yaw", "elapsed_seconds", "timestamp", "observed_at",
    "image_sha256", "position_status", "authority", "confidence",
)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _small(value: Any, budget: int = 2200, depth: int = 0) -> Any:
    """Bound plugin-defined JSON without treating its text as instructions."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        limit = min(800, max(0, budget-40))
        return value if len(value) <= limit else value[:limit] + "…[details omitted]"
    if depth >= 5 or not isinstance(value, (dict, list, tuple)):
        return {"details_omitted": True}
    if isinstance(value, dict):
        keys = [k for k in _FIRST_FIELDS if k in value]
        keys += [k for k in value if k not in keys]
        out: dict[str, Any] = {}
        for key in keys[:32]:
            if not isinstance(key, str):
                continue
            out[key] = _small(value[key], max(80, budget//2), depth+1)
            if _size(out) > budget-100:
                del out[key]
                break
        if len(out) < len(value):
            out["_report_omitted_fields"] = len(value)-len(out)
        return out
    out_list = []
    for item in value[:12]:
        out_list.append(_small(item, max(80, budget//2), depth+1))
        if _size(out_list) > budget-100:
            out_list.pop()
            break
    if len(out_list) < len(value):
        out_list.append({"_report_omitted_items": len(value)-len(out_list)})
    return out_list


def _action_attention(action: dict[str, Any]) -> bool:
    output = action.get("output")
    output = output if isinstance(output, dict) else {}
    return (action.get("status") not in _SUCCESS or bool(action.get("error"))
            or any(key in output and output[key] is not True
                   for key in ("runtime_stopped", "resource_release_safe")))


def _task_view(task: dict[str, Any], index: int) -> tuple[dict[str, Any], Counter[str]]:
    robot_trace = task.get("robot_trace")
    robot_trace = robot_trace if isinstance(robot_trace, dict) else {}
    state = robot_trace.get("state")
    state = state if isinstance(state, dict) else {}
    task_state = state.get("task")
    task_state = task_state if isinstance(task_state, dict) else {}
    result = task.get("result")
    result = result if isinstance(result, dict) else {}
    structured = robot_trace.get("structured_task", result.get("structured_task", {}))
    structured = structured if isinstance(structured, dict) else {}
    row = {key: _small(task[key], 900) for key in (
        "task_id", "robot_id", "status", "command", "created_at", "updated_at", "error") if key in task}
    row.update(index=index+1, source_path=f"/subtasks/{index}")
    for key in ("started_at", "ended_at"):
        if key in task_state:
            row[key] = task_state[key]
    target = structured.get("target", task.get("target"))
    if target is not None:
        row["target"] = _small(target, 1800)
    # A small result receipt also supports legacy traces without action state.
    receipt = {k: result[k] for k in (
        "status", "reason_code", "message", "error", "runtime_stopped", "resource_release_safe",
        "pose", "elapsed_seconds", "requires_intervention") if k in result}
    if receipt:
        row["result"] = _small(receipt, 1800)
    raw_actions = state.get("actions")
    actions = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) else []
    counts: Counter[str] = Counter(str(a.get("status", "unknown")) for a in actions)
    selected = sorted(range(len(actions)), key=lambda i: (not _action_attention(actions[i]), i))[:8]
    views = []
    for i in sorted(selected):
        action = actions[i]
        item = {k: _small(action[k], 900) for k in (
            "action_id", "status", "started_at", "ended_at", "dry_run", "error") if k in action}
        item["tool"] = action.get("skill_name", action.get("name", action.get("action_type")))
        item["index"] = i+1
        if "inputs" in action:
            item["inputs"] = _small(action["inputs"], 1800)
        if "output" in action:
            item["output"] = _small(action["output"], 3200)
        views.append(item)
    row["actions"] = views
    row["action_coverage"] = {"total": len(actions), "included": len(views), "omitted": len(actions)-len(views)}
    event_rows = []
    event_total = 0
    raw_events = robot_trace.get("events")
    for event in raw_events if isinstance(raw_events, list) else []:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type", ""))
        if kind not in _EVENT_TYPES and not kind.startswith(("safety.", "emergency.", "sensor.")):
            continue
        event_total += 1
        item = {k: event[k] for k in ("event_id", "type", "timestamp") if k in event}
        # Successful action/task payloads duplicate the typed facts above.
        if kind not in {"action.succeeded", "task.completed", "resource.released"}:
            item["payload"] = _small(event.get("payload", {}), 1800)
        event_rows.append(item)
    event_rows.sort(key=lambda e: (e.get("type") in {"action.succeeded", "task.completed", "resource.released"}, e.get("timestamp", "")))
    row["evidence_events"] = event_rows[:8]
    row["event_coverage"] = {"relevant": event_total, "included": min(8, event_total), "omitted": max(0, event_total-8)}
    row["needs_attention"] = bool(task.get("status") not in _SUCCESS or task.get("error")
        or result.get("requires_intervention")
        or any(key in result and result[key] is not True for key in ("runtime_stopped", "resource_release_safe"))
        or any(_action_attention(a) for a in actions))
    return row, counts


def project_mission_report_trace(
    trace: dict[str, Any], *, source_ref: str, max_chars: int = REPORT_TRACE_MAX_CHARS,
) -> dict[str, Any]:
    """Keep report facts small, with an immutable original available to read.

    Unsuccessful/uncertain tasks take admission priority. Their original index
    is retained; admission never changes chronology or terminal authority.
    Coverage counts explicitly describe omitted detail, including anomalies.
    """
    if type(max_chars) is not int or max_chars < 3000:
        raise ValueError("Report trace budget must be at least 3000 characters.")
    tasks = [t for t in trace.get("subtasks", []) if isinstance(t, dict)]
    views, action_counts = [], Counter()
    for i, task in enumerate(tasks):
        row, counts = _task_view(task, i)
        views.append(row)
        action_counts.update(counts)
    out = {k: _small(trace[k], 500) for k in (
        "mission_id", "status", "created_at", "updated_at", "subtask_count", "completed_subtask_count", "error", "trace_error") if k in trace}
    out.update(projection="mission_report_v1", source_ref=source_ref, details_complete=False,
        available_fields=list(islice((str(k)[:160] for k in trace), 32)),
        coverage=dict(total_tasks=len(tasks), included_tasks=0, omitted_tasks=len(tasks),
            attention_tasks=sum(v["needs_attention"] for v in views), omitted_attention_tasks=sum(v["needs_attention"] for v in views),
            task_status_counts=dict(Counter(str(t.get("status", "unknown")) for t in tasks)),
            action_status_counts=dict(action_counts), max_chars=max_chars,
            note="Selected execution facts; full source was retained. Missing detail is not proof of absence."),
        subtasks=[])
    selected = []
    for i in sorted(range(len(views)), key=lambda i: (not views[i]["needs_attention"], i)):
        # Reserve space for source metadata, counters and normal JSON spacing.
        candidate = sorted([*selected, i])
        out["subtasks"] = [views[j] for j in candidate]
        if len(json.dumps(out, ensure_ascii=False)) <= max_chars-512:
            selected = candidate
        if len(selected) >= 48:
            break
    out["subtasks"] = [views[j] for j in selected]
    out["coverage"].update(included_tasks=len(selected), omitted_tasks=len(tasks)-len(selected),
        omitted_attention_tasks=sum(v["needs_attention"] for i,v in enumerate(views) if i not in selected))
    out = sanitize_source(out)
    # Oversized unusual identity/status strings must not evade the global cap.
    if len(json.dumps(out, ensure_ascii=False)) > max_chars:
        raise ValueError("Report trace projection exceeds its character budget.")
    return out
