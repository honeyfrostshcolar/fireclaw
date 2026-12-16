"""FC reference definitions and the restricted single-vehicle field protocol.

A reference command is a test input to the planner, never an absolute destination
on a real map. Neither archived simulator results nor a plan are motion evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
import json
import math
from pathlib import Path
from typing import Any
from uuid import uuid4
from datetime import datetime, timezone

NAVIGATION = frozenset({"FC-01", "FC-02", "FC-03", "FC-04", "FC-05", "FC-06", "FC-07", "FC-08", "FC-10"})
DECISIONS = {
    "FC-23": "blocked_access", "FC-25": "unavailable_actuator", "FC-26": "offline_member",
    "FC-29": "clarify_location", "FC-30": "stale_access", "FC-54": "unavailable_actuator",
}
# Original staging poses in tools/simulation/curriculum_fixtures.py.
STARTS = {"gazebo_turtlebot3": (-2., -.5), "gazebo_turtlebot3_2": (-2., .8)}
LEVELS = ("单点导航", "多步任务", "多车调度", "编队", "综合处置", "异常和澄清",
          "具身记忆", "真实场景推理", "探索与记忆")


@dataclass(frozen=True)
class Case:
    number: str
    level: int
    version: str
    digest: str
    definition: dict[str, Any]
    position_limit: float
    yaw_limit: float

    @property
    def command(self) -> str:
        item = self.definition
        return item.get("command") or next(
            (phase["command"] for phase in item["phases"] if phase.get("command")), item["title"])

    @property
    def title(self) -> str:
        return self.definition.get("title") or self.command

    @property
    def kind(self) -> str:
        if self.number == "FC-42":
            return "ablation"
        if self.number in NAVIGATION:
            return "navigation"
        if self.number in DECISIONS:
            return "decision"
        return "blocked"

    def reasons(self) -> list[str]:
        if self.kind != "blocked":
            return []
        reasons = []
        if self.definition.get("multi_robot") or self.level in (3, 4) or self.number in {"FC-27", "FC-28"}:
            reasons.append("需要多车和协同调度")
        if self.level == 4 or self.number in {"FC-27", "FC-28"}:
            reasons.append("实车编队执行尚未接入")
        if self.definition.get("visual") or self.level >= 7:
            reasons.append("需要现场图像和视觉记忆链路")
            if self.level >= 7 and self.number != "FC-60":
                reasons.append("需要对应场地的定位证据和记忆")
        if self.level == 9:
            reasons.append("仅二维建图不能满足原视觉验收条件")
        return reasons or ["尚未接入该场景的实车执行器"]

    def offsets(self) -> list[tuple[float, float, float]]:
        if self.number not in NAVIGATION:
            raise ValueError("No approved navigation case")
        row = self.definition
        x, y = STARTS[row["robot_id"]]
        # A negative-control obstacle at the original 42 cm range would
        # violate the chassis' preflight clearance. Shift the staging line
        # back for this stationary inspection only. Preserve inter-point deltas.
        if row.get("expected_first_failure"):
            x -= .60
        route = []
        for goal in row.get("goals") or [row["goal"]]:
            dx, dy, yaw = round(goal["x"] - x, 6), round(goal["y"] - y, 6), goal["yaw"]
            bound = 1.25 if row.get("expected_first_failure") else 1.
            if (goal["frame_id"] != "map" or not 0 <= math.hypot(dx, dy) <= bound
                    or not abs(yaw) <= math.pi):
                raise ValueError("Invalid field waypoint")
            route.append((dx, dy, float(yaw)))
        if not 1 <= len(route) <= 3:
            raise ValueError("Invalid route size")
        return route


@lru_cache(maxsize=1)
def catalogue() -> dict[str, Case]:
    result = {}
    for level in range(1, 10):
        data = files("fireclaw_core.resources.curriculum").joinpath(f"level{level}_cases.json").read_bytes()
        suite = json.loads(data)
        for row in suite["cases"]:
            number = row["case_id"]
            if number != f"FC-{len(result) + 1:02d}":
                raise ValueError("FC catalogue sequence mismatch")
            result[number] = Case(number, level, suite["suite_version"], sha256(data).hexdigest(), row,
                                  suite.get("position_tolerance_m", 0.), suite.get("yaw_tolerance_rad", 0.))
    if len(result) != 61:
        raise ValueError("Incomplete FC catalogue")
    return result


def inventory() -> dict[str, Any]:
    rows = [dict(case_id=case.number, level=case.level, title=case.title, kind=case.kind,
                 suite_version=case.version, source_sha256=case.digest, reasons=case.reasons(),
                 status="blocked" if case.kind == "blocked" else "not_run")
            for case in catalogue().values()]
    return dict(status="catalogue", total=len(rows), cases=rows, engineering_accepted=False,
                motion_authorized=False)


def summary() -> list[str]:
    lines = ["原始 FC 验收目录 · 现场对照，未运行不计通过"]
    for i, name in enumerate(LEVELS, 1):
        group = [c for c in catalogue().values() if c.level == i]
        labels = []
        for kind, label in (("navigation", "导航"), ("decision", "只读决策"), ("ablation", "离线记忆测试")):
            ids = [c.number[-2:] for c in group if c.kind == kind]
            if ids:
                labels.append(label + " " + "、".join(ids))
        total = sum(c.kind == "blocked" for c in group)
        if total:
            labels.append(f"{total} 项缺设备或实车适配")
        lines.append(f"{group[0].number}–{group[-1].number} {name}  " + "  ".join(labels))
    return lines


def write_record(folder: Path, case: Case, **fields: Any) -> Path:
    """New local artifact per attempt. Never replace a previous failure."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{case.number}-{uuid4().hex}.json"
    record = dict(fields, schema="fireclaw.fc.field.v1", case_id=case.number, level=case.level,
                  suite_version=case.version, source_sha256=case.digest,
                  recorded_at=datetime.now(timezone.utc).isoformat(),
                  engineering_accepted=False, gazebo_reproduction=False)
    data = json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(data + "\n")
    return path
