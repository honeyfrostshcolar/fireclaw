"""Read-only cross-check of a lab exploration. It is never a vision or hardware pass."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterator

import yaml

from fireclaw_core.evaluation.artifacts import sha256_file


def _rows(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("rb") as source:
        for line in source:
            if line.strip():
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError("Invalid lab log entry")
                yield item


def _map_pair(root: Path, files: dict) -> dict:
    """Only read the two fixed map_saver files in a run beneath the configured output."""
    pgm = Path(files["pgm"])
    meta = Path(files["yaml"])
    if (pgm.name != "map.pgm" or meta != pgm.with_suffix(".yaml")
            or pgm.parent.resolve().parent != root.resolve()
            or any(p.is_symlink() or not p.is_file() for p in (pgm, meta))
            or meta.stat().st_size > 65536):
        raise ValueError("Invalid map paths")
    header = yaml.safe_load(meta.read_bytes())
    if (not isinstance(header, dict) or header.get("image") not in {"map.pgm", str(pgm)}
            or type(header.get("resolution")) not in (int, float)
            or not math.isfinite(header["resolution"]) or header["resolution"] <= 0):
        raise ValueError("Invalid map metadata")
    with pgm.open("rb") as source:
        if source.readline(64).strip() != b"P5":
            raise ValueError("Expected map_saver PGM")
        line = source.readline(256)
        while line.startswith(b"#"):
            line = source.readline(256)
        width, height = map(int, line.split())
        if (min(width, height) <= 0 or source.readline(64).strip() != b"255"
                or pgm.stat().st_size - source.tell() != width * height):
            raise ValueError("Invalid map dimensions or data")
    return dict(width=width, height=height, resolution=header["resolution"],
                pgm_sha256=sha256_file(pgm), yaml_sha256=sha256_file(meta), directory=str(pgm.parent))


def check_exploration(robot, *, memory: Path, maps: Path) -> dict:
    """Inspect the latest finished attempt, including failures. Do not search for a success."""
    event = None
    for row in _rows(robot.event_path):
        if row.get("type") == "lab.explore.finished":
            event = row
    common = dict(motion_authorized=False, gazebo_reproduction=False, engineering_accepted=False,
                  scope="exploration_map_task_memory_only", visual_targets_verified=False)
    if not event:
        return dict(common, status="missing_evidence", detail="未找到已结束的实验探索记录。")
    task, session, data = event["task_id"], event["session_id"], event["payload"]
    if not task or not session or not isinstance(data, dict):
        raise ValueError("Invalid lab exploration event")
    guard = data.get("guard") or {}
    before = (data.get("initial_map") or {}).get("known_area_m2")
    after = (data.get("final_map") or {}).get("known_area_m2")
    growth = (all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in (before, after))
              and after > before)
    try:
        pair = _map_pair(maps, data.get("map_files") or {})
    except (KeyError, ValueError, TypeError, OSError, yaml.YAMLError):
        pair = {}
    matches = []
    for row in _rows(memory):
        if (row.get("robot_id") != robot.robot_id or row.get("mission_id") != session
                or row.get("subtask_id") != task or row.get("record_type") != "skill_invocation"):
            continue
        content = row.get("content") or {}
        output = content.get("output") or {}
        if (content.get("skill_name") == "explore_unknown_area" and isinstance(output, dict)
                and output.get("dry_run") is False and output.get("mode") == "ros1"
                and all(key in data and data[key] == output.get(key)
                        for key in ("initial_map", "final_map", "map_files", "status", "goals_sent", "guard"))
                and row.get("record_id")):
            matches.append(row["record_id"])
    checks = dict(
        goals=type(data.get("goals_sent")) is int and data["goals_sent"] > 0,
        motion=guard.get("motion_observed") is True and guard.get("motion_requested") is True,
        stopped=guard.get("stopped") is True and data.get("runtime_stopped") is True
                and data.get("resource_release_safe") is True,
        map_grew=growth, map_pair=bool(pair), task_memory=bool(matches))
    missing = [name for name, ok in checks.items() if not ok]
    text = ("地图增长、存图与任务记忆可互相核对。" if not missing else
            "证据缺失或不一致  " + ", ".join(missing) + "。")
    if growth:
        text += f"已知区域从 {before:.2f} 增至 {after:.2f} 平方米。"
    text += f"原任务状态 {data.get('status', 'unknown')}。未验证视觉目标或完整覆盖。"
    if pair:
        text += f"地图目录  {pair['directory']}"
    return dict(common, status="evidence_linked" if not missing else "evidence_incomplete",
                detail=text, task_id=task, session_id=session, timestamp=event.get("timestamp"),
                original_status=data.get("status"), termination=data.get("termination"), checks=checks,
                known_area_before_m2=before, known_area_after_m2=after, map=pair, memory_record_ids=matches)

