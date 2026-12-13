"""Regression tests for interactive entry, saved roles and observer management."""
from __future__ import annotations

import json

import pytest

from fireclaw_core.infra import ai_setup, onboarding, pairing_setup, station_setup
from fireclaw_core.mission.mission_cli import build_parser, main


def guide(root, *args):
    return onboarding.Onboarding(build_parser().parse_args([
        "onboard", "--runtime-root", str(root), *args,
    ]))


def answers(monkeypatch, *items):
    scripted = iter(items)
    monkeypatch.setattr("builtins.input", lambda prompt: next(scripted))


def test_exit_keeps_first_run_clean(monkeypatch, tmp_path):
    answers(monkeypatch, "?", "0")
    assert guide(tmp_path).resume() == 0
    assert not list(tmp_path.iterdir())


def test_defer_both_and_resume_without_network(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pairing_setup, "discover", lambda **kw: pytest.fail("No search requested"))
    monkeypatch.setattr(ai_setup, "complete", lambda *_: pytest.fail("No test requested"))
    answers(monkeypatch, "3", "2", "2", "/quit")
    assert guide(tmp_path).resume() == 0
    output = capsys.readouterr().out
    assert output.index("上位机 1/3") < output.index("上位机 2/3") < output.index("上位机 3/3")
    assert not (tmp_path / "station").exists()
    assert not (tmp_path / "ai-preview").exists()
    answers(monkeypatch, "/quit")
    assert guide(tmp_path).resume() == 0
    output = capsys.readouterr().out
    assert "尚未配对" in output and "欢迎使用" not in output


def test_search_after_restart_can_be_cancelled(monkeypatch, tmp_path, capsys):
    onboarding.remember_role(tmp_path, "station", local_only=True)
    seen = []
    monkeypatch.setattr(pairing_setup, "discover", lambda **kw: seen.append(kw["address"]) or [])
    answers(monkeypatch, "/devices", "1", "Q", "/quit")
    assert guide(tmp_path).resume() == 0
    assert seen == ["127.0.0.1"]
    assert "已取消配对" in capsys.readouterr().out
    assert not (tmp_path / "station/connection.json").exists()


def test_saved_model_preserved_without_call(monkeypatch, tmp_path, capsys):
    store = ai_setup.credentials(tmp_path)
    store.set_secret(ai_setup.SECRET, json.dumps({
        "base_url": "https://model.invalid/v1", "api_key": "fixture-secret", "model": "offline-id",
    }))
    saved = store.credentials_file.read_bytes()
    monkeypatch.setattr(ai_setup, "complete", lambda *_: pytest.fail("Unexpected provider call"))
    answers(monkeypatch, "3", "", "2", "/quit")
    assert guide(tmp_path).welcome() == 0
    assert store.credentials_file.read_bytes() == saved
    text = capsys.readouterr().out
    assert "已有模型 offline-id" in text and "fixture-secret" not in text


def test_temporary_model_works_before_pairing(monkeypatch, tmp_path, capsys):
    questions = []
    monkeypatch.setattr(ai_setup, "complete", lambda _, q, **kw: questions.append(q) or "example answer")
    monkeypatch.setattr(ai_setup, "getpass", lambda _: "fixture-secret")
    answers(monkeypatch, "3", "1", "1", "example-model", "y", "n", "2", "hello", "/quit")
    assert guide(tmp_path).welcome() == 0
    assert len(questions) == 2 and questions[-1] == "hello"
    assert not (tmp_path / "ai-preview/credentials.json").exists()
    output = capsys.readouterr().out
    assert "example answer" in output and "本次可用" in output and "fixture-secret" not in output


def test_vehicle_setup_and_simulation_require_distinct_choices(monkeypatch, tmp_path):
    current = guide(tmp_path, "--local-only")
    calls = []
    monkeypatch.setattr(current, "command", lambda *args: calls.append(args) or 0)
    answers(monkeypatch, "1", "0", "1", "1", "2")
    assert current.welcome() == 0
    assert calls == []
    assert current.welcome() == current.welcome() == 0
    assert calls == [("setup", "--mode", "simulation"), ("setup", "--vehicle-link")]


def test_unreachable_vehicle_still_allows_local_choices(monkeypatch, tmp_path, capsys):
    (tmp_path / "station").mkdir()
    (tmp_path / "station/connection.json").write_text("{}")
    current = guide(tmp_path)
    monkeypatch.setattr(current, "open_station", lambda: 2)
    answers(monkeypatch, "/status", "/quit")
    assert current.resume() == 0
    assert "可先使用 AI" in capsys.readouterr().out


def test_upgrade_station_wins_over_vehicle_in_absence_of_explicit_role(monkeypatch, tmp_path):
    for file in ("station/connection.json", "vehicle-link/identity.json"):
        path = tmp_path / file
        path.parent.mkdir()
        path.write_text("{}")
    current = guide(tmp_path)
    calls = []
    monkeypatch.setattr(current, "station_home", lambda: calls.append("tui") or 0)
    assert current.resume() == 0
    assert calls == ["tui"]


def test_simulated_vehicle_stays_local_after_restart(monkeypatch, tmp_path):
    onboarding.remember_role(tmp_path, "vehicle", local_only=True)
    (tmp_path / "vehicle-link").mkdir()
    (tmp_path / "vehicle-link/identity.json").write_text("{}")
    calls = []
    monkeypatch.setattr("fireclaw_core.mission.mission_cli.main", lambda args: calls.append(args) or 0)
    assert guide(tmp_path).resume() == 0
    assert "--local-only" in calls[0] and "--vehicle-link" in calls[0]


def test_diagnose_is_read_only(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("fireclaw_core.infra.vehicle_link.local_interfaces", lambda: [])
    assert main(["diagnose", "--runtime-root", str(tmp_path)]) == 0
    assert "未检测到局域网地址" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_devices_forget_needs_explicit_confirmation(monkeypatch, tmp_path):
    from fireclaw_core.evaluation.artifacts import sha256_file
    home = tmp_path / "station"
    profile = home / "paired" / ("d" * 64) / "profile.json"
    profile.parent.mkdir(parents=True)
    profile.write_text("{}")
    digest = sha256_file(profile)
    record = home / "connection.json"
    record.write_text(json.dumps(dict(
        schema_version=1, profile_path=str(profile), profile_sha256=digest, observer=True,
    )))
    store = station_setup._station_secrets(home, digest)
    store.set_secret(station_setup._TOKEN_ENV, "fixture-secret")
    answers(monkeypatch, "3", "", "3", "YES")
    assert guide(tmp_path).devices() == 0
    assert record.exists() and store.get_secret(station_setup._TOKEN_ENV, False)
    with pytest.raises(ValueError):
        station_setup.forget_observer(tmp_path, "different-record")
    assert guide(tmp_path).devices() == 0
    assert not record.exists() and not store.get_secret(station_setup._TOKEN_ENV, False)
    assert profile.exists()


@pytest.mark.parametrize("command", ["onboard", "devices", "ai", "tui"])
def test_no_prompt_on_redirected_input(command, tmp_path, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert main([command, "--runtime-root", str(tmp_path)]) != 0
    assert not list(tmp_path.iterdir())


def test_role_path_symlink_cannot_write_elsewhere(monkeypatch, tmp_path):
    outside = tmp_path / "other"
    outside.mkdir()
    root = tmp_path / "home"
    root.mkdir()
    (root / "onboarding").symlink_to(outside)
    with pytest.raises(ValueError):
        guide(root)
    assert not list(outside.iterdir())
