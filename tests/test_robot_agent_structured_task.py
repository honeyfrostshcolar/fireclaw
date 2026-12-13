from __future__ import annotations

from pathlib import Path

from fireclaw_core.agent.agent import FireClawAgent
from fireclaw_core.agent.robot import DryRunRobotAdapter
from fireclaw_core.memory.memory import JsonlMemoryStore
from fireclaw_core.task.task_contract import StructuredRobotTask


EXTENSIONS = Path(__file__).resolve().parents[1] / "extensions"


def test_robot_agent_executes_plugin_owned_structured_task_without_nl_planner(
    tmp_path: Path,
) -> None:
    robot = DryRunRobotAdapter(robot_id="robot-1")
    agent = FireClawAgent(
        robot=robot,
        memory=JsonlMemoryStore(tmp_path / "memory.jsonl"),
        extension_paths=(EXTENSIONS,),
        plugin_services={"adapter": "dry-run"},
    )
    task = StructuredRobotTask(
        task_id="task-structured",
        task_type="navigate",
        target={
            "frame_id": "map",
            "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
        },
        required_skills=["navigate_to_point"],
        mission_id="mission-1",
        robot_id="robot-1",
        command="human readable text is not used for task decomposition",
    )

    result = agent.run_structured_task(task)

    assert result["status"] == "succeeded"
    assert result["structured_task"]["task_id"] == "task-structured"
    assert [
        step["skill_name"] for step in result["execution"]["steps"]
    ] == ["navigate_to_point"]
    assert not hasattr(robot, "navigate_to_point")
    contribution = agent.plugin_host.get(
        "physical_capability",
        "navigate_to_point",
    )
    assert contribution is not None
    assert contribution.owner_plugin_id == "fireclaw.navigation.move-base"


def test_robot_agent_rejects_invalid_structured_task() -> None:
    agent = FireClawAgent()
    task = StructuredRobotTask(
        task_id="task-invalid",
        task_type="navigate",
        target={
            "frame_id": "map",
            "pose": {"x": 2.0, "y": 1.5, "yaw": 0.0},
        },
        required_skills=[],
    )

    result = agent.run_structured_task(task)

    assert result["status"] in {"clarify", "blocked"}
    assert "required_skills must not be empty" in result["message"]


def test_deterministic_planner_binds_capture_scene_source_and_requires_target_param(
    tmp_path: Path,
) -> None:
    from fireclaw_core.agent.robot_agent import (
        DeterministicRobotAgentPlanner,
        RobotAgentRuntime,
    )
    from fireclaw_core.execution.skill_plugin import PhysicalSkillCatalog
    from fireclaw_core.execution.skills import SkillRegistry
    from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
    from fireclaw_core.plugin.plugin_host import FireClawPluginHost
    from fireclaw_core.safety.safety import SafetyGate
    from fireclaw_plugin_sdk import ObservationHost

    host = ObservationHost(
        "robot-1",
        "vision-test",
        tmp_path / "images",
        lambda messages, tokens: '{"summary": "clear", "entities": []}',
        lambda scope, payload, observed_at: "event-1",
    )
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry,
        (EXTENSIONS / "rgb-vlm",),
        mode="simulation",
        role="robot_agent",
        plugin_configs={"fireclaw.perception.rgb-vlm": {"enabled": True}},
        services={
            "fireclaw.robot-observation.host": host,
            "adapter": "ros1",
        },
    )
    assert report.ok, report.to_dict()

    catalog = PhysicalSkillCatalog(registry)
    capture_plugin = catalog.get("capture_scene")
    assert capture_plugin is not None
    skill_registry = SkillRegistry(skills={})
    skill_registry.register_plugin(
        capture_plugin,
        robot=DryRunRobotAdapter(robot_id="robot-1"),
    )
    runtime = RobotAgentRuntime(
        planner=DeterministicRobotAgentPlanner(skill_catalog=catalog)
    )
    runtime.bind_skill_catalog(catalog)

    valid_task = StructuredRobotTask(
        task_id="task-vis-1",
        task_type="visual_observation",
        target={
            "frame_id": "map",
            "parameters": {
                "source": "current_camera",
                "observation_pose": {"frame_id": "map", "x": 1.0, "y": 0.0, "yaw": 0.0},
            },
        },
        required_skills=["capture_scene"],
        robot_id="robot-1",
    )
    events: list[tuple[str, dict]] = []
    planning = runtime.plan_structured_task(
        valid_task,
        fallback_robot_id="robot-1",
        context={},
        event_sink=lambda event_type, payload: events.append((event_type, payload)),
    )
    assert planning.status == "planned"
    assert planning.plan is not None
    assert len(planning.plan.steps) == 1
    assert planning.plan.steps[0].skill_name == "capture_scene"
    assert planning.plan.steps[0].inputs == {"source": "current_camera"}
    assert not any(event_type == "robot_agent.fallback_used" for event_type, _ in events)

    capture_skill = skill_registry.get("capture_scene")
    assert capture_skill is not None
    assert capture_skill.validate_inputs(planning.plan.steps[0].inputs) == []

    decision = SafetyGate().evaluate(
        planning,
        skill_registry,
        dry_run=False,
        available_sensors={"rgb_camera"},
    )
    assert decision.status == "require_confirmation", decision.reasons
    assert not any("input contract violation" in reason for reason in decision.reasons)

    missing_source_task = StructuredRobotTask(
        task_id="task-vis-missing",
        task_type="visual_observation",
        target={"frame_id": "map", "parameters": {}},
        required_skills=["capture_scene"],
        robot_id="robot-1",
    )
    clarify = runtime.plan_structured_task(
        missing_source_task,
        fallback_robot_id="robot-1",
        context={},
    )
    assert clarify.status == "clarify"
    assert "source" in clarify.message

