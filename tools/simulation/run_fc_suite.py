"""Plan or run the original FC-01..61 curriculum. Never connects to a field robot.

The default prints a plan. --run without --provider-config runs the local
simulation groups only. A provider config explicitly enables the original
LLM tests, which can incur charges. Preserve the original graders and seeds.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from fireclaw_core.evaluation.field_curriculum import catalogue
from fireclaw_core.infra import tomllib_compat as tomllib


def build_jobs(selected, output: Path, seed: int, provider: Path | None):
    """Group only at the boundaries already implemented by the native runners."""
    if provider:
        provider = provider.resolve()
        with provider.open("rb") as handle:
            cfg = tomllib.load(handle)
        if cfg.get("deployment", {}).get("mode") != "simulation":
            raise ValueError("Expected an explicit simulation profile")
    jobs = []
    for level in range(1, 10):
        ids = [c.number for c in catalogue().values() if c.level == level and c.number in selected]
        if not ids:
            continue
        directory = output / f"level{level}"
        script = Path(__file__).with_name(f"run_curriculum_level{1 if level <= 6 else level}.py")
        argv = [sys.executable, str(script.resolve()), "--case", *ids,
                "--seed", str(seed), "--output-dir", str(directory)]
        reason = None
        if level <= 6:
            if not provider:
                reason = "provider_required"
            else:
                spec = ROOT / f"tests/fixtures/embodied_eval/firefighting/level{level}_cases.json"
                expected = json.loads(spec.read_bytes()).get("model")
                if expected and cfg["provider"]["model"] != expected:
                    reason = "fixed_model_mismatch"
                argv.extend(["--keep-going", "--config", str(provider)])
        else:
            argv.extend(["--mode", "simulation-smoke"])
            if level == 8:
                argv.extend(["--scene-variant", "realistic"])
        jobs.append(dict(level=level, ids=ids, argv=argv, reason=reason, directory=directory))
    return jobs


def read_results(directory: Path, level: int, ids: list[str], seed: int) -> dict:
    """No success inferred from process exit status, old files or a sibling case."""
    states = dict.fromkeys(ids, "missing_result")
    if level < 7:
        for number in ids:
            path = (directory if len(ids) == 1 else directory / f"{number}-r0") / "summary.json"
            if path.is_file():
                row = json.loads(path.read_bytes())
                if row.get("case_id") == number and row.get("seed") == seed and row.get("real_llm") is True:
                    states[number] = "passed" if row.get("status") == "passed" else "failed"
        return states
    batch = directory / "batch-summary.json"
    if not batch.is_file():
        return states
    data = json.loads(batch.read_bytes())
    if data.get("mode") != "simulation-smoke" or (level == 8 and data.get("scene_variant") != "realistic"):
        return states
    seen = set()
    for row in data["cases"]:
        number = row["case_id"]
        if number not in states:
            continue
        if number in seen:
            states[number] = "duplicate_result"
            continue
        seen.add(number)
        if number == "FC-42":
            valid = row.get("mode") == "ablation_only" and row.get("passed") is True
        elif level == 9:
            valid = data.get("seed") == seed and row.get("seed") == seed and row.get("passed") is True
        else:
            valid = (row.get("mode") == "simulation-smoke" and row.get("seed") == seed
                     and row.get("status") == "passed" and (row.get("grading") or {}).get("passed") is True)
        states[number] = "passed" if valid else "failed"
    return states


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=list(catalogue()), nargs="+")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--provider-config", type=Path, help="Opt in to external models for FC-01..30")
    args = parser.parse_args(argv)
    if args.run and not args.output_dir:
        parser.error("--run requires a new --output-dir")
    output = (args.output_dir or ROOT / "results/fc-suite").resolve()
    selected = args.case or list(catalogue())
    jobs = build_jobs(selected, output, args.seed, args.provider_config)
    for job in jobs:
        ids = job["ids"]
        print(f"Level {job['level']}  {' '.join(ids)}  {job['reason'] or 'ready'}", flush=True)
    if not args.run:
        return 0

    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    results = {n: dict(status="not_run", source_sha256=c.digest, suite_version=c.version, level=c.level)
               for n, c in catalogue().items() if n in selected}
    exits = {}

    def save():
        counts = dict(Counter(r["status"] for r in results.values()))
        report = dict(seed=args.seed, real_hardware=False, counts=counts, cases=results, exit_codes=exits)
        temp = output / "progress.tmp"
        temp.write_text(json.dumps(report, indent=2) + "\n")
        temp.replace(output / "summary.json")

    save()
    for job in jobs:
        level = job["level"]
        if job["reason"]:
            states = dict.fromkeys(job["ids"], job["reason"])
        else:
            for number in job["ids"]:
                results[number]["status"] = "running"
            save()
            try:
                with (output / f"level{level}.log").open("x") as log:
                    proc = subprocess.run(job["argv"], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
                exits[level] = proc.returncode
                states = read_results(job["directory"], level, job["ids"], args.seed)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"Level {level}: {type(exc).__name__}", file=sys.stderr)
                states = dict.fromkeys(job["ids"], "runner_error")
        for number, status in states.items():
            results[number]["status"] = status
        save()
        print(f"Level {level}  {dict(Counter(states.values()))}", flush=True)
    return 0 if not any(exits.values()) and all(r["status"] == "passed" for r in results.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())

