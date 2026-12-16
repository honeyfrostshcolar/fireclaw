from __future__ import annotations

import json
from pathlib import Path
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import pytest
import yaml

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.deployment.profile import load_runtime_deployment_profile
from fireclaw_core.infra.real_draft import generate_real_robot_draft
from fireclaw_core.resources import load_setup_template
from tools.release.distribution_check import REQUIRED_WHEEL_FILES


def test_real_robot_templates_are_packaged_and_required_by_wheel_gate() -> None:
    toml_text = load_setup_template("real_robot")
    yaml_text = load_setup_template("real_ros1")
    assert "{{ROBOT_ID}}" in toml_text
    assert "dry_run = true" in toml_text
    assert "profile_reviewed = false" in toml_text
    assert "robot_id: {{ROBOT_ID}}" in yaml_text
    assert "fireclaw_core/resources/setup_templates/real_robot.toml" in REQUIRED_WHEEL_FILES
    assert "fireclaw_core/resources/setup_templates/real_ros1.yaml" in REQUIRED_WHEEL_FILES


def _mock_online_ros1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    scan_frame: str = "laser_frame",
    odom_frame: str = "odom_combined",
    base_frame: str = "base_footprint",
) -> None:
    class Master:
        def getSystemState(self, caller):
            published = [
                ["/wheeltec/scan", ["/rplidarNode"]],
                ["/wheeltec/odom", ["/wheeltec_base"]],
                ["/cmd_pub", ["/planner"]],
            ]
            subscribed = [
                ["/wheeltec/cmd_vel", ["/wheeltec_base"]],
            ]
            return [1, "ok", [published, subscribed, []]]

        def getTopicTypes(self, caller):
            return [1, "ok", [
                ["/wheeltec/scan", "sensor_msgs/LaserScan"],
                ["/wheeltec/odom", "nav_msgs/Odometry"],
                ["/wheeltec/cmd_vel", "geometry_msgs/Twist"],
            ]]

    monkeypatch.setattr("xmlrpc.client.ServerProxy", lambda *args, **kwargs: Master())
    monkeypatch.setattr("fireclaw_core.infra.vehicle_adaptation.shutil.which", lambda name: "/fake/rostopic")
    monkeypatch.setattr("fireclaw_core.infra.vehicle_hardware.shutil.which", lambda name: None)

    def _fake_sample_topic(self, topic: str, **kwargs):
        import time

        start = time.time_ns() - 200_000_000
        samples = []
        for stamp in (start, start + 100_000_000):
            header = {
                "stamp": {"secs": stamp // 10**9, "nsecs": stamp % 10**9},
                "frame_id": scan_frame if topic == "/wheeltec/scan" else odom_frame,
            }
            if topic == "/wheeltec/scan":
                samples.append({"header": header, "range_max": 10.5})
            else:
                samples.append({"header": header, "child_frame_id": base_frame})
        return {"status": "ok", "samples": samples, "bounded": {"exit_code": 0}}

    monkeypatch.setattr("fireclaw_core.ros.ros1_diagnostics.Ros1DiagnosticsBackend.sample_topic", _fake_sample_topic)
    monkeypatch.delenv("ROS_VERSION", raising=False)
    monkeypatch.setenv("ROS_DISTRO", "melodic")
    ws_devel = tmp_path / "wheeltec_ws" / "devel"
    ws_devel.mkdir(parents=True)
    (ws_devel / "setup.bash").write_text("# setup\n", encoding="utf-8")
    monkeypatch.setenv("CMAKE_PREFIX_PATH", f"{ws_devel}:/opt/ros/melodic")


def test_generate_real_draft_populates_live_ros1_values_and_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_online_ros1(monkeypatch, tmp_path)
    runtime_root = tmp_path / "runtime"
    result = generate_real_robot_draft(
        runtime_root=runtime_root,
        robot_id="wheeltec-01",
        include_formation=True,
    )
    assert result["status"] == "draft_generated"
    assert result["ros1_online"] is True
    assert result["robot_action_started"] is False
    assert result["real_robot_motion_authorized"] is False

    toml_path = Path(result["profile_path"])
    yaml_path = Path(result["ros1_config_path"])
    checklist_path = Path(result["checklist_path"])
    assert toml_path.is_file() and yaml_path.is_file() and checklist_path.is_file()

    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert raw["robot"]["id"] == "wheeltec-01"
    nav_cfg = raw["deployment"]["bindings"]["navigation"]
    assert nav_cfg["max_linear_velocity"] == 0.3
    assert nav_cfg["min_translational_velocity"] == 0.1
    assert nav_cfg["max_angular_velocity"] == 0.4
    assert nav_cfg["min_angular_velocity"] == 0.2
    assert nav_cfg["max_linear_acceleration"] == 1.0
    assert nav_cfg["max_angular_acceleration"] == 3.5
    assert nav_cfg["allow_reverse"] is False
    assert raw["robot_gateway"]["dry_run"] is True
    assert raw["robot_agent"]["enabled"] is False
    assert raw["hardware_safety_acceptance"]["profile_reviewed"] is False
    assert raw["plugins"]["config"]["fireclaw.navigation.move-base"]["real_mutation_enabled"] is False
    assert raw["deployment"]["ros1"]["distro"] == "melodic"
    assert str(tmp_path / "wheeltec_ws" / "devel" / "setup.bash") in raw["deployment"]["ros1"]["setup_files"]
    nav = raw["deployment"]["bindings"]["navigation"]
    assert nav["scan_topic"] == "/wheeltec/scan"
    assert nav["scan_frame"] == "laser_frame"
    assert nav["odom_topic"] == "/wheeltec/odom"
    assert nav["odom_frame"] == "odom_combined"
    assert nav["base_frame"] == "base_footprint"
    assert nav["cmd_vel_topic"] == "/wheeltec/cmd_vel"
    assert nav["laser_max_range"] == 10.5
    assert "fireclaw.navigation.move-base" in raw["plugins"]["selected"]
    assert "fireclaw.formation.abc-swarm" in raw["plugins"]["selected"]
    assert raw["plugins"]["config"]["fireclaw.formation.abc-swarm"]["enabled"] is False

    # Must parse cleanly through production profile loaders.
    robot_prof = load_robot_capability_profile(toml_path)
    deploy_prof = load_runtime_deployment_profile(toml_path)
    assert robot_prof.robot_id == "wheeltec-01"
    assert deploy_prof.mode == "real"

    yaml_data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert yaml_data["robot_id"] == "wheeltec-01"
    assert "/wheeltec/scan" in checklist_path.read_text(encoding="utf-8")


def test_generate_real_draft_offline_falls_back_with_sanitized_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    monkeypatch.delenv("CMAKE_PREFIX_PATH", raising=False)
    out_dir = tmp_path / "exported"
    result = generate_real_robot_draft(
        runtime_root=tmp_path / "runtime",
        output_dir=out_dir,
        robot_id="wheeltec\n\"inject\"",
        include_formation=False,
    )
    assert result["ros1_online"] is False
    toml_path = Path(result["profile_path"])
    assert toml_path.parent == out_dir.resolve()
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert raw["robot"]["id"] == "wheeltecinject"
    assert raw["deployment"]["bindings"]["navigation"]["scan_topic"] == "/scan"
    assert "fireclaw.formation.abc-swarm" not in raw["plugins"]["selected"]
    assert "robot_launch" in result["manual_required"]
    assert "map_file" in result["manual_required"]


def test_cli_setup_generate_real_json_and_flag_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from fireclaw_core.mission.mission_cli import main

    _mock_online_ros1(monkeypatch, tmp_path)
    out_dir = tmp_path / "cli-draft"
    code = main([
        "setup", "--generate-real", "--with-formation",
        "--runtime-root", str(tmp_path / "rt"),
        "--output-dir", str(out_dir),
        "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "draft_generated"
    assert payload["include_formation"] is True
    assert payload["auto_filled"]["scan_topic"] == "/wheeltec/scan"
    assert Path(payload["profile_path"]).parent == out_dir.resolve()

    # Conflicting flags must fail cleanly with exit code 2.
    assert main(["setup", "--generate-real", "--mode", "simulation", "--json"]) == 2
    capsys.readouterr()
    assert main(["setup", "--output-dir", str(out_dir), "--json"]) == 2
    capsys.readouterr()


def test_interactive_vehicle_link_auto_exports_draft_when_ros1_online(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO
    import sys
    import types
    from fireclaw_core.infra.user_setup import handle_setup
    from fireclaw_core.mission.mission_cli import build_parser

    _mock_online_ros1(monkeypatch, tmp_path)
    called: list[dict] = []

    def fake_link(runtime_root, adaptation, *, out, local_only=False):
        called.append(dict(runtime_root=runtime_root, local_only=local_only))

    monkeypatch.setitem(
        sys.modules,
        "fireclaw_core.infra.pairing_setup",
        types.SimpleNamespace(run_vehicle_link=fake_link),
    )

    class TtyStringIO(StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(
        "fireclaw_core.deployment.deployer.build_deployment_plan",
        lambda path: types.SimpleNamespace(fingerprint="abc123", plugins=(1,)),
    )
    answers = iter([
        "wheeltec-01",  # robot_id
        "1",            # built-in robot_base.launch template
        "",             # starter template (no launch selected)
        "1",            # chassis preset
        "",             # max_linear
        "",             # max_angular
        "",             # skip map
        "n",            # decline mapless exploration
        "n",            # formation
        "0",            # skip AI
    ])
    out = TtyStringIO()
    args = build_parser().parse_args([
        "setup", "--vehicle-link", "--runtime-root", str(tmp_path / "rt"),
    ])
    code = handle_setup(args, out=out, input_fn=lambda _p="": next(answers), stdin_is_tty=True)
    assert code == 0
    assert len(called) == 1
    draft_toml = tmp_path / "rt" / "real" / "wheeltec-01" / "fireclaw.real.toml"
    assert draft_toml.is_file()
    rendered = out.getvalue()
    assert "实车配置已完成保存" in rendered
    assert str(draft_toml) in rendered


def test_cli_setup_generate_real_tty_does_not_fall_back_to_onboarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from fireclaw_core.mission.mission_cli import main

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    out_dir = tmp_path / "tty-draft"
    code = main([
        "setup", "--generate-real", "--runtime-root", str(tmp_path / "rt"),
        "--output-dir", str(out_dir),
    ])
    assert code == 0
    out_text = capsys.readouterr().out
    assert "实机配置草稿" in out_text
    assert (out_dir / "fireclaw.real.toml").is_file()


def test_generate_real_draft_exploration_mode_validates_deployment_plan_without_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fireclaw_core.deployment import build_deployment_plan
    from fireclaw_core.deployment.command import DeploymentCommandResult

    _mock_online_ros1(monkeypatch, tmp_path)
    monkeypatch.setenv("ROS_DISTRO", "noetic")
    ros_root = tmp_path / "opt_ros_noetic"
    for pkg in ("gmapping", "move_base", "explore_lite", "map_server"):
        pkg_dir = ros_root / "share" / pkg
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.xml").write_text(f"<package><name>{pkg}</name></package>", encoding="utf-8")

    # Also provide fake /opt/ros/melodic/setup.bash equivalent via env mock in runner.
    robot_launch = tmp_path / "robot_base.launch"
    robot_launch.write_text("<launch/>", encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    assets_root = tmp_path / "assets"
    draft = generate_real_robot_draft(
        runtime_root=runtime_root,
        assets_root=assets_root,
        robot_id="wheeltec-explore",
        include_exploration=True,
        robot_launch=robot_launch,
    )
    assert draft["include_exploration"] is True
    assert "map_file" not in draft["manual_required"]
    assert "real_exploration_enabled" in draft["manual_required"]

    toml_path = Path(draft["profile_path"])
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert "fireclaw.exploration.explore-lite" in raw["plugins"]["selected"]
    assert "fireclaw.navigation.move-base" not in raw["plugins"]["selected"]
    assert "map_file" not in raw["deployment"]["bindings"]["navigation"]
    explore_cfg = raw["plugins"]["config"]["fireclaw.exploration.explore-lite"]
    assert explore_cfg["enabled"] is True
    assert explore_cfg["real_exploration_enabled"] is False
    assert explore_cfg["output_dir"] == str((assets_root / "maps").resolve())

    # Point setup_files to existing mock setup.bash so _validate_profile_files passes.
    setup_sh = tmp_path / "setup.bash"
    setup_sh.write_text("# setup\n", encoding="utf-8")
    toml_text = toml_path.read_text(encoding="utf-8").replace('"/opt/ros/noetic/setup.bash"', json.dumps(str(setup_sh)))
    toml_path.write_text(toml_text, encoding="utf-8")

    class FakeRunner:
        def run(self, argv, *, timeout_seconds, max_output_bytes, env=None):
            payload = (
                "ROS_DISTRO=noetic\x00"
                f"CMAKE_PREFIX_PATH={ros_root}\x00"
            )
            return DeploymentCommandResult(
                argv=tuple(argv), exit_code=0, output=payload, duration_seconds=0.01,
            )

    plan = build_deployment_plan(toml_path, output_root=tmp_path / "deploy_out", runner=FakeRunner())
    assert "fireclaw.exploration.explore-lite" in {p.plugin_id for p in plan.plugins}
    explore_plan = next(p for p in plan.plugins if p.plugin_id == "fireclaw.exploration.explore-lite")
    assert explore_plan.descriptor.launch.file.name == "fireclaw_exploration_real.launch"


def test_generate_real_draft_with_vision_probes_camera_topics_and_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fireclaw_core.infra.vehicle_lab import load_lab_vehicle

    _mock_online_ros1(monkeypatch, tmp_path)
    adaptation = {
        "bindings": {
            "laser_scan": {"topic": "/scan"},
            "odometry": {"topic": "/odom"},
            "rgb_image": {"topic": "/camera/rgb/image_raw"},
            "depth_image": {"topic": "/camera/depth/image_raw"},
            "camera_info": {"topic": "/camera/depth/camera_info"},
        },
        "readings": {"laser_scan": {"range_max_m": 10.5}},
    }
    draft = generate_real_robot_draft(
        runtime_root=tmp_path / "rt",
        assets_root=tmp_path / "assets",
        robot_id="wheeltec-rgbd",
        include_vision=True,
        adaptation=adaptation,
        probe_frames=False,
    )
    assert draft["include_vision"] is True
    assert "real_observation_enabled" in draft["manual_required"]
    assert "real_depth_grounding_enabled" in draft["manual_required"]
    assert draft["auto_filled"]["rgb_topic"] == "/camera/rgb/image_raw"
    assert draft["auto_filled"]["depth_topic"] == "/camera/depth/image_raw"
    assert draft["auto_filled"]["camera_info_topic"] == "/camera/depth/camera_info"

    toml_path = Path(draft["profile_path"])
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert "fireclaw.perception.rgb-vlm" in raw["plugins"]["selected"]
    vision_cfg = raw["plugins"]["config"]["fireclaw.perception.rgb-vlm"]
    assert vision_cfg["enabled"] is True
    assert vision_cfg["real_observation_enabled"] is False
    assert vision_cfg["depth_grounding_enabled"] is True
    assert vision_cfg["real_depth_grounding_enabled"] is False
    assert vision_cfg["topic"] == "/camera/rgb/image_raw"

    # Unlocking real vision flags prevents loading as an unreviewed scratch lab vehicle.
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            "real_observation_enabled = false", "real_observation_enabled = true"
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="hardware-safety"):
        load_lab_vehicle(toml_path)


def test_generate_real_draft_derives_world_memory_from_verified_static_map_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fireclaw_core.gateway.config import load_config
    from fireclaw_core.memory.world_scope import WorldMemoryScope
    from fireclaw_core.mission.mission_cli import main

    _mock_online_ros1(monkeypatch, tmp_path)
    maps_dir = tmp_path / "maps"
    maps_dir.mkdir()
    pgm = maps_dir / "lab_floor1.pgm"
    pgm.write_bytes(b"P5\n2 2\n255\n\x00\x00\xfe\xfe")
    yaml_path = maps_dir / "lab_floor1.yaml"
    yaml_path.write_text("image: lab_floor1.pgm\nresolution: 0.05\norigin: [0.0, 0.0, 0.0]\n", encoding="utf-8")

    out_dir = tmp_path / "cli_draft"
    code = main([
        "setup", "--generate-real", "--runtime-root", str(tmp_path / "rt"),
        "--output-dir", str(out_dir), "--with-vision",
        "--map-file", str(yaml_path), "--world-env", "wheeltec-hall",
    ])
    assert code == 0
    raw = tomllib.loads((out_dir / "fireclaw.real.toml").read_text(encoding="utf-8"))
    wm = WorldMemoryScope.from_config(raw["world_memory"])
    assert wm is not None
    assert wm.environment_id == "wheeltec-hall"
    assert wm.map_id == "lab_floor1"
    assert wm.map_revision.startswith("map-sha256:")
    assert wm.frame_id == "map"

    loaded_cfg = load_config(out_dir / "fireclaw.real.toml")
    assert WorldMemoryScope.from_config(loaded_cfg["world_memory"]) == wm

    # Updating the map pixels rotates map_revision automatically.
    pgm.write_bytes(b"P5\n2 2\n255\n\xff\x00\xfe\xfe")
    rotated = generate_real_robot_draft(
        runtime_root=tmp_path / "rt2",
        output_dir=tmp_path / "draft2",
        robot_id="wheeltec-01",
        map_file=yaml_path,
        world_environment_id="wheeltec-hall",
        probe_frames=False,
    )
    assert rotated["world_memory"] is not None
    assert rotated["world_memory"]["map_revision"] != wm.map_revision

    # Placeholder (nonexistent) map_file or exploration mode never fabricates [world_memory].
    missing_map_draft = generate_real_robot_draft(
        runtime_root=tmp_path / "rt3",
        output_dir=tmp_path / "draft3",
        robot_id="wheeltec-01",
        probe_frames=False,
    )
    assert missing_map_draft["world_memory"] is None
    raw_missing = tomllib.loads(Path(missing_map_draft["profile_path"]).read_text(encoding="utf-8"))
    assert "world_memory" not in raw_missing

    explore_draft = generate_real_robot_draft(
        runtime_root=tmp_path / "rt4",
        output_dir=tmp_path / "draft4",
        robot_id="wheeltec-01",
        include_exploration=True,
        probe_frames=False,
    )
    assert explore_draft["world_memory"] is None


