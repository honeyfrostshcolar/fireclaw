"""MissionGateway server assembly and lifecycle management."""
from __future__ import annotations

import errno
import json
import logging
import math
import signal
import sys
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fireclaw_core.gateway.auth import resolve_gateway_api_token
from fireclaw_core.gateway.network_security import GatewayNetworkPolicy
from fireclaw_core.gateway.transport import (
    GatewayTlsClientConfig,
    GatewayTlsServerConfig,
)
from fireclaw_core.mission.mission_gateway import MissionGateway, MissionGatewayConfig
from fireclaw_core.mission.planning_dialogue import (
    DEFAULT_MAX_CLARIFICATION_ROUNDS,
    DEFAULT_PLANNING_DIALOGUE_TTL_SECONDS,
)
from fireclaw_core.mission.mission_scheduler import MissionSchedulerConfig
from fireclaw_core.mission.plan_artifact import PlanArtifactStore
from fireclaw_core.mission.runtime_identity import build_gateway_runtime_identity
from fireclaw_core.mission.mission_runtime import MissionRuntimePaths, build_mission_agent_from_paths
from fireclaw_core.mission.mission_deliberation import MissionDeliberationLimits
from fireclaw_core.planner.planner_builder import build_planner
from fireclaw_core.agent.robot_registry import load_robot_registry
from fireclaw_core.subagent.subagent_client import RobotSubagentClient
from fireclaw_core.memory.reconciliation import EmbodiedMemoryReconciler
from fireclaw_core.memory.replication_config import load_replication_security
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.rag.runtime_retrieval import RagRuntimeConfig
from fireclaw_core.policy.deployment import deployment_profile_from_config

logger = logging.getLogger(__name__)

DEFAULT_MISSION_PLANNING_TIMEOUT_SECONDS = 180.0

DEFAULT_ROBOTS_TEMPLATE = {
    "robots": [
        {
            "robot_id": "robot-1",
            "base_url": "http://localhost:8765",
            "capabilities": [
                "navigation",
                "patrol",
            ],
        }
    ]
}


