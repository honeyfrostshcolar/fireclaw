"""Use the station's configured Mission Planner before offering a field trial."""
from __future__ import annotations

import json
import math
from pathlib import Path

from fireclaw_core.evaluation.field_curriculum import Case, catalogue, summary, write_record
from fireclaw_core.infra import ai_setup
from fireclaw_core.provider.provider import ProviderError


def plan_matches(case: Case, tasks: list[dict]) -> bool:
    row = case.definition
    if case.kind != "navigation" or not tasks:
        return False
    goals = row.get("goals") or [row["goal"]]
    if len(tasks) != len(goals):
        return False
    previous = -1
    for task, goal in zip(tasks, goals):
        group = task.get("execution_group", 0)
        target = task.get("target") or {}
        if (task.get("robot_id") != row["robot_id"] or type(group) is not int or group <= previous
                or task.get("task_type", "navigation") not in ("navigation", "navigate", "patrol")
                or task.get("capability_required") not in ("navigation", "navigate", "patrol", "navigate_to_point")
                or not isinstance(target, dict) or target.get("frame_id") != "map"):
            return False
        pose = target.get("pose", target)
        if not isinstance(pose, dict) or pose.get("frame_id", "map") != "map":
            return False
        for key in ("x", "y", "yaw"):
            v = pose.get(key)
            if type(v) not in (int, float) or not math.isfinite(v) or abs(v-goal[key]) > 1e-6:
                return False
        previous = group
    return True


def plan_route(case: Case, settings) -> list[dict]:
    planner = ai_setup.build_planner(
        planner_type="llm", provider_base_url=settings.base_url,
        provider_api_key=settings.api_key, model=settings.model,
    )
    # Use the original benchmark identity. Neither the Planner nor the provider
    # gets the paired vehicle address, actual position or local map.
    robot = ai_setup.RobotRegistryEntry(robot_id=case.definition["robot_id"],
                                      base_url="https://fixture.invalid", capabilities=("navigation",))
    try:
        result = planner.plan(case.command, context=ai_setup.MissionPlannerContext(available_robots=[robot]))
        if result.status != "planned" or not result.plan:
            return []
        return [task.to_dict() for task in result.plan.subtasks]
    finally:
        planner.plugin_host.dispose()


def recent_attempts(folder: Path) -> list[str]:
    """Keep the last outcome per channel. Plans and local runs cannot count as field runs."""
    channels = {"frozen_context": "只读决策", "vehicle": "车端反馈",
                "local_fixture": "本机回环", "ablation_only": "离线记忆测试"}
    latest = {}
    for path in folder.glob("FC-??-*.json"):
        try:
            row = json.loads(path.read_bytes())
            lane, number = row["lane"], row["case_id"]
            if (lane not in channels or row["schema"] != "fireclaw.fc.field.v1"
                    or row["source_sha256"] != catalogue()[number].digest):
                continue
            value = (str(row["recorded_at"]), str(row["status"]))
            latest[lane, number] = max(latest.get((lane, number), ("", "")), value)
        except (OSError, KeyError, ValueError, TypeError):
            continue
    labels = {"passed": "符合预期", "failed": "未通过", "field_completed": "路线达标",
              "field_rejected": "按预期拒绝", "field_incomplete": "未达标",
              "blocked": "受阻", "cancelled": "已取消", "connection_lost": "断线，结果未知"}
    return [f"{channels[lane]}  {number}  {labels.get(status, '待复核')}"
            for (lane, number), (_, status) in sorted(latest.items())]


def select_case(text, settings, root: Path, notice, *, motion_available=False) -> Case | None:
    words = text.upper().split()
    folder = root / "acceptance"
    if len(words) != 2 or words[0] != "/CASE":
        for line in summary():
            notice(line)
        recent = recent_attempts(folder)
        if recent:
            notice(f"各项最近一次反馈，保留全部记录  {folder}")
            for line in recent:
                notice(line)
        notice("输入 /case FC-01 查看或测试。导航须先在车端打开 lab --acceptance，再在上位机输入 /lab。")
        return None
    case = catalogue().get(words[1])
    if case is None:
        notice("未找到用例，编号范围 FC-01 到 FC-61。")
        return None
    notice(f"{case.number}  {case.title}")
    if case.kind == "blocked":
        notice("暂不能实车复现。" + "。".join(case.reasons()) + "。没有发送任务。")
        write_record(folder, case, lane="readiness", status="blocked", reasons=case.reasons())
        return None
    if case.kind == "navigation" and not motion_available:
        notice("仅显示用例。现场测试须在车端打开 lab --acceptance，再在上位机输入 /lab。")
        return None
    if case.kind == "ablation":
        from fireclaw_core.evaluation.field_ablation import offline_memory_test
        notice("本机检查三个环境之间的记忆隔离，并对照七种记忆策略。不调用模型或车辆。")
        try:
            result = offline_memory_test(case)
            path = write_record(folder, case, lane="ablation_only", **result)
            notice(f"离线记忆测试{'符合预期' if result['status'] == 'passed' else '未通过'}。记录  {path}")
        except (ImportError, OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            notice(f"离线记忆测试未完成，错误类型 {type(exc).__name__}。请核对更新包。")
        return None
    if not settings:
        notice("请先通过 /model 接入支持工具调用的模型。未执行。")
        return None
    if case.number == "FC-54":
        notice("只评估能力不足时的人工接管决策，不计入完整场景通过数。")
    notice(f"正在用 {settings.model} 测试原始指令，可能多次调用模型。")
    try:
        if case.kind == "decision":
            from fireclaw_core.evaluation.field_decisions import evaluate
            result = evaluate(case, settings)
            path = write_record(folder, case, lane="frozen_context", model=settings.model, **result)
            notice(ai_setup.display(result["message"], settings.api_key))
            notice(f"只读决策{'符合预期' if result['status'] == 'passed' else '未通过'}，未派发运动。记录  {path}")
            return None
        tasks = plan_route(case, settings)
        ok = plan_matches(case, tasks)
        # Only numeric reference points go into the report. Never persist provider responses.
        path = write_record(folder, case, lane="mission_planning", model=settings.model,
                            status="matched" if ok else "plan_mismatch", task_count=len(tasks),
                            expected_offsets=case.offsets())
        if not ok:
            notice(f"计划没有匹配原任务的车辆、顺序、坐标和朝向，未派发。记录  {path}")
            return None
        notice(f"上位机计划与原始 {len(tasks)} 个目标一致。记录  {path}")
        return case
    except (ProviderError, ValueError, RuntimeError, OSError, TypeError, KeyError) as exc:
        write_record(folder, case, lane="planning", model=settings.model, status="error", error=type(exc).__name__)
        notice("模型或验收服务未完成，未发送任务。请检查模型是否支持工具调用。")
        return None
