"""TOML config file loading for FireClaw Gateway.

Supports an explicitly selected mode-specific TOML config so users do not
have to pass every flag on the command line. CLI flags always override config
values. New deployments should use ``fireclaw.sim.toml`` or
``fireclaw.real.toml``; the generic default name remains legacy compatibility.

Config file structure::

    [server]
    host = "0.0.0.0"
    port = 8766
    data_dir = "./data"
    api_token = "replace-with-a-random-secret"
    adapter = "simulator"
    ros1_config = "ros1.yaml"

    [server.tls]
    enabled = true
    cert_file = "certs/mission-gateway.crt"
    key_file = "certs/mission-gateway.key"
    ca_file = "certs/fireclaw-ca.crt"
    require_client_cert = true

    [planner]
    type = "deterministic"           # or "llm"

    [provider]
    name = "provider-name"
    base_url = "https://api.deepseek.com/v1"
    api_key = "sk-..."
    api_key_env = "FIRECLAW_PROVIDER_API_KEY"
    model = "deepseek-chat"
    thinking = false                 # MiMo reasoning; false disables it
    timeout_seconds = 60

    [robot_agent]
    enabled = true
    planner = "llm"                  # or "deterministic"
    loop_timeout_seconds = 600

    [robot_agent.provider]           # optional, falls back to [provider]
    base_url = "https://api.deepseek.com/v1"
    api_key = "sk-..."
    model = "deepseek-chat"

    [mission]
    # Complete multi-turn planning budget; independent from one provider call.
    planning_timeout_seconds = 180

    [robot_gateway]
    host = "127.0.0.1"
    port = 8765
    adapter = "simulator"
    robot_id = "debug-robot-1"
    memory_path = "data/debug-sim/robot-memory.jsonl"
    event_path = "data/debug-sim/robot-events.jsonl"
    task_queue_path = "data/debug-sim/robot-tasks.jsonl"
    runtime_state_path = "data/debug-sim/robot-runtime.sqlite3"

    [plugins]
    paths = ["extensions"]

    [plugins.config."fireclaw.navigation.move-base"]
    enabled = true
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from fireclaw_core.infra import tomllib_compat as tomllib


DEFAULT_CONFIG_PATHS = (
    Path("fireclaw.toml"),
    Path("fireclaw.yaml"),  # reserved for future yaml support
)


def find_config(path: str | Path | None = None) -> Path | None:
    """Return the config file path, or ``None`` if not found."""
    if path is not None:
        p = Path(path)
        if p.exists():
            return p
        return None
    for candidate in DEFAULT_CONFIG_PATHS:
        if candidate.exists() and candidate.suffix == ".toml":
            return candidate
    return None


def load_config(path: Path) -> dict[str, Any]:
    """Load and return the TOML config as a flat dict suitable for merging."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    cfg: dict[str, Any] = {}

    # [runtime]
    runtime = raw.get("runtime", {})
    if not isinstance(runtime, dict):
        raise ValueError("[runtime] must be a TOML table")
    cfg["runtime_root"] = runtime.get("root_dir")

    # [server]
    server = raw.get("server", {})
    cfg["host"] = server.get("host")
    cfg["port"] = server.get("port")
    cfg["data_dir"] = server.get("data_dir")
    cfg["adapter"] = server.get("adapter")
    cfg["ros1_config"] = server.get("ros1_config")
    cfg["api_token"] = server.get("api_token")
    server_tls = server.get("tls", {})
    if not isinstance(server_tls, dict):
        raise ValueError("[server.tls] must be a TOML table")
    cfg["tls_enabled"] = server_tls.get("enabled")
    cfg["tls_cert_file"] = server_tls.get("cert_file")
    cfg["tls_key_file"] = server_tls.get("key_file")
    cfg["tls_ca_file"] = server_tls.get("ca_file")
    cfg["tls_require_client_cert"] = server_tls.get("require_client_cert")

    # [network] is shared by Mission and Robot Gateway listeners.
    network = raw.get("network", {})
    if not isinstance(network, dict):
        raise ValueError("[network] must be a TOML table")
    cfg["network"] = network

    # World identity is host-owned and shared by Mission/Robot memory writers.
    from fireclaw_core.memory.world_scope import WorldMemoryScope
    world_memory = raw.get("world_memory", {})
    WorldMemoryScope.from_config(world_memory)
    cfg["world_memory"] = world_memory
    replication = raw.get("memory_replication", {})
    if not isinstance(replication, dict):
        raise ValueError("[memory_replication] must be a TOML table")
    cfg["memory_replication"] = replication

    # [planner]
    planner = raw.get("planner", {})
    cfg["planner_type"] = planner.get("type")
    planner_max_output_tokens = planner.get("max_output_tokens")
    if planner_max_output_tokens is not None and (
        isinstance(planner_max_output_tokens, bool)
        or not isinstance(planner_max_output_tokens, int)
        or planner_max_output_tokens < 1
    ):
        raise ValueError("[planner].max_output_tokens must be a positive integer")
    cfg["planner_max_output_tokens"] = planner_max_output_tokens

    # [deployment] remains structured because role-specific policy and
    # sandbox tables are evaluated by the trusted host at startup.
    deployment = raw.get("deployment", {})
    if deployment is not None and not isinstance(deployment, dict):
        raise ValueError("[deployment] must be a TOML table")
    cfg["deployment"] = deployment or {}

    # [plugins] is intentionally generic. The host only discovers manifests
    # and passes each plugin's own config to its entrypoint.
    plugins = raw.get("plugins", {})
    if plugins is not None and not isinstance(plugins, dict):
        raise ValueError("[plugins] must be a TOML table")
    plugins = plugins or {}
    cfg["plugin_paths"] = plugins.get("paths")
    plugin_configs = plugins.get("config", {})
    if plugin_configs is not None and not isinstance(plugin_configs, dict):
        raise ValueError("[plugins.config] must be a TOML table")
    cfg["plugin_configs"] = plugin_configs or {}

    # [provider]
    provider = raw.get("provider", {})
    cfg["provider_name"] = provider.get("name")
    cfg["provider_base_url"] = provider.get("base_url")
    cfg["provider_api_key"] = provider.get("api_key")
    cfg["provider_api_key_env"] = provider.get("api_key_env")
    cfg["provider_timeout_seconds"] = provider.get("timeout_seconds")
    provider_thinking = provider.get("thinking")
    if provider_thinking is not None and not isinstance(provider_thinking, bool):
        raise ValueError("[provider].thinking must be a TOML boolean")
    cfg["provider_thinking"] = provider_thinking
    cfg["model"] = provider.get("model")
    cfg["model_catalog_path"] = provider.get("catalog")

    # [robot_agent]
    ra = raw.get("robot_agent", {})
    cfg["robot_agent_enabled"] = ra.get("enabled")
    cfg["robot_agent_planner"] = ra.get("planner")
    cfg["robot_agent_loop_timeout_seconds"] = ra.get(
        "loop_timeout_seconds"
    )

    # [robot_agent.provider] — falls back to [provider] if absent
    ra_provider = ra.get("provider", {})
    cfg["robot_agent_provider_name"] = ra_provider.get("name") or cfg.get("provider_name")
    cfg["robot_agent_provider_base_url"] = ra_provider.get("base_url") or cfg.get("provider_base_url")
    cfg["robot_agent_provider_api_key"] = ra_provider.get("api_key") or cfg.get("provider_api_key")
    cfg["robot_agent_provider_timeout_seconds"] = (
        ra_provider.get("timeout_seconds")
        if ra_provider.get("timeout_seconds") is not None
        else cfg.get("provider_timeout_seconds")
    )
    robot_agent_provider_thinking = ra_provider.get("thinking")
    if robot_agent_provider_thinking is None:
        robot_agent_provider_thinking = cfg.get("provider_thinking")
    if (
        robot_agent_provider_thinking is not None
        and not isinstance(robot_agent_provider_thinking, bool)
    ):
        raise ValueError("[robot_agent.provider].thinking must be a TOML boolean")
    cfg["robot_agent_provider_thinking"] = robot_agent_provider_thinking
    cfg["robot_agent_model"] = ra_provider.get("model") or cfg.get("model")
    cfg["robot_agent_model_catalog_path"] = (
        ra_provider.get("catalog") or cfg.get("model_catalog_path")
    )

    # [robot_gateway]
    rg = raw.get("robot_gateway", {})
    cfg["robot_gateway_host"] = rg.get("host")
    cfg["robot_gateway_port"] = rg.get("port")
    cfg["robot_gateway_adapter"] = rg.get("adapter")
    cfg["robot_gateway_robot_id"] = rg.get("robot_id")
    cfg["robot_gateway_ros1_config"] = rg.get("ros1_config")
    cfg["robot_gateway_memory_path"] = rg.get("memory_path")
    cfg["robot_gateway_event_path"] = rg.get("event_path")
    cfg["robot_gateway_task_queue_path"] = rg.get("task_queue_path")
    cfg["robot_gateway_runtime_state_path"] = rg.get("runtime_state_path")
    cfg["robot_gateway_dry_run"] = rg.get("dry_run")
    cfg["robot_gateway_available_sensors"] = rg.get("available_sensors")
    cfg["robot_gateway_default_session_id"] = rg.get("default_session_id")
    cfg["robot_gateway_max_active_execution_tasks"] = rg.get("max_active_execution_tasks")
    cfg["robot_gateway_api_token"] = rg.get("api_token")
    cfg["robot_gateway_profile_path"] = rg.get("profile_path")
    cfg["robot_gateway_embodied_memory_path"] = rg.get("embodied_memory_path")
    cfg["robot_gateway_embodied_memory_index"] = rg.get("embodied_memory_index")
    cfg["robot_gateway_embodied_runtime_mode"] = rg.get("embodied_runtime_mode")
    robot_gateway_tls = rg.get("tls", {})
    if not isinstance(robot_gateway_tls, dict):
        raise ValueError("[robot_gateway.tls] must be a TOML table")
    cfg["robot_gateway_tls_enabled"] = robot_gateway_tls.get("enabled")
    cfg["robot_gateway_tls_cert_file"] = robot_gateway_tls.get("cert_file")
    cfg["robot_gateway_tls_key_file"] = robot_gateway_tls.get("key_file")
    cfg["robot_gateway_tls_ca_file"] = robot_gateway_tls.get("ca_file")
    cfg["robot_gateway_tls_require_client_cert"] = robot_gateway_tls.get(
        "require_client_cert"
    )

    # [mission]
    mission = raw.get("mission", {})
    cfg["mission_robot_profiles"] = mission.get("robot_profiles")
    cfg["mission_group_timeout_seconds"] = mission.get(
        "group_timeout_seconds"
    )
    cfg["mission_planning_timeout_seconds"] = mission.get(
        "planning_timeout_seconds"
    )
    cfg["mission_planning_dialogue_max_rounds"] = mission.get(
        "planning_dialogue_max_rounds"
    )
    cfg["mission_planning_dialogue_ttl_seconds"] = mission.get(
        "planning_dialogue_ttl_seconds"
    )
    cfg["embodied_runtime_mode"] = mission.get("embodied_runtime_mode")
    cfg["robot_gateway_client_api_token"] = (
        mission.get("robot_gateway_api_token")
        or cfg.get("robot_gateway_api_token")
    )
    robot_gateway_client_tls = mission.get("robot_gateway_tls", {})
    if not isinstance(robot_gateway_client_tls, dict):
        raise ValueError("[mission.robot_gateway_tls] must be a TOML table")
    cfg["robot_gateway_client_tls_ca_file"] = robot_gateway_client_tls.get(
        "ca_file"
    )
    cfg["robot_gateway_client_tls_cert_file"] = robot_gateway_client_tls.get(
        "cert_file"
    )
    cfg["robot_gateway_client_tls_key_file"] = robot_gateway_client_tls.get(
        "key_file"
    )

    rag_fields = (
        "backend",
        "bm25_index_dir",
        "dense_index_dir",
        "generation_root",
        "embedding_provider",
        "embedding_model_path",
        "reranker_provider",
        "reranker_model_path",
        "device",
        "candidate_multiplier",
        "rrf_k",
    )
    for section_name, key_prefix in (
        ("memory_rag", "memory_rag"),
        ("knowledge_rag", "knowledge_rag"),
    ):
        section = mission.get(section_name, {})
        if not isinstance(section, dict):
            section = {}
        for field_name in rag_fields:
            flat_key = f"{key_prefix}_{field_name}"
            cfg[flat_key] = section.get(field_name, raw.get(flat_key))

    return cfg


def merge_config(config: dict[str, Any], cli_args: dict[str, Any]) -> dict[str, Any]:
    """Merge config file values with CLI args.  CLI args (non-None) win."""
    merged = dict(config)
    for key, value in cli_args.items():
        if value is not None:
            merged[key] = value
    return merged