def _ensure_data_dir(data_dir: Path, *, create_robot_template: bool = True) -> None:
    """Create data directory and optional robots.json template."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if not create_robot_template:
        return
    robots_path = data_dir / "robots.json"
    if not robots_path.exists():
        robots_path.write_text(json.dumps(DEFAULT_ROBOTS_TEMPLATE, indent=2, ensure_ascii=False))
        logger.info("Created robot registry template at %s", robots_path)


def start_server(
    *,
    adapter: str = "simulator",
    ros1_config: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    api_token: str | None = None,
    robot_gateway_api_token: str | None = None,
    tls: GatewayTlsServerConfig | None = None,
    robot_gateway_tls: GatewayTlsClientConfig | None = None,
    network_policy: GatewayNetworkPolicy | None = None,
    planner_type: str = "deterministic",
    planner_max_output_tokens: int = 3072,
    plugin_paths: tuple[str, ...] | None = None,
    plugin_configs: dict[str, dict[str, Any]] | None = None,
    provider_name: str | None = None,
    provider_base_url: str | None = None,
    provider_api_key: str | None = None,
    provider_timeout_seconds: float = 60.0,
    provider_thinking: bool | None = None,
    mission_planning_timeout_seconds: float | None = None,
    model: str | None = None,
    model_catalog_path: str | None = None,
    llm_trace_path: str | None = None,
    data_dir: Path = Path("data"),
    robot_agent_enabled: bool = False,
    robot_agent_planner: str = "deterministic",
    robot_agent_provider_base_url: str | None = None,
    robot_agent_provider_api_key: str | None = None,
    robot_agent_model: str | None = None,
    robot_agent_model_catalog_path: str | None = None,
    robot_profiles: tuple[str, ...] | None = None,
    mission_group_timeout_seconds: float = 720.0,
    planning_dialogue_max_rounds: int | None = None,
    planning_dialogue_ttl_seconds: float | None = None,
    embodied_runtime_mode: str | None = None,
    world_scope: WorldMemoryScope | None = None,
    memory_replication: dict[str, Any] | None = None,
    memory_rag: RagRuntimeConfig | None = None,
    external_knowledge_rag: RagRuntimeConfig | None = None,
    deployment_config: dict[str, Any] | None = None,
    active_profile_path: str | Path | None = None,
    deployment_receipt_path: str | Path | None = None,
    resume_dispatches: bool = True,
) -> MissionGateway:
    """Assemble and start the MissionGateway HTTP server.

    Creates all persistent stores under *data_dir*, builds a MissionAgent
    with the configured planner, and starts the gateway.

    Args:
        adapter: Robot adapter type (e.g. ``"simulator"``, ``"ros1"``).
            Forwarded to the CLI entry point; adapter selection happens at
            the robot-local gateway level, not at MissionGateway.
        ros1_config: Path to ROS1 adapter configuration.  Like *adapter*,
            this is a CLI-level parameter kept here for forward-compatibility.

    Returns the running MissionGateway instance. Call ``gw.stop()`` to shut down.
    """
    # Note: adapter and ros1_config are forwarded to the CLI entry point.
    # MissionGateway dispatches to robot gateways; adapter selection happens
    # at the robot-local gateway level, not here.

    data_dir = Path(data_dir).expanduser().resolve(strict=False)
    _ensure_data_dir(data_dir, create_robot_template=not bool(robot_profiles))

    mission_workspace_root = data_dir / "agent-workspace"
    allowed_roots: tuple[Path, ...] = (mission_workspace_root,)
    if isinstance(deployment_config, dict) and deployment_config.get("sandbox"):
        configured_ws = (
            deployment_config.get("sandbox", {}).get("mission_agent", {}).get("workspace_root")
        )
        if configured_ws:
            allowed_roots = (
                mission_workspace_root,
                Path(configured_ws).expanduser().resolve(strict=False),
            )
    deployment_profile = deployment_profile_from_config(
        deployment_config,
        role="mission_agent",
        default_workspace_root=mission_workspace_root,
        allowed_workspace_roots=allowed_roots,
        path_base=Path.cwd(),
    )
    planner = build_planner(
        planner_type=planner_type,
        max_output_tokens=planner_max_output_tokens,
        provider_name=provider_name,
        provider_base_url=provider_base_url,
        provider_api_key=provider_api_key,
        provider_timeout_seconds=provider_timeout_seconds,
        provider_thinking=provider_thinking,
        model=model,
        model_catalog_path=model_catalog_path,
        llm_trace_path=llm_trace_path,
        deployment_profile=deployment_profile,
        plugin_paths=plugin_paths,
        plugin_configs=plugin_configs,
    )

    planning_timeout_seconds = (
        DEFAULT_MISSION_PLANNING_TIMEOUT_SECONDS
        if mission_planning_timeout_seconds is None
        else float(mission_planning_timeout_seconds)
    )
    if (
        not math.isfinite(planning_timeout_seconds)
        or planning_timeout_seconds <= 0
    ):
        raise ValueError(
            "mission_planning_timeout_seconds must be positive and finite"
        )

    paths = MissionRuntimePaths(
        robot_registry=data_dir / "robots.json",
        mission_registry=data_dir / "missions.jsonl",
        robot_profiles=tuple(Path(p) for p in robot_profiles) if robot_profiles else (),
        mission_memory=data_dir / "memory.jsonl",
        memory_index=data_dir / "memory.sqlite",
        task_registry=data_dir / "tasks.jsonl",
        subagent_registry=data_dir / "subagents.jsonl",
        session_lineage=data_dir / "lineage.jsonl",
        task_flow=data_dir / "flows.jsonl",
        approvals=data_dir / "approvals.jsonl",
        mission_planning_audit=data_dir / "mission-planning-audit.jsonl",
        memory_lifecycle=data_dir / "memory-lifecycle.jsonl",
        memory_audit_dir=data_dir / "memory-audit",
        reusable_knowledge=data_dir / "reusable-knowledge.jsonl",
        embodied_runtime_mode=embodied_runtime_mode,
        world_scope=world_scope,
        memory_rag=memory_rag,
        external_knowledge_rag=external_knowledge_rag,
    )

    # Automatic keys are only for a local simulation listener. Robot endpoint
    # locality is checked below before any request is made.
    replication_security = load_replication_security(
        memory_replication, role="mission", runtime_mode=embodied_runtime_mode,
        local_only=host in {"127.0.0.1", "::1", "localhost"},
    )
    robot_client = RobotSubagentClient(
        replication_identity=replication_security.identity if replication_security else None,
        replication_key_provider=replication_security.key_provider if replication_security else None,
        api_token=resolve_gateway_api_token(
            robot_gateway_api_token,
            env_var="FIRECLAW_ROBOT_GATEWAY_TOKEN",
        ),
        tls=robot_gateway_tls,
    )
    agent = build_mission_agent_from_paths(
        paths,
        operator_id="mission-gateway",
        role="operator",
        planner=planner,
        subagent_client=robot_client,
        resume_dispatches=resume_dispatches,
        source="serve",
        mission_deliberation_limits=MissionDeliberationLimits(
            max_iterations=8,
            timeout_seconds=planning_timeout_seconds,
            # Follow-up questions ("what happened?") legitimately inspect
            # several frozen-state views in one deliberation.
            max_observations=8,
        ),
        mission_scheduler_config=MissionSchedulerConfig(
            group_timeout_seconds=mission_group_timeout_seconds,
        ),
    )

    # When robot_profiles is set, agent.registry is already built from profiles;
    # otherwise fall back to loading from the JSON file.
    if robot_profiles:
        registry = agent.registry
    else:
        registry = load_robot_registry(paths.robot_registry)
    if memory_replication and memory_replication.get("auto_create_local_keys"):
        if any(urlparse(entry.base_url).hostname not in {"127.0.0.1", "::1", "localhost"}
               for entry in registry.enabled_entries(include_stale=True)):
            raise ValueError("Automatic replication keys require loopback Robot endpoints")
    config = MissionGatewayConfig(
        host=host,
        port=port,
        api_token=resolve_gateway_api_token(api_token),
        tls=tls or GatewayTlsServerConfig(),
        network=network_policy or GatewayNetworkPolicy(),
        planning_dialogue_max_rounds=(
            int(planning_dialogue_max_rounds)
            if planning_dialogue_max_rounds is not None
            else DEFAULT_MAX_CLARIFICATION_ROUNDS
        ),
        planning_dialogue_ttl_seconds=(
            float(planning_dialogue_ttl_seconds)
            if planning_dialogue_ttl_seconds is not None
            else DEFAULT_PLANNING_DIALOGUE_TTL_SECONDS
        ),
    )
    memory_reconciler = None
    if embodied_runtime_mode is not None and agent.embodied_memory_store is not None:
        memory_reconciler = EmbodiedMemoryReconciler(
            destination=agent.embodied_memory_store,
            state_path=data_dir / "memory-reconciliation.jsonl",
            runtime_mode=embodied_runtime_mode,
        )
    runtime_identity = build_gateway_runtime_identity(
        active_profile_path,
        configured_runtime_mode=embodied_runtime_mode,
        deployment_receipt_path=deployment_receipt_path,
    )
    gw = MissionGateway(
        config,
        mission_agent=agent,
        registry=registry,
        subagent_client=robot_client,
        task_registry=agent.task_registry,
        subagent_registry=agent.subagent_registry,
        session_lineage_store=agent.session_lineage_store,
        memory_reconciler=memory_reconciler,
        replication_security=replication_security,
        runtime_identity=runtime_identity,
        plan_artifact_store=PlanArtifactStore(
            data_dir / "plan-artifacts.jsonl"
        ),
    )
    gw.start()
    logger.info("FireClaw MissionGateway started at %s", gw.base_url)
    return gw


def run_server_blocking(
    *,
    adapter: str = "simulator",
    ros1_config: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    api_token: str | None = None,
    robot_gateway_api_token: str | None = None,
    tls: GatewayTlsServerConfig | None = None,
    robot_gateway_tls: GatewayTlsClientConfig | None = None,
    network_policy: GatewayNetworkPolicy | None = None,
    planner_type: str = "deterministic",
    planner_max_output_tokens: int = 3072,
    plugin_paths: tuple[str, ...] | None = None,
    plugin_configs: dict[str, dict[str, Any]] | None = None,
    provider_name: str | None = None,
    provider_base_url: str | None = None,
    provider_api_key: str | None = None,
    provider_timeout_seconds: float = 60.0,
    provider_thinking: bool | None = None,
    mission_planning_timeout_seconds: float | None = None,
    model: str | None = None,
    model_catalog_path: str | None = None,
    llm_trace_path: str | None = None,
    data_dir: Path = Path("data"),
    robot_agent_enabled: bool = False,
    robot_agent_planner: str = "deterministic",
    robot_agent_provider_base_url: str | None = None,
    robot_agent_provider_api_key: str | None = None,
    robot_agent_model: str | None = None,
    robot_agent_model_catalog_path: str | None = None,
    robot_profiles: tuple[str, ...] | None = None,
    mission_group_timeout_seconds: float = 720.0,
    planning_dialogue_max_rounds: int | None = None,
    planning_dialogue_ttl_seconds: float | None = None,
    embodied_runtime_mode: str | None = None,
    world_scope: WorldMemoryScope | None = None,
    memory_replication: dict[str, Any] | None = None,
    memory_rag: RagRuntimeConfig | None = None,
    external_knowledge_rag: RagRuntimeConfig | None = None,
    deployment_config: dict[str, Any] | None = None,
    active_profile_path: str | Path | None = None,
    deployment_receipt_path: str | Path | None = None,
    station_browser: bool | None = None,
) -> int:
    """Start the server and block until interrupted (Ctrl+C)."""
    try:
        gw = start_server(
            adapter=adapter,
            ros1_config=ros1_config,
            host=host,
            port=port,
            api_token=api_token,
            robot_gateway_api_token=robot_gateway_api_token,
            tls=tls,
            robot_gateway_tls=robot_gateway_tls,
            network_policy=network_policy,
            planner_type=planner_type,
            planner_max_output_tokens=planner_max_output_tokens,
            plugin_paths=plugin_paths,
            plugin_configs=plugin_configs,
            provider_name=provider_name,
            provider_base_url=provider_base_url,
            provider_api_key=provider_api_key,
            provider_timeout_seconds=provider_timeout_seconds,
            provider_thinking=provider_thinking,
            mission_planning_timeout_seconds=mission_planning_timeout_seconds,
            model=model,
            model_catalog_path=model_catalog_path,
            llm_trace_path=llm_trace_path,
            data_dir=data_dir,
            robot_agent_enabled=robot_agent_enabled,
            robot_agent_planner=robot_agent_planner,
            robot_agent_provider_base_url=robot_agent_provider_base_url,
            robot_agent_provider_api_key=robot_agent_provider_api_key,
            robot_agent_model=robot_agent_model,
            robot_agent_model_catalog_path=robot_agent_model_catalog_path,
            robot_profiles=robot_profiles,
            mission_group_timeout_seconds=mission_group_timeout_seconds,
            planning_dialogue_max_rounds=planning_dialogue_max_rounds,
            planning_dialogue_ttl_seconds=planning_dialogue_ttl_seconds,
            embodied_runtime_mode=embodied_runtime_mode,
            world_scope=world_scope,
            memory_replication=memory_replication,
            memory_rag=memory_rag,
            external_knowledge_rag=external_knowledge_rag,
            deployment_config=deployment_config,
            active_profile_path=active_profile_path,
            deployment_receipt_path=deployment_receipt_path,
            resume_dispatches=station_browser is None,
        )
    except (OSError, ValueError) as exc:
        if station_browser is None:
            raise
        if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
            print(
                f"上位机端口 {port} 已被占用。请关闭已有窗口，或运行 fireclaw station --port 8767。",
                file=sys.stderr,
            )
        else:
            print(f"上位机启动未完成。{exc}", file=sys.stderr)
        return 2

    shutdown_requested = False

    def _handle_signal(signum: int, frame: Any) -> None:
        nonlocal shutdown_requested
        if shutdown_requested:
            sys.exit(1)
        shutdown_requested = True
        gw.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    print(f"FireClaw MissionGateway running at {gw.base_url}")
    print(f"   Runtime root: {gw.process_working_directory}")
    print(f"   Data directory: {data_dir}")
    print(f"   Planner: {planner_type}")
    print("   Press Ctrl+C to stop.\n")

    try:
        if station_browser is not None:
            console_url = f"{gw.base_url}/console"
            print(f"上位机控制台 {console_url}（按 Ctrl+C 关闭）", flush=True)
            if station_browser:
                try:
                    opened = webbrowser.open(console_url)
                except (OSError, webbrowser.Error):
                    opened = False
                if not opened:
                    print("请在浏览器中打开上面的地址。", file=sys.stderr)
        while gw._server is not None:
            gw._thread.join(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        gw.stop()
        print("Gateway stopped.")
    return 0
