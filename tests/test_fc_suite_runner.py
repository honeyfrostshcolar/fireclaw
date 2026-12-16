"""Keep provider-dependent, Gazebo, and offline cases separate."""
import json

import pytest

from tools.simulation import run_fc_suite as suite


def test_all_native_runners_are_reachable_without_launching(monkeypatch, tmp_path):
    def deny(*args, **kwargs):
        pytest.fail("plan or offline selection must not spawn external models")

    monkeypatch.setattr(suite.subprocess, "run", deny)
    jobs = suite.build_jobs(suite.catalogue(), tmp_path, 0, None)
    assert [case for job in jobs for case in job["ids"]] == list(suite.catalogue())
    assert all(j["reason"] == "provider_required" for j in jobs[:6])
    assert all(j["reason"] is None and "simulation-smoke" in j["argv"] for j in jobs[6:])
    assert "realistic" in jobs[7]["argv"]
    assert suite.main([]) == 0
    output = tmp_path / "level1"
    args = ["--run", "--case", "FC-01", "--output-dir", str(output)]
    assert suite.main(args) == 2
    assert json.loads((output / "summary.json").read_bytes())["counts"] == {"provider_required": 1}
    with pytest.raises(FileExistsError):
        suite.main(args)


def test_reject_field_profile_and_respect_frozen_model(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[deployment]\nmode="real"\n')
    with pytest.raises(ValueError):
        suite.build_jobs(["FC-01"], tmp_path, 0, path)
    path.write_text('[deployment]\nmode="simulation"\n[provider]\nmodel="different"\n')
    jobs = suite.build_jobs(["FC-01", "FC-16", "FC-26"], tmp_path, 7, path)
    assert [job["reason"] for job in jobs] == [None, "fixed_model_mismatch", "fixed_model_mismatch"]
    assert "7" in jobs[0]["argv"] and str(path) in jobs[0]["argv"]


def test_missing_duplicate_mixed_seed_and_offline_cases(tmp_path):
    path = tmp_path / "batch-summary.json"
    entry = dict(case_id="FC-55", seed=0, passed=True)
    data = dict(mode="simulation-smoke", seed=0, cases=[entry, entry, dict(entry, case_id="FC-56", seed=1)])
    path.write_text(json.dumps(data))
    assert suite.read_results(tmp_path, 9, ["FC-55", "FC-56", "FC-57"], 0) == {
        "FC-55": "duplicate_result", "FC-56": "failed", "FC-57": "missing_result"}
    data["cases"] = [dict(case_id="FC-42", mode="ablation_only", passed=True)]
    path.write_text(json.dumps(data))
    assert suite.read_results(tmp_path, 7, ["FC-42"], 0) == {"FC-42": "passed"}
    path.unlink()
    (tmp_path / "summary.json").write_text(json.dumps(dict(case_id="FC-01", seed=0, status="passed")))
    assert suite.read_results(tmp_path, 1, ["FC-01"], 0)["FC-01"] == "missing_result"

