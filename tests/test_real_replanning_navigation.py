"""P3 dynamic replanning E2E & safety-contract verification tests."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib import request
from urllib.error import HTTPError

import pytest

from fireclaw_core.agent.agent import FireClawAgent
from fireclaw_core.agent.robot import DryRunRobotAdapter
from fireclaw_core.agent.robot_registry import RobotRegistry, RobotRegistryEntry
from fireclaw_core.gateway.control import DEFAULT_LOCAL_OPERATOR
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.infra.real_draft import derive_real_world_memory_scope
from fireclaw_core.memory.embodied_memory import (
    EmbodiedMemoryProducer,
    EmbodiedMemoryStore,
    SpatialMemoryContext,
)
from fireclaw_core.memory.entity_memory import EntityMemoryService, ExtractedEntityMention
from fireclaw_core.memory.mission_memory_facade import MissionMemoryFacade
from fireclaw_core.memory.mission_memory_tools import (
    QUERY_WORLD_ENTITIES_TOOL,
    MissionMemoryTools,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.execution_event import MissionExecutionEvent
from fireclaw_core.mission.mission_agent import MissionAgent
from fireclaw_core.mission.mission_deliberation import MissionDeliberationDecision
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.mission.mission_memory import MissionMemoryStore
from fireclaw_core.mission.mission_planner import (
    MissionPlan,
    MissionPlanningResult,
    MissionSubtask,
)
from fireclaw_core.mission.mission_registry import JsonlMissionRegistry
from fireclaw_core.mission.mission_run import RUN_TERMINAL_STATUSES, MissionRunManager
import time
from fireclaw_core.mission.plan_artifact import (
    PlanArtifactError,
    PlanArtifactStore,
)
from fireclaw_core.mission.runtime_identity import GatewayRuntimeIdentity, evidence_envelope
from fireclaw_core.policy.deployment import DeploymentProfile, SandboxProfile
from fireclaw_core.task.task_contract import StructuredRobotTask


ROOT = Path(__file__).resolve().parents[1]
MOVE_BASE_PLUGIN = ROOT / "extensions/navigation-move-base"
TS = datetime.now(timezone.utc).isoformat()


def test_ros1_move_base_abort_emits_route_blocked_execution_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    sys.path.insert(0, str(MOVE_BASE_PLUGIN))
    try:
        move_base_mod = importlib.import_module("plugin.move_base")
    finally:
        sys.path.remove(str(MOVE_BASE_PLUGIN))

    class _RosTime:
        def __init__(self, secs: float = 0.0) -> None:
            self.secs = secs

    class _FakeRospy:
        class core:
            @staticmethod
            def is_initialized() -> bool:
                return True

        @staticmethod
        def init_node(*_args, **_kwargs) -> None:
            return None

        @staticmethod
        def Duration(seconds: float) -> _RosTime:
            return _RosTime(seconds)

        class Time:
            def __init__(self, secs: float = 0.0) -> None:
                self.secs = secs

            @staticmethod
            def now() -> _RosTime:
                return _RosTime(0.0)

    class _FakeSimpleActionClient:
        def __init__(self, _name: str, _action_type: Any) -> None:
            self._state = 1

        def wait_for_server(self, timeout: Any = None) -> bool:
            _ = timeout
            return True

        def send_goal(self, _goal: Any, feedback_cb: Any = None) -> None:
            _ = feedback_cb
            self._state = 4  # ABORTED

        def wait_for_result(self, timeout: Any = None) -> bool:
            _ = timeout
            return True

        def get_state(self) -> int:
            return self._state

        def get_goal_status_text(self) -> str:
            return "Failed to find a valid plan."

    class _MoveBaseGoal:
        def __init__(self) -> None:
            self.target_pose = SimpleNamespace(
                header=SimpleNamespace(frame_id="", stamp=None),
                pose=SimpleNamespace(
                    position=SimpleNamespace(x=0.0, y=0.0, z=0.0),
                    orientation=SimpleNamespace(x=0.0, y=0.0, z=0.0, w=1.0),
                ),
            )

    fake_modules = {
        "rospy": _FakeRospy(),
        "actionlib": SimpleNamespace(SimpleActionClient=_FakeSimpleActionClient),
        "move_base_msgs": SimpleNamespace(),
        "move_base_msgs.msg": SimpleNamespace(MoveBaseAction=object(), MoveBaseGoal=_MoveBaseGoal),
        "geometry_msgs": SimpleNamespace(),
        "geometry_msgs.msg": SimpleNamespace(
            Quaternion=lambda x=0.0, y=0.0, z=0.0, w=1.0: SimpleNamespace(x=x, y=y, z=z, w=w)
        ),
    }
    for mod_name, mod_obj in fake_modules.items():
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)
    real_import = move_base_mod.import_module
    monkeypatch.setattr(
        move_base_mod,
        "import_module",
        lambda name, package=None: fake_modules[name] if name in fake_modules else real_import(name, package),
    )

    backend = move_base_mod.Ros1MoveBaseBackend()

    class _StrictRobot(DryRunRobotAdapter):
        def navigate_to_point(self, **_kwargs):
            raise AssertionError("Plugin-owned ROS1 move_base handler should run instead of RobotAdapter")

    gateway = FireClawGateway(
        GatewayConfig(
            robot_id="wheeltec-01",
            memory_path=str(tmp_path / "memory.jsonl"),
            event_path=str(tmp_path / "events.jsonl"),
            task_queue_path=str(tmp_path / "tasks.jsonl"),
            extension_paths=(ROOT / "extensions",),
            deployment_profile=DeploymentProfile(
                mode="real",
                role="robot_agent",
                sandbox=SandboxProfile(),
            ),
        ),
        plugin_services={"fireclaw.navigation.move-base.backend": backend},
    )
    gateway.robot = _StrictRobot(robot_id="wheeltec-01")
    task = StructuredRobotTask(
        task_id="task-corridor-1",
        task_type="navigate",
        target={"frame_id": "map", "pose": {"x": 2.6, "y": 0.8, "yaw": 0.0}},
        required_skills=["navigate_to_point"],
        mission_id="mission-real-abort",
        robot_id="wheeltec-01",
        command="前往坐标 (2.6, 0.8) 检查主通道",
    )

    accepted = gateway.submit_agent(
        task.command,
        session_id="mission-real-abort",
        structured_task=task.to_dict(),
    )
    gateway._wait_until_task_inactive(accepted["task_id"], timeout_seconds=3.0)
    trace = gateway.task_trace(accepted["task_id"])

    step_output = trace["result"]["execution"]["steps"][0]["output"]
    assert step_output["status"] == "aborted"
    assert step_output["error_code"] == "move_base_aborted"
    assert step_output["failure_category"] == "target_unreachable"

    invalidated = [
        item for item in trace["events"] if item["type"] == "mission.plan_invalidated"
    ]
    assert len(invalidated) == 1
    invalidation_event = invalidated[0]["payload"]["invalidation_event"]
    assert invalidation_event["event_type"] == "route_blocked"
    assert invalidation_event["node_id"] == "task-corridor-1"
    assert invalidation_event["details"]["classification_basis"] == "adapter_failure_category"
    assert trace["result"]["invalidation_event"] == invalidation_event


def test_single_robot_real_mode_static_map_scheduler_replans_on_route_blocked(
    tmp_path: Path,
) -> None:
    map_dir = tmp_path / "maps"
    map_dir.mkdir(parents=True, exist_ok=True)
    pgm = map_dir / "station.pgm"
    pgm.write_bytes(b"P5\n4 4\n255\n" + bytes(16))
    yaml_file = map_dir / "station.yaml"
    yaml_file.write_text("image: station.pgm\nresolution: 0.05\norigin: [0.0, 0.0, 0.0]\n", encoding="utf-8")
    world_scope = derive_real_world_memory_scope(
        str(yaml_file),
        robot_id="wheeltec-01",
    )
    assert world_scope is not None

    embodied_store = EmbodiedMemoryStore(
        tmp_path / "embodied.jsonl",
        world_scope=world_scope,
    )
    entity_service = EntityMemoryService(
        store=embodied_store,
        resolver_producer=EmbodiedMemoryProducer(
            embodied_store,
            producer_type="entity_resolver",
            producer_id="res-p3",
        ),
        runtime_mode="real",
    )
    facade = MissionMemoryFacade(
        store=embodied_store,
        entity_memory=entity_service,
        runtime_mode="real",
    )
    memory_tools = MissionMemoryTools(facade)

    # Seed alternative corridor entity in static-map world memory.
    seed_producer = EmbodiedMemoryProducer(
        embodied_store,
        producer_type="perception",
        producer_id="wheeltec-01",
    )
    seed_obs = seed_producer.record_event(
        mission_id="mission-seed",
        event_type="observation",
        evidence_kind="sensor_evidence",
        payload={
            "artifact_type": "semantic_entity_observation",
            "summary": "发现东侧备选走廊",
            "evidence": "prior patrol verified clear bypass",
        },
        runtime_mode="real",
        source_type="semantic_perception",
        sensor_id="rgbd-camera-01",
        confidence=0.95,
        robot_id="wheeltec-01",
        observed_at=TS,
    )
    entity_service.record_mention(
        mission_id="mission-seed",
        mention=ExtractedEntityMention(
            name="东侧备选走廊",
            entity_kind="room_or_zone",
            observation_event_id=seed_obs.event_id,
            confidence=0.95,
            pose=SpatialMemoryContext(frame_id="map", x=1.2, y=0.4),
        ),
        extractor_method_id="semantic_perception:rgbd",
        robot_id="wheeltec-01",
    )

    class _SingleRobotBypassPolicy:
        supports_mission_deliberation = True
        supports_plan_revision = True

        def __init__(self) -> None:
            self.round = 0

        def decide(self, request):
            if request.observations == () and request.plan_revision == 1:
                return MissionDeliberationDecision.propose(
                    MissionPlanningResult(
                        status="planned",
                        message="主通道计划（坐标 2.6, 0.8）。",
                        intent="navigation",
                        plan=MissionPlan(
                            intent="navigation",
                            command=request.command,
                            subtasks=[
                                MissionSubtask(
                                    robot_id="wheeltec-01",
                                    command="前往主通道坐标 (2.6, 0.8)",
                                    floor=None,
                                    capability_required="navigation",
                                    target={"frame_id": "map", "pose": {"x": 2.6, "y": 0.8, "yaw": 0.0}},
                                )
                            ],
                        ),
                    )
                )
            if request.plan_revision == 2:
                obs_kinds = {obs.kind for obs in request.observations}
                if "environment_beliefs" not in obs_kinds:
                    return MissionDeliberationDecision.inspect(
                        "environment_beliefs",
                        subject_id="route_blocked",
                    )
                if "shared_world_entities" not in obs_kinds:
                    return MissionDeliberationDecision.query_world({"name": "东侧备选走廊"})
                assert any(
                    obs.kind == "shared_world_entities"
                    and any(
                        item.get("canonical_name") == "东侧备选走廊"
                        for item in (obs.data.get("entities") or ())
                    )
                    for obs in request.observations
                )
            assert any(
                fact.kind == "route_blocked"
                for fact in (request.state_snapshot.environment_facts or ())
            )
            return MissionDeliberationDecision.propose(
                MissionPlanningResult(
                    status="planned",
                    message="主通道受阻，改道前往备选走廊坐标 (1.2, 0.4)。",
                    intent="navigation",
                    plan=MissionPlan(
                        intent="navigation",
                        command=request.command,
                        subtasks=[
                            MissionSubtask(
                                robot_id="wheeltec-01",
                                command="改道前往坐标 (1.2, 0.4)",
                                floor=None,
                                capability_required="navigation",
                                target={"frame_id": "map", "pose": {"x": 1.2, "y": 0.4, "yaw": 0.0}},
                            )
                        ],
                    ),
                )
            )

    class _SingleRobotClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
            return {
                "robot_id": entry.robot_id,
                "online": True,
                "last_seen_at": TS,
                "state": {
                    "robot_state": {
                        "battery_percent": 92,
                        "localization": {"frame_id": "map", "pose": {"x": 0.0, "y": 0.0, "yaw": 0.0}},
                    },
                    "task_capacity": {"available_execution_slots": 1},
                    "emergency_stop": {"active": False},
                },
            }

        def submit_task(self, entry: RobotRegistryEntry, **kwargs: Any) -> dict[str, Any]:
            idx = len(self.calls) + 1
            self.calls.append({"robot_id": entry.robot_id, "task_id": f"rt-{idx}", **kwargs})
            return {"status": "accepted", "task_id": f"rt-{idx}", "robot_id": entry.robot_id}

        def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
            if task_id == "rt-1":
                event = MissionExecutionEvent(
                    event_id="ev-blocked-corridor",
                    mission_id="mission-p3-single",
                    event_type="route_blocked",
                    evidence_id="action-result:move-base-abort-1",
                    source_type="execution_monitor",
                    observed_at=TS,
                    robot_id=entry.robot_id,
                    task_id=task_id,
                    node_id="task-1",
                    details={"error_code": "move_base_aborted"},
                )
                return {
                    "task_id": task_id,
                    "robot_id": entry.robot_id,
                    "status": "failed",
                    "result": {"status": "failed"},
                    "events": [{"type": "mission.plan_invalidated"}],
                    "invalidation_event": event.to_dict(),
                }
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "completed",
                "result": {
                    "status": "succeeded",
                    "execution": {
                        "steps": [
                            {
                                "skill_name": "navigate_to_point",
                                "status": "succeeded",
                                "output": {
                                    "status": "succeeded",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "data": {"pose": {"frame_id": "map", "x": 1.2, "y": 0.4, "yaw": 0.0}},
                                },
                            }
                        ]
                    },
                },
                "events": [{"type": "task.completed"}],
            }

        def cancel_task(self, entry: RobotRegistryEntry, task_id: str, *, operator=None) -> dict[str, Any]:
            _ = entry, operator
            return {"status": "already_terminal", "task_id": task_id}

    registry = RobotRegistry(
        [
            RobotRegistryEntry(
                robot_id="wheeltec-01",
                base_url="https://wheeltec-01.local:8765",
                capabilities=("navigation",),
            )
        ]
    )
    client = _SingleRobotClient()
    agent = MissionAgent(
        registry=registry,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / "missions.jsonl"),
        mission_memory=MissionMemoryStore(tmp_path / "mission_mem.jsonl"),
        planner=_SingleRobotBypassPolicy(),
        embodied_memory_producer=EmbodiedMemoryProducer(
            embodied_store,
            producer_type="mission_agent",
            producer_id="mission-agent-p3",
        ),
        embodied_runtime_mode="real",
        mission_memory_tools=memory_tools,
    )

    result = agent.plan_and_submit(
        "前往坐标 (2.6, 0.8) 或 (1.2, 0.4) 巡检通道",
        session_id="mission-p3-single",
        use_scheduler=True,
    )

    assert result["status"] == "succeeded"
    assert len(client.calls) == 2
    assert all(call["robot_id"] == "wheeltec-01" for call in client.calls)
    assert client.calls[1]["structured_task"]["target"]["pose"] == {"x": 1.2, "y": 0.4, "yaw": 0.0}
    assert result["plan_revision"]["status"] == "revised"
    assert result["plan_revision"]["revised_task_graph"]["revision"] == 2
    assert result["revision_dispatch"]["fenced_task_ids"] == ["rt-1"]
    assert result["active_task_graph"]["plan_id"] == "mission-p3-single:plan:2"

    # Negative safety invariant: emergency_stop forbids replanning and escalates immediately.
    estop = MissionExecutionEvent(
        event_id="ev-estop",
        mission_id="mission-p3-single",
        event_type="emergency_stop",
        evidence_id="estop-hw-1",
        source_type="robot_gateway",
        observed_at=TS,
        robot_id="wheeltec-01",
        task_id="rt-2",
        node_id="task-1",
    )
    estop_res = agent.handle_execution_event(estop)
    assert estop_res["status"] == "escalated"
    assert estop_res["decision"]["reason_code"] == "replan_forbidden:emergency_stop"


def _build_gateway_harness(
    tmp_path: Path,
    *,
    mode: str,
    planner: Any,
    client: Any,
) -> tuple[MissionGateway, MissionRunManager]:
    profile = tmp_path / "active-profile.toml"
    profile.write_text("[robot]\nrobot_id = 'wheeltec-01'\n", encoding="utf-8")
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    identity = GatewayRuntimeIdentity.create(
        runtime_mode=mode,
        active_profile_path=profile,
        profile_sha256=digest,
        robot_id="wheeltec-01",
    )
    registry = RobotRegistry(
        [
            RobotRegistryEntry(
                robot_id="wheeltec-01",
                base_url="http://wheeltec-01.local:8765",
                capabilities=("navigation", "victim_search"),
            )
        ]
    )
    agent = MissionAgent(
        registry=registry,
        planner=planner,
        subagent_client=client,
        mission_registry=JsonlMissionRegistry(tmp_path / "missions.jsonl"),
        mission_memory=MissionMemoryStore(tmp_path / "mission_mem.jsonl"),
    )
    run_manager = MissionRunManager(agent)

    def _readiness() -> dict[str, Any]:
        return {
            "observations": {
                "admission_phase": evidence_envelope("ready", source="test-readiness", observed_at=TS, freshness="fresh"),
                "admission_safe_state": evidence_envelope("operational", source="test-readiness", observed_at=TS, freshness="fresh"),
                "reason_code": evidence_envelope("ready", source="test-readiness", observed_at=TS, freshness="fresh"),
            },
            "robot_readiness": [
                {
                    "robot_id": "wheeltec-01",
                    "readiness": evidence_envelope(
                        {
                            "robot_id": "wheeltec-01",
                            "status": "online",
                            "last_seen_at": TS,
                            "declared_capabilities": ["navigation", "victim_search"],
                        },
                        source="robot_gateway_state_probe",
                        observed_at=TS,
                        freshness="fresh",
                    ),
                }
            ],
        }

    gateway = MissionGateway(
        MissionGatewayConfig(port=0),
        mission_agent=agent,
        registry=registry,
        subagent_client=client,
        runtime_identity=identity,
        plan_artifact_store=PlanArtifactStore(),
        plan_readiness_provider=_readiness,
        mission_run_manager=run_manager,
        runtime_epoch="p3-runtime-epoch",
    )
    return gateway, run_manager


def _wait_run(manager: MissionRunManager, mission_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = manager.get(mission_id)
        if rec.get("status") in RUN_TERMINAL_STATUSES:
            return rec
        time.sleep(0.02)
    return manager.get(mission_id)


def _post_json(base_url: str, path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    req = request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_sealed_plan_execution_records_snapshot_lineage_and_gateway_revise_plan_flow(
    tmp_path: Path,
) -> None:
    class _GatewayRevisionPolicy:
        supports_mission_deliberation = True
        supports_plan_revision = True

        def decide(self, request):
            if request.plan_revision == 1:
                pose = {"x": 2.6, "y": 0.8, "yaw": 0.0}
                cmd = "前往主通道坐标 (2.6, 0.8)"
            else:
                if not any(obs.kind == "environment_beliefs" for obs in request.observations):
                    return MissionDeliberationDecision.inspect(
                        "environment_beliefs",
                        subject_id="route_blocked",
                    )
                assert any(
                    fact.kind == "route_blocked"
                    for fact in (request.state_snapshot.environment_facts or ())
                )
                pose = {"x": 1.2, "y": 0.4, "yaw": 0.0}
                cmd = "避开阻塞改道前往坐标 (1.2, 0.4)"
            return MissionDeliberationDecision.propose(
                MissionPlanningResult(
                    status="planned",
                    message=cmd,
                    intent="navigation",
                    plan=MissionPlan(
                        intent="navigation",
                        command=request.command,
                        subtasks=[
                            MissionSubtask(
                                robot_id="wheeltec-01",
                                command=cmd,
                                floor=None,
                                capability_required="navigation",
                                target={"frame_id": "map", "pose": pose},
                            )
                        ],
                    ),
                )
            )

    class _GatewayRobotClient:
        def __init__(self) -> None:
            self.submitted: list[dict[str, Any]] = []

        def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
            return {
                "robot_id": entry.robot_id,
                "online": True,
                "last_seen_at": TS,
                "state": {
                    "robot_state": {"localization": {"frame_id": "map", "pose": {"x": 0.0, "y": 0.0, "yaw": 0.0}}},
                    "emergency_stop": {"active": False},
                },
            }

        def submit_task(self, entry: RobotRegistryEntry, **kwargs: Any) -> dict[str, Any]:
            idx = len(self.submitted) + 1
            self.submitted.append({"task_id": f"gw-rt-{idx}", **kwargs})
            return {"status": "accepted", "task_id": f"gw-rt-{idx}", "robot_id": entry.robot_id}

        def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
            if task_id == "gw-rt-1":
                mission_id = self.submitted[0]["mission"]["mission_id"]
                return {
                    "task_id": task_id,
                    "robot_id": entry.robot_id,
                    "status": "failed",
                    "result": {"status": "failed"},
                    "invalidation_event": MissionExecutionEvent(
                        event_id="ev-gw-blocked-1",
                        mission_id=mission_id,
                        event_type="route_blocked",
                        evidence_id="action-result:gw-abort-1",
                        source_type="execution_monitor",
                        observed_at=TS,
                        robot_id=entry.robot_id,
                        task_id=task_id,
                        node_id="task-1",
                    ).to_dict(),
                }
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "completed",
                "result": {
                    "status": "succeeded",
                    "execution": {
                        "steps": [
                            {
                                "skill_name": "navigate_to_point",
                                "status": "succeeded",
                                "output": {
                                    "status": "succeeded",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "data": {"pose": {"frame_id": "map", "x": 1.2, "y": 0.4, "yaw": 0.0}},
                                },
                            }
                        ]
                    },
                },
            }

    client = _GatewayRobotClient()
    gateway, _ = _build_gateway_harness(
        tmp_path,
        mode="simulation",
        planner=_GatewayRevisionPolicy(),
        client=client,
    )
    gateway.start()
    try:
        base_url = gateway.base_url
        http_client = MissionGatewayClient(base_url)

        preview_1 = http_client.preview_mission("前往坐标 (2.6, 0.8) 或 (1.2, 0.4) 检查")
        assert preview_1["status"] == "preview_ready"
        confirm_1 = http_client.confirm_plan(preview_1, operator_confirmed=True)
        mission_1_id = confirm_1["mission_id"]

        run_1 = _wait_run(gateway.mission_run_manager, mission_1_id, timeout=5.0)
        assert run_1["result"]["status"] == "blocked"
        assert run_1["result"]["plan_revision"]["reason_code"] == "sealed_plan_invalidated"

        # Auto-extract execution invalidation event over HTTP /plan-mission/revise.
        revised_preview = http_client.revise_mission(mission_1_id)
        assert revised_preview["status"] == "preview_ready"
        assert revised_preview["revision_status"] == "revised"
        assert revised_preview["plan_revision_number"] == 2
        assert revised_preview["supersedes_plan_id"].startswith("sealed:")
        assert revised_preview["invalidation_evidence_ids"] == ["action-result:gw-abort-1"]
        assert revised_preview["steps"][0]["target"]["pose"] == {"x": 1.2, "y": 0.4, "yaw": 0.0}

        confirm_2 = http_client.confirm_plan(revised_preview, operator_confirmed=True)
        run_2 = _wait_run(gateway.mission_run_manager, confirm_2["mission_id"], timeout=5.0)
        assert run_2["status"] == "completed"
        assert run_2["result"]["status"] == "succeeded"
        assert len(client.submitted) == 2

        # Validation: unknown fields on /plan-mission/revise fail closed with HTTP 400.
        status_code, err_body = _post_json(
            base_url,
            "/plan-mission/revise",
            {"mission_id": mission_1_id, "unexpected": True},
        )
        assert status_code == 400
        assert err_body["error_code"] == "plan_revision_payload_invalid"
    finally:
        gateway.stop()


def test_real_mode_gateway_revise_plan_builds_preview_while_keeping_confirm_blocked(
    tmp_path: Path,
) -> None:
    class _RealRevisionPolicy:
        supports_mission_deliberation = True
        supports_plan_revision = True

        def decide(self, request):
            if request.plan_revision > 1 and not any(
                obs.kind == "environment_beliefs" for obs in request.observations
            ):
                return MissionDeliberationDecision.inspect(
                    "environment_beliefs",
                    subject_id="route_blocked",
                )
            return MissionDeliberationDecision.propose(
                MissionPlanningResult(
                    status="planned",
                    message="实机备选路线预览：前往坐标 (1.2, 0.4)",
                    intent="navigation",
                    plan=MissionPlan(
                        intent="navigation",
                        command=request.command,
                        subtasks=[
                            MissionSubtask(
                                robot_id="wheeltec-01",
                                command="前往坐标 (1.2, 0.4)",
                                floor=None,
                                capability_required="navigation",
                                target={"frame_id": "map", "pose": {"x": 1.2, "y": 0.4, "yaw": 0.0}},
                            )
                        ],
                    ),
                )
            )

    class _AbortingRealClient:
        def check_presence(self, entry: RobotRegistryEntry) -> dict[str, Any]:
            return {
                "robot_id": entry.robot_id,
                "online": True,
                "last_seen_at": TS,
                "state": {"emergency_stop": {"active": False}},
            }

        def submit_task(self, entry: RobotRegistryEntry, **_kwargs: Any) -> dict[str, Any]:
            return {"status": "accepted", "task_id": "real-rt-1", "robot_id": entry.robot_id}

        def get_task_trace(self, entry: RobotRegistryEntry, task_id: str) -> dict[str, Any]:
            return {
                "task_id": task_id,
                "robot_id": entry.robot_id,
                "status": "failed",
                "result": {"status": "failed"},
            }

    gateway, _ = _build_gateway_harness(
        tmp_path,
        mode="real",
        planner=_RealRevisionPolicy(),
        client=_AbortingRealClient(),
    )
    initial_plan = MissionPlan(
        intent="navigation",
        command="前往坐标 (2.6, 0.8) 或 (1.2, 0.4) 检查",
        subtasks=[
            MissionSubtask(
                robot_id="wheeltec-01",
                command="前往坐标 (2.6, 0.8)",
                floor=None,
                capability_required="navigation",
                target={"frame_id": "map", "pose": {"x": 2.6, "y": 0.8, "yaw": 0.0}},
            )
        ],
    )
    sealed_res = gateway.mission_agent.execute_sealed_plan(
        initial_plan,
        session_id="mission-real-sealed-1",
        operator=DEFAULT_LOCAL_OPERATOR.to_dict(),
        artifact_id="art-real-1",
        plan_digest="sha256:real-1",
    )
    assert sealed_res["status"] == "failed"

    route_blocked = MissionExecutionEvent(
        event_id="ev-real-blocked-1",
        mission_id="mission-real-sealed-1",
        event_type="route_blocked",
        evidence_id="action-result:real-abort-1",
        source_type="execution_monitor",
        observed_at=TS,
        robot_id="wheeltec-01",
        task_id="real-rt-1",
        node_id="task-1",
    )
    revised = gateway.revise_plan(
        {
            "mission_id": "mission-real-sealed-1",
            "execution_event": route_blocked.to_dict(),
        },
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert revised["status"] == "preview_ready"
    assert revised["revision_status"] == "revised"
    assert revised["plan_revision_number"] == 2
    assert revised["steps"][0]["target"]["pose"] == {"x": 1.2, "y": 0.4, "yaw": 0.0}

    # Physical dispatch confirmation remains strictly blocked in real mode.
    with pytest.raises(PlanArtifactError) as caught:
        gateway.confirm_plan(
            {
                "artifact_id": revised["artifact_id"],
                "plan_token": revised["plan_token"],
                "plan_digest": revised["plan_digest"],
                "status_version": revised["status_version"],
                "session_id": revised["session_id"],
                "robot_ids": revised["robot_ids"],
                "operator_confirmed": True,
            },
            operator=DEFAULT_LOCAL_OPERATOR,
        )
    assert caught.value.code == "real_dispatch_not_authorized"

    # Emergency stop event never yields a PlanArtifact preview.
    estop = MissionExecutionEvent(
        event_id="ev-real-estop",
        mission_id="mission-real-sealed-1",
        event_type="emergency_stop",
        evidence_id="estop-real-1",
        source_type="robot_gateway",
        observed_at=TS,
        robot_id="wheeltec-01",
        task_id="real-rt-1",
        node_id="task-1",
    )
    estop_res = gateway.revise_plan(
        {
            "mission_id": "mission-real-sealed-1",
            "execution_event": estop.to_dict(),
        },
        operator=DEFAULT_LOCAL_OPERATOR,
    )
    assert estop_res["status"] == "escalated"
    assert estop_res["preview_created"] is False
