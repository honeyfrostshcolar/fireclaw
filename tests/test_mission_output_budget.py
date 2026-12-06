from __future__ import annotations

import json

import pytest

from fireclaw_core.agent.harness import AgentHarnessAttempt
from fireclaw_core.gateway.config import load_config
from fireclaw_core.planner.planner_builder import build_planner
from fireclaw_core.provider.provider import ChatCompletion, TokenUsage


def _catalog(tmp_path, cap=8192):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"models": [{
        "id": "synthetic", "name": "Synthetic", "provider": "test",
        "context_window": 32768, "max_tokens": cap, "supports_tools": True,
    }]}))
    return path


@pytest.mark.parametrize("cap,expected", [(8192, 8192), (4096, 4096)])
def test_configured_mission_output_budget_reaches_provider_and_respects_model_cap(tmp_path, monkeypatch, cap, expected):
    planner = build_planner(
        planner_type="llm", provider_base_url="https://example.com/v1",
        provider_api_key="synthetic-key", model="synthetic",
        model_catalog_path=str(_catalog(tmp_path, cap)), max_output_tokens=8192,
    )
    requests = []

    def complete(**kwargs):
        requests.append(kwargs)
        return ChatCompletion(content="ready", tool_calls=None,
                              usage=TokenUsage(10, 1, 11), model="synthetic", finish_reason="stop")

    monkeypatch.setattr(planner._provider_runtime, "chat_completion", complete)
    result = planner._agent_harness.run_attempt(AgentHarnessAttempt(
        role="mission_agent", run_id="budget-test", scope="mission_plan", context_id="budget-test",
        authoritative={"command": "readiness"}, continuity={}, advisory={},
        build_request=lambda *_: ([{"role": "user", "content": "Report readiness."}], []),
        minimum_tool_calls=0, maximum_tool_calls=0,
    ))
    assert requests[0]["max_tokens"] == expected
    assert result.managed_context.manifest.output_reserve_tokens == expected
    assert result.managed_context.manifest.max_input_tokens == 32768 - expected - 656


@pytest.mark.parametrize("value", [0, -1, True, 2.5, "8192"])
def test_mission_output_budget_rejects_invalid_config_values(tmp_path, value):
    config = tmp_path / "sim.toml"
    config.write_text("[planner]\nmax_output_tokens = " + json.dumps(value) + "\n")
    with pytest.raises(ValueError, match="max_output_tokens"):
        load_config(config)


@pytest.mark.parametrize("override,expected", [(None, 8192), (12288, 12288)])
def test_serve_forwards_configured_output_budget_with_cli_precedence(tmp_path, monkeypatch, override, expected):
    from fireclaw_core.gateway import serve
    from fireclaw_core.mission import mission_cli

    path = tmp_path / "sim.toml"
    path.write_text("[planner]\ntype = 'llm'\nmax_output_tokens = 8192\n")
    captured = {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(serve, "run_server_blocking", lambda **kwargs: captured.update(kwargs))
    args = ["serve", "--config", str(path), "--runtime-root", str(tmp_path),
            "--host", "127.0.0.1", "--port", "8766", "--data-dir", str(tmp_path / "state")]
    if override is not None:
        args += ["--planner-max-output-tokens", str(override)]
    assert mission_cli.main(args) == 0
    assert captured["planner_max_output_tokens"] == expected


def test_server_builds_mission_with_requested_budget(tmp_path, monkeypatch):
    from fireclaw_core.gateway.serve import start_server
    from fireclaw_core.mission.mission_gateway import MissionGateway

    monkeypatch.setattr(MissionGateway, "start", lambda self: None)
    gateway = start_server(
        data_dir=tmp_path / "state", planner_type="llm", planner_max_output_tokens=8192,
        provider_base_url="https://example.com/v1", provider_api_key="synthetic-key",
        model="synthetic", model_catalog_path=str(_catalog(tmp_path)),
    )
    assert gateway.mission_agent.planner._context_manager.policy.output_reserve_tokens == 8192
