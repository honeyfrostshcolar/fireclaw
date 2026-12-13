"""Prepare two same-host simulation Gateways from an existing private config.

The original robot keeps its identity and storage. The second config inherits
the existing Provider credentials, which are never printed. No service starts.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from fireclaw_core.infra import tomllib_compat as tomllib

SECOND_ROBOT_ID = "gazebo_turtlebot3_2"
SECOND_PROFILE = REPO_ROOT / "examples/robot_profiles/gazebo_turtlebot3_2.toml"
FIRST_PROFILE = REPO_ROOT / "examples/robot_profiles/gazebo_turtlebot3.toml"
SECOND_PEER = {
    "peer_id": SECOND_ROBOT_ID,
    "key_id": "gazebo-2-local-v1",
    "key_file": ".fireclaw/replication/gazebo_turtlebot3_2.key",
}


def toml_text(data: dict) -> str:
    """Serialize the scalar/table/array-of-table shapes used by this config."""
    lines: list[str] = []

    def value(item):
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (str, int, float)):
            return json.dumps(item, ensure_ascii=False, allow_nan=False)
        if isinstance(item, list):
            return "[" + ", ".join(value(child) for child in item) + "]"
        raise ValueError("Unsupported value in simulation TOML")

    def emit(table, path=(), array=False):
        if path:
            key = ".".join(json.dumps(part) for part in path)
            lines.extend(["", ("[[" + key + "]]" if array else "[" + key + "]")])
        for key, item in table.items():
            if isinstance(item, dict) or (isinstance(item, list) and item and isinstance(item[0], dict)):
                continue
            lines.append(f"{json.dumps(key)} = {value(item)}")
        for key, item in table.items():
            if isinstance(item, dict):
                emit(item, (*path, key))
            elif isinstance(item, list) and item and isinstance(item[0], dict):
                for child in item:
                    if not isinstance(child, dict):
                        raise ValueError("Mixed table/scalar array in simulation TOML")
                    emit(child, (*path, key), True)

    emit(data)
    result = "\n".join(lines).lstrip() + "\n"
    if tomllib.loads(result) != data:
        raise ValueError("Simulation TOML round-trip mismatch")
    return result


def prepare_configs(raw: dict) -> tuple[dict, dict]:
    if raw.get("deployment", {}).get("mode") != "simulation":
        raise ValueError("Two-robot demo requires an explicitly simulated deployment")
    if raw.get("robot", {}).get("id") != "gazebo_turtlebot3":
        raise ValueError("This demo extends the existing gazebo_turtlebot3 deployment")
    primary = deepcopy(raw)
    primary.setdefault("mission", {})["robot_profiles"] = [str(FIRST_PROFILE), str(SECOND_PROFILE)]
    replication = primary.setdefault("memory_replication", {})
    peers = replication.setdefault("peers", [])
    matching = [peer for peer in peers if peer.get("peer_id") == SECOND_ROBOT_ID]
    if matching and matching != [SECOND_PEER]:
        raise ValueError("Second robot replication identity already has a different configuration")
    if not matching:
        peers.append(dict(SECOND_PEER))

    second = deepcopy(primary)
    with SECOND_PROFILE.open("rb") as handle:
        profile = tomllib.load(handle)
    second["robot"] = deepcopy(profile["robot"])
    robot_data = REPO_ROOT / "data/robots" / SECOND_ROBOT_ID
    second["robot"]["data_dir"] = str(robot_data)
    second["robot"]["ros1_config"] = str(REPO_ROOT / "examples/ros1_configs/gazebo_turtlebot3_2_move_base.yaml")
    second["capability_skill_chains"] = deepcopy(profile["capability_skill_chains"])
    gateway = second.setdefault("robot_gateway", {})
    gateway.update({
        "host": "127.0.0.1", "port": 8767,
        "profile_path": str(SECOND_PROFILE),
        "robot_id": SECOND_ROBOT_ID,
        "memory_path": str(robot_data / "memory.jsonl"),
        "event_path": str(robot_data / "events.jsonl"),
        "task_queue_path": str(robot_data / "tasks.jsonl"),
        "runtime_state_path": str(robot_data / "runtime.sqlite3"),
        "embodied_memory_path": str(robot_data / "embodied-memory.jsonl"),
        "embodied_memory_index": str(robot_data / "embodied-memory-index.sqlite3"),
        "embodied_runtime_mode": "simulation",
    })
    configs = second.setdefault("plugins", {}).setdefault("config", {})
    configs.setdefault("fireclaw.perception.rgb-vlm", {})["topic"] = "/robot2/camera/image_raw"
    configs.setdefault("fireclaw.navigation.move-base", {}).update({
        "namespace": "/robot2", "map_frame": "map", "base_frame": "robot2/base_footprint",
    })
    navigation = second["deployment"].setdefault("bindings", {}).setdefault("navigation", {})
    navigation.update({
        "scan_topic": "/robot2/scan", "scan_frame": "robot2/base_scan",
        "cmd_vel_topic": "/robot2/cmd_vel", "odom_topic": "/robot2/odom",
        "map_frame": "map", "odom_frame": "robot2/odom", "base_frame": "robot2/base_footprint",
        "initial_pose_x": -2.0, "initial_pose_y": 0.8, "initial_pose_yaw": 0.0,
    })
    sandbox = second["deployment"].get("sandbox", {}).get("robot_agent")
    if isinstance(sandbox, dict):
        sandbox["workspace_root"] = str(robot_data / "agent-workspace")
    return primary, second


def write_private_config(path: Path, content: str, *, replace_existing: bool) -> None:
    """Publish an owner-only complete file without a Codex tooling dependency."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if replace_existing:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "fireclaw.sim.toml")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "fireclaw.sim.robot2.toml")
    parser.add_argument("--force", action="store_true", help="Replace an existing generated second-robot config")
    args = parser.parse_args()
    source, output = args.config.absolute(), args.output.absolute()
    if source.is_symlink() or output.is_symlink() or source == output:
        raise ValueError("Simulation configs must use distinct regular file paths")
    if output.exists() and not args.force:
        raise FileExistsError("Second-robot config already exists; inspect it before using --force")
    original = source.read_text(encoding="utf-8")
    raw = tomllib.loads(original)
    primary, second = prepare_configs(raw)
    # Preserve all original comments and private values; edit only Mission's
    # profile list and add the independently scoped replication peer.
    profiles = json.dumps(primary["mission"]["robot_profiles"], ensure_ascii=False)
    section = re.compile(r"(?ms)^(\[mission\][^\n]*\n)(.*?)(?=^\[|\Z)")

    def replace_profiles(match):
        body, count = re.subn(r"(?m)^robot_profiles\s*=.*$", "robot_profiles = " + profiles, match[2])
        if count != 1:
            raise ValueError("Expected one mission.robot_profiles setting")
        return match[1] + body

    updated, count = section.subn(replace_profiles, original)
    if count != 1:
        raise ValueError("Expected one [mission] table")
    if SECOND_PEER not in raw.get("memory_replication", {}).get("peers", []):
        updated += "\n[[memory_replication.peers]]\n" + "\n".join(
            f"{key} = {json.dumps(item)}" for key, item in SECOND_PEER.items()
        ) + "\n"
    if tomllib.loads(updated) != primary:
        raise ValueError("Unrelated primary configuration would change")
    second_text = "# Generated private two-robot simulation config. Contains inherited credentials.\n" + toml_text(second)
    if source.read_text(encoding="utf-8") != original:
        raise RuntimeError("Primary simulation configuration changed during preparation")
    write_private_config(output, second_text, replace_existing=args.force)
    if updated != original:
        write_private_config(source, updated, replace_existing=True)
    if tomllib.loads(source.read_text()) != primary or tomllib.loads(output.read_text()) != second:
        raise RuntimeError("Generated simulation configuration does not match expected values")
    print(json.dumps({"status": "prepared", "mission_config": str(source), "second_robot_config": str(output), "robot_count": 2, "services_started": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
