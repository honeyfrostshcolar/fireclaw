"""Run the installed simulation planner offline, with no ROS, model or actuators."""

from __future__ import annotations

import json
from pathlib import Path

from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost


def check(plugin: Path) -> None:
    manifest = json.loads((plugin / "fireclaw.plugin.json").read_text(encoding="utf-8"))
    binding = "config/gazebo_fleet.json"
    fleet = json.loads((plugin / binding).read_text(encoding="utf-8"))
    ids = [member["robot_id"] for member in fleet["members"]]
    host = FireClawPluginHost()
    load_fireclaw_extensions(
        host, (plugin,), mode="simulation", role="mission_agent",
        plugin_configs={manifest["id"]: {"enabled": True, "binding_file": binding}},
        services={"adapter": "ros1"}, strict=True,
    )
    for tool in ("plan_formation_routes", "infer_formation_leader", "assign_formation_leader"):
        if host.get("tool", tool) is None:
            raise RuntimeError(f"Missing formation tool: {tool}")
    propose = host.get("tool", "propose_joint_formation").value.handler
    for count in (2, 3):
        plan = propose({
            "operation_id": f"offline-check-{count}",
            "robot_ids": ids[:count],
            "profile_id": "column_0_6m",
            "reference_goal": {"frame_id": "map", "x": 0.2, "y": -0.5, "yaw": 0.0},
        })
        if len(ids) < count or [node["robot_id"] for node in plan["nodes"]] != ids[:count]:
            raise RuntimeError("Unexpected formation plan")
    print(f"编队插件 {manifest['version']} 自检通过。双车和三车计划均已生成，领航切换工具已加载。")
    print("本次仅检查离线规划，未连接机器人或运行 PPO 模型。仿真步骤见 extensions/formation-abc-swarm/USAGE.md。")


if __name__ == "__main__":
    check(Path(__file__).resolve().parents[1])
