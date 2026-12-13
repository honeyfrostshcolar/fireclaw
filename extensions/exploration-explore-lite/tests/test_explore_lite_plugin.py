from pathlib import Path
from types import SimpleNamespace

from fireclaw_core.agent.agent import FireClawAgent
from fireclaw_core.agent.robot import DryRunRobotAdapter
from fireclaw_core.memory.memory import JsonlMemoryStore
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.task.task_contract import StructuredRobotTask

PLUGIN = Path(__file__).resolve().parents[1]
PLUGIN_ID = "fireclaw.exploration.explore-lite"
SERVICE = f"{PLUGIN_ID}.runtime"
TASK_TYPE = "frontier_exploration"
TOOL = "explore_unknown_area"


def test_structured_task_binds_explorer_parameters_and_blocks_dry_run_motion(tmp_path):
    invocations = []

    def explore(arguments, **_kwargs):
        invocations.append(arguments)
        return {
            "status": "succeeded",
            "data": {
                "runtime_stopped": True,
                "resource_release_safe": True,
                "termination": "planner_stopped",
            },
        }

    agent = FireClawAgent(
        robot=DryRunRobotAdapter(robot_id="robot-1"),
        available_sensors={"lidar"},
        memory=JsonlMemoryStore(tmp_path / "memory.jsonl"),
        extension_paths=(PLUGIN,),
        plugin_configs={PLUGIN_ID: {"enabled": True}},
        plugin_services={"adapter": "ros1", SERVICE: SimpleNamespace(execute=explore, status=dict)},
    )
    task = StructuredRobotTask(
        task_id="explore-test",
        task_type=TASK_TYPE,
        mission_id="map-mission",
        robot_id="robot-1",
        required_skills=[TOOL],
        target={"parameters": {"duration_seconds": 90}},
    )

    result = agent.run_structured_task(task)

    assert result["planning"]["plan"]["steps"] == [
        {"skill_name": TOOL, "inputs": {"duration_seconds": 90}},
    ]
    assert result["status"] == "block", result
    assert invocations == []
    spec = agent.plugin_host.get("physical_capability", TOOL).value
    assert spec.resource_locks == ("robot_motion", "local_navigation")


def test_exploration_tool_is_available_only_for_enabled_ros1_simulation():
    for mode, adapter, active in (
        ("simulation", "ros1", True),
        ("simulation", "mock-ros1", False),
        ("real", "ros1", False),
    ):
        host = FireClawPluginHost()
        report = load_fireclaw_extensions(
            host, (PLUGIN,), mode=mode, role="robot_agent",
            plugin_configs={PLUGIN_ID: {"enabled": True}}, services={"adapter": adapter},
        )
        assert report.ok, report.to_dict()
        assert (host.get("physical_capability", TOOL) is not None) is active


def test_the_runtime_reports_cancellation_proof_in_physical_action_data(tmp_path, monkeypatch):
    host = FireClawPluginHost()
    report = load_fireclaw_extensions(
        host, (PLUGIN,), mode="simulation", role="robot_agent",
        plugin_configs={PLUGIN_ID: {"enabled": True, "output_dir": str(tmp_path)}},
        services={"adapter": "ros1"},
    )
    assert report.ok, report.to_dict()
    runtime = host.get("service", SERVICE).value
    result_factory = runtime.execute.__func__.__globals__["_result"]

    def cancelled(_duration, is_cancelled):
        assert is_cancelled()
        return result_factory("cancelled", "cancelled_by_fireclaw", stopped=True)

    monkeypatch.setattr(runtime, "_execute", cancelled)
    result = runtime.execute({"duration_seconds": 60}, cancellation_requested=lambda: True)
    assert result["data"]["cancellation_acknowledged"]
    assert result["data"]["resource_release_safe"]
    assert runtime.status()["termination"] == "cancelled_by_fireclaw"
    assert runtime.execute({"duration_seconds": 0})["error"] == "invalid_duration"
