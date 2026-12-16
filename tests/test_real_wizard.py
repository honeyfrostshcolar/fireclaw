from __future__ import annotations

import json
import os
from pathlib import Path
import stat
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import pytest

from fireclaw_core.agent.robot_profile import load_robot_capability_profile
from fireclaw_core.deployment.profile import load_runtime_deployment_profile
from fireclaw_core.infra.real_draft import generate_real_robot_draft


def test_generate_real_draft_accepts_overrides_and_writes_runtime_env_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    robot_launch = tmp_path / "robot_base.launch"
    robot_launch.write_text("<launch/>", encoding="utf-8")
    map_yaml = tmp_path / "map2.yaml"
    map_yaml.write_text("image: map2.pgm\nresolution: 0.05\n", encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    out_dir = runtime_root / "real" / "wheeltec-01"

    result = generate_real_robot_draft(
        runtime_root=runtime_root,
        output_dir=out_dir,
        robot_id="wheeltec-01",
        include_formation=True,
        formation_enabled=True,
        robot_launch=robot_launch,
        map_file=map_yaml,
        footprint=[[-0.20, -0.18], [-0.20, 0.18], [0.20, 0.18], [0.20, -0.18]],
        max_linear_velocity=0.35,
        max_angular_velocity=0.90,
        provider_name="DeepSeek",
        provider_base_url="https://api.deepseek.com",
        provider_model="deepseek-chat",
        provider_api_key="sk-secret-value-never-in-toml",
    )
    assert result["status"] == "draft_generated"
    assert result["runtime_env_path"] is not None

    toml_path = Path(result["profile_path"])
    toml_text = toml_path.read_text(encoding="utf-8")
    assert "sk-secret-value-never-in-toml" not in toml_text
    raw = tomllib.loads(toml_text)
    assert raw["provider"]["name"] == "DeepSeek"
    assert raw["provider"]["base_url"] == "https://api.deepseek.com"
    assert raw["provider"]["model"] == "deepseek-chat"
    assert raw["provider"]["api_key_env"] == "FIRECLAW_PROVIDER_API_KEY"
    assert raw["deployment"]["launch"]["robot_launch"] == str(robot_launch)
    nav = raw["deployment"]["bindings"]["navigation"]
    assert nav["map_file"] == str(map_yaml)
    assert nav["footprint"] == [[-0.2, -0.18], [-0.2, 0.18], [0.2, 0.18], [0.2, -0.18]]
    assert nav["max_linear_velocity"] == 0.35
    assert nav["max_angular_velocity"] == 0.9
    assert raw["plugins"]["config"]["fireclaw.formation.abc-swarm"]["enabled"] is True
    assert raw["robot_gateway"]["dry_run"] is True
    assert raw["hardware_safety_acceptance"]["profile_reviewed"] is False

    env_path = Path(result["runtime_env_path"])
    assert env_path.is_file()
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert "FIRECLAW_PROVIDER_API_KEY=sk-secret-value-never-in-toml\n" in env_path.read_text(encoding="utf-8")

    load_robot_capability_profile(toml_path)
    load_runtime_deployment_profile(toml_path)


def test_wizard_discovers_filtered_launches_and_maps_and_computes_footprint(tmp_path: Path) -> None:
    from fireclaw_core.infra.real_wizard import (
        discover_launch_candidates,
        discover_map_candidates,
        footprint_from_dimensions,
    )

    ws = tmp_path / "wheeltec_robot" / "src" / "turn_on_wheeltec_robot"
    launch_dir = ws / "launch"
    map_dir = ws / "map"
    launch_dir.mkdir(parents=True)
    map_dir.mkdir(parents=True)

    good_base = launch_dir / "turn_on_wheeltec_robot.launch"
    good_lidar = launch_dir / "wheeltec_lidar.launch"
    ignored_gazebo = launch_dir / "gazebo_world.launch"
    linked_launch = launch_dir / "link_robot.launch"
    for target in (good_base, good_lidar, ignored_gazebo):
        target.write_text("<launch/>", encoding="utf-8")
    linked_launch.symlink_to(good_base)

    good_map = map_dir / "map2.yaml"
    good_map.write_text("image: map2.pgm\nresolution: 0.05\n", encoding="utf-8")
    non_map_yaml = ws / "costmap_params.yaml"
    non_map_yaml.write_text("obstacle_range: 2.5\n", encoding="utf-8")

    launches = discover_launch_candidates(search_roots=(tmp_path / "wheeltec_robot",))
    assert good_base in launches and good_lidar in launches
    assert ignored_gazebo not in launches
    assert linked_launch not in launches

    maps = discover_map_candidates(search_roots=(tmp_path / "wheeltec_robot",))
    assert maps == [good_map.resolve()]

    assert footprint_from_dimensions(0.40, 0.36) == [
        [-0.2, -0.18], [-0.2, 0.18], [0.2, 0.18], [0.2, -0.18],
    ]


def test_run_real_robot_wizard_completes_all_steps_validates_plan_and_reuses_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO
    from types import SimpleNamespace
    from fireclaw_core.infra.real_wizard import run_real_robot_wizard

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    ws = tmp_path / "wheeltec_robot" / "src" / "pkg"
    (ws / "launch").mkdir(parents=True)
    (ws / "map").mkdir(parents=True)
    launch_file = ws / "launch" / "robot_base.launch"
    launch_file.write_text("<launch/>", encoding="utf-8")
    map_file = ws / "map" / "site.yaml"
    map_file.write_text("image: site.pgm\nresolution: 0.05\n", encoding="utf-8")
    (ws / "map" / "site.pgm").write_bytes(b"P5\n1 1\n255\n\x00")

    plan_calls: list[Path] = []
    monkeypatch.setattr(
        "fireclaw_core.deployment.deployer.build_deployment_plan",
        lambda path: (plan_calls.append(Path(path)), SimpleNamespace(fingerprint="abc123", plugins=(1, 2)))[1],
    )

    answers = iter([
        "wheeltec-02",  # Step 1: robot_id
        "1",            # Step 2: generate robot_base.launch from built-in template
        "1",            # Step 2: pick discovered robot_base.launch as base
        "",             # Step 2: skip separate lidar launch
        "c",            # Step 3: continue even though ROS1 offline in test
        "1",            # Step 4: small differential chassis preset
        "",             # Step 4: keep default max linear velocity
        "",             # Step 4: keep default max angular velocity
        "1",            # Step 4: pick discovered site.yaml
        "y",            # Step 4: import map bundle into standard maps/
        "y",            # Step 4: include formation plugin
        "1",            # Step 5: choose DeepSeek preset
        "deepseek-chat",# Step 5: model id
        "n",            # Step 5: skip live network probe in offline test
    ])
    out = StringIO()
    runtime_root = tmp_path / "rt"
    assets_root = tmp_path / "fireclaw_assets"
    result = run_real_robot_wizard(
        runtime_root=runtime_root,
        assets_root=assets_root,
        out=out,
        input_fn=lambda _prompt="": next(answers),
        secret_fn=lambda _prompt="": "sk-wizard-test-key",
        search_roots=(tmp_path / "wheeltec_robot",),
    )
    assert result["robot_id"] == "wheeltec-02"
    assert result["plan_ok"] is True
    assert len(plan_calls) == 1
    generated_launch = assets_root / "launch" / "robot_base.launch"
    assert generated_launch.is_file()
    assert str(launch_file.resolve()) in generated_launch.read_text(encoding="utf-8")
    imported_map = (assets_root / "maps" / "site.yaml").resolve()
    assert imported_map.is_file()
    assert (assets_root / "maps" / "site.pgm").is_file()
    profile_path = Path(result["profile_path"])
    assert profile_path == (runtime_root / "real" / "wheeltec-02" / "fireclaw.real.toml").resolve()
    assert "sk-wizard-test-key" not in profile_path.read_text(encoding="utf-8")
    raw = tomllib.loads(profile_path.read_text(encoding="utf-8"))
    assert raw["provider"]["model"] == "deepseek-chat"
    assert raw["deployment"]["launch"]["robot_launch"] == str(generated_launch.resolve())
    assert raw["deployment"]["bindings"]["navigation"]["map_file"] == str(imported_map)
    assert raw["robot_gateway"]["dry_run"] is True
    assert raw["hardware_safety_acceptance"]["profile_reviewed"] is False

    env_path = Path(result["runtime_env_path"])
    assert "FIRECLAW_PROVIDER_API_KEY=sk-wizard-test-key\n" in env_path.read_text(encoding="utf-8")

    # Re-entering the wizard detects saved configuration and validates on option 1.
    out2 = StringIO()
    reused = run_real_robot_wizard(
        runtime_root=runtime_root,
        out=out2,
        input_fn=lambda _prompt="": "1",
        secret_fn=lambda _prompt="": "",
        search_roots=(tmp_path / "wheeltec_robot",),
    )
    assert reused["reused"] is True
    assert reused["plan_ok"] is True
    assert len(plan_calls) == 2


def test_cli_setup_wizard_real_runs_in_tty_and_rejects_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO
    from types import SimpleNamespace
    from fireclaw_core.infra.user_setup import handle_setup
    from fireclaw_core.mission.mission_cli import build_parser, main

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    monkeypatch.setattr(
        "fireclaw_core.deployment.deployer.build_deployment_plan",
        lambda path: SimpleNamespace(fingerprint="def456", plugins=(1,)),
    )
    assert main(["setup", "--wizard-real", "--json"]) == 2

    class TtyStringIO(StringIO):
        def isatty(self) -> bool:
            return True

    answers = iter([
        "wheeltec-cli",  # Step 1: robot_id
        "1",             # Step 2: built-in robot_base.launch template
        "",              # Step 2: starter template (no launch found)
        "c",             # Step 3: continue offline
        "4", "0.45", "0.38", "0.35", "0.9",  # Step 4: custom chassis
        "",              # Step 4: skip map
        "n",             # Step 4: decline exploration mode
        "n",             # Step 4: skip formation
        "0",             # Step 5: skip AI
    ])
    out = TtyStringIO()
    args = build_parser().parse_args(["setup", "--wizard-real", "--runtime-root", str(tmp_path / "rt")])
    assert handle_setup(args, out=out, input_fn=lambda _p="": next(answers), stdin_is_tty=True) == 0
    toml_path = tmp_path / "rt" / "real" / "wheeltec-cli" / "fireclaw.real.toml"
    assert toml_path.is_file()
    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert raw["deployment"]["bindings"]["navigation"]["footprint"] == [
        [-0.225, -0.19], [-0.225, 0.19], [0.225, 0.19], [0.225, -0.19],
    ]
    assert raw["robot_gateway"]["dry_run"] is True


def test_render_robot_base_launch_uses_package_find_and_conditional_navigation_arg(tmp_path: Path) -> None:
    from fireclaw_core.infra.real_wizard import render_robot_base_launch
    from fireclaw_core.resources import load_setup_template

    assert "{{BASE_INCLUDE}}" in load_setup_template("real_robot_base")

    pkg = tmp_path / "wheeltec_robot" / "src" / "turn_on_wheeltec_robot"
    launch_dir = pkg / "launch"
    launch_dir.mkdir(parents=True)
    (pkg / "package.xml").write_text("<package><name>turn_on_wheeltec_robot</name></package>", encoding="utf-8")
    base_launch = launch_dir / "turn_on_wheeltec_robot.launch"
    base_launch.write_text('<launch><arg name="navigation" default="true"/></launch>', encoding="utf-8")
    lidar_launch = launch_dir / "wheeltec_lidar.launch"
    lidar_launch.write_text("<launch><node name=\"lidar\" pkg=\"lslidar\" type=\"lslidar\"/></launch>", encoding="utf-8")

    xml_text = render_robot_base_launch(base_launch=base_launch, lidar_launch=lidar_launch)
    assert "$(find turn_on_wheeltec_robot)/launch/turn_on_wheeltec_robot.launch" in xml_text
    assert '<arg name="navigation" value="false"/>' in xml_text
    assert "$(find turn_on_wheeltec_robot)/launch/wheeltec_lidar.launch" in xml_text
    assert xml_text.count('name="navigation"') == 1

    starter = render_robot_base_launch(base_launch=None, lidar_launch=None)
    assert "<launch>" in starter and "请根据实际小车底盘驱动" in starter


def test_discover_launch_candidates_skips_hidden_install_and_ranks_chassis_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fireclaw_core.infra.real_wizard import discover_launch_candidates

    # Reproduce the multi-workspace CMAKE_PREFIX_PATH on a real Wheeltec robot.
    autoware_launch = tmp_path / ".autoware" / "install" / "ff_waypoint_follower" / "share" / "ff" / "launch"
    carto_launch = tmp_path / "cartographer_noetic" / "install_isolated" / "share" / "carto" / "launch"
    arm_launch = tmp_path / "wheeltec_arm" / "src" / "wheeltec_arm_pick" / "launch"
    lidar_algo = tmp_path / "wheeltec_lidar" / "src" / "3D_SLAM" / "LIO-SAM-master" / "launch" / "include"
    robot_pkg = tmp_path / "wheeltec_robot" / "src" / "turn_on_wheeltec_robot" / "launch"
    for d in (autoware_launch, carto_launch, arm_launch, lidar_algo, robot_pkg):
        d.mkdir(parents=True)

    (autoware_launch / "ffwaypointfollower_robot.launch").write_text("<launch/>", encoding="utf-8")
    (carto_launch / "assets_writer_wheeltec_3d.launch").write_text("<launch/>", encoding="utf-8")
    (arm_launch / "base_serial.launch").write_text("<launch/>", encoding="utf-8")
    (lidar_algo / "module_robot_state_publisher.launch").write_text("<launch/>", encoding="utf-8")
    base = robot_pkg / "turn_on_wheeltec_robot.launch"
    lidar = robot_pkg / "wheeltec_lidar.launch"
    base.write_text("<launch/>", encoding="utf-8")
    lidar.write_text("<launch/>", encoding="utf-8")

    (tmp_path / "wheeltec_robot" / "devel").mkdir()
    (tmp_path / "wheeltec_arm" / "devel").mkdir()
    (tmp_path / "wheeltec_lidar" / "devel").mkdir()

    monkeypatch.setenv(
        "CMAKE_PREFIX_PATH",
        os.pathsep.join([
            str(tmp_path / ".autoware" / "install"),
            str(tmp_path / "cartographer_noetic" / "install_isolated"),
            str(tmp_path / "wheeltec_arm" / "devel"),
            str(tmp_path / "wheeltec_lidar" / "devel"),
            str(tmp_path / "wheeltec_robot" / "devel"),
            "/opt/ros/noetic",
        ]),
    )
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    ranked = discover_launch_candidates(limit=5)
    assert ranked[0] == base.resolve()
    assert ranked[1] == lidar.resolve()
    assert all(".autoware" not in str(p) for p in ranked)
    assert all("install_isolated" not in str(p) for p in ranked)


def test_discover_map_candidates_prioritizes_standard_maps_and_demotes_test_fixtures(
    tmp_path: Path,
) -> None:
    from fireclaw_core.infra.real_wizard import discover_map_candidates
    from fireclaw_core.infra.runtime_paths import resolve_fireclaw_assets_root

    assets = tmp_path / "fireclaw"
    std_maps = assets / "maps"
    ws_maps = tmp_path / "wheeltec_robot" / "src" / "turn_on_wheeltec_robot" / "map"
    test_maps = tmp_path / "wheeltec_robot" / "src" / "navigation-noetic-devel" / "map_server" / "test"
    for d in (std_maps, ws_maps, test_maps):
        d.mkdir(parents=True)

    std_map = std_maps / "site.yaml"
    ws_map = ws_maps / "map2.yaml"
    fixture_map = test_maps / "testmap.yaml"
    for target in (std_map, ws_map, fixture_map):
        target.write_text("image: map.pgm\nresolution: 0.05\n", encoding="utf-8")

    ranked = discover_map_candidates(
        search_roots=(tmp_path / "wheeltec_robot",),
        assets_root=assets,
    )
    assert ranked == [std_map.resolve(), ws_map.resolve(), fixture_map.resolve()]
    assert resolve_fireclaw_assets_root(home=tmp_path) == (tmp_path / "fireclaw").resolve()
    assert resolve_fireclaw_assets_root(runtime_root=tmp_path / "rt", home=tmp_path) == (
        tmp_path / "rt" / "workspace"
    ).resolve()


def test_real_wizard_allows_incremental_item_edits_and_refreshes_plugin_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO
    from types import SimpleNamespace
    from fireclaw_core.infra.real_draft import _default_extensions_path
    from fireclaw_core.infra.real_wizard import run_real_robot_wizard

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    ws = tmp_path / "wheeltec_robot" / "src" / "pkg"
    (ws / "launch").mkdir(parents=True)
    (ws / "map").mkdir(parents=True)
    (ws / "launch" / "turn_on_wheeltec_robot.launch").write_text("<launch/>", encoding="utf-8")
    (ws / "map" / "room1.yaml").write_text("image: room1.pgm\nresolution: 0.05\n", encoding="utf-8")
    (ws / "map" / "room1.pgm").write_bytes(b"P5\n1 1\n255\n\x00")

    monkeypatch.setattr(
        "fireclaw_core.deployment.deployer.build_deployment_plan",
        lambda path: SimpleNamespace(fingerprint="feedface1234", plugins=(1, 2)),
    )

    runtime_root = tmp_path / "rt"
    assets_root = tmp_path / "assets"

    # First run: configure launch & custom chassis, skip map and AI.
    first_answers = iter([
        "wheeltec-01",
        "1",            # built-in robot_base.launch
        "1",            # pick turn_on_wheeltec_robot.launch
        "",             # skip separate lidar launch
        "c",            # continue offline
        "4", "0.52", "0.42", "0.33", "0.85",  # custom chassis & velocities
        "",             # skip map
        "n",            # decline exploration mode
        "n",            # skip formation
        "0",            # skip AI
    ])
    first_result = run_real_robot_wizard(
        runtime_root=runtime_root,
        assets_root=assets_root,
        out=StringIO(),
        input_fn=lambda _p="": next(first_answers),
        secret_fn=lambda _p="": "",
        search_roots=(tmp_path / "wheeltec_robot",),
    )
    assert first_result["map_file"] is None
    assert first_result["provider_model"] == ""

    # Simulate an older broken /opt/fireclaw/extensions entry in TOML before incremental edit.
    profile_path = Path(first_result["profile_path"])
    profile_path.write_text(
        profile_path.read_text(encoding="utf-8").replace(_default_extensions_path(), "/opt/fireclaw/extensions"),
        encoding="utf-8",
    )

    # Re-enter wizard -> choose 2 (edit partial items) -> add map (4) + AI (6) -> save & check (0).
    edit_answers = iter([
        "2",            # edit specific items
        "4",            # pick map
        "1",            # select room1.yaml
        "y",            # copy into standard maps/
        "6",            # configure AI
        "1",            # DeepSeek
        "deepseek-chat",
        "n",            # skip live probe
        "0",            # save & run deployment check
    ])
    edit_out = StringIO()
    updated = run_real_robot_wizard(
        runtime_root=runtime_root,
        assets_root=assets_root,
        out=edit_out,
        input_fn=lambda _p="": next(edit_answers),
        secret_fn=lambda _p="": "sk-added-later",
        search_roots=(tmp_path / "wheeltec_robot",),
    )
    assert updated["updated_fields"] == ["ai_settings", "map_file"]
    assert updated["plan_ok"] is True
    assert updated["provider_model"] == "deepseek-chat"
    assert Path(updated["map_file"]) == (assets_root / "maps" / "room1.yaml").resolve()
    raw = tomllib.loads(profile_path.read_text(encoding="utf-8"))
    assert raw["deployment"]["bindings"]["navigation"]["max_linear_velocity"] == 0.33
    assert raw["deployment"]["bindings"]["navigation"]["footprint"] == [
        [-0.26, -0.21], [-0.26, 0.21], [0.26, 0.21], [0.26, -0.21],
    ]
    assert raw["plugins"]["paths"] == [_default_extensions_path()]
    assert "sk-added-later" in Path(updated["runtime_env_path"]).read_text(encoding="utf-8")


def test_default_extensions_path_detects_portable_bundle_sibling_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fireclaw_core.infra.real_draft import _default_extensions_path

    bundle = tmp_path / "fireclaw-0.1.0-tui-linux-aarch64"
    py_prefix = bundle / "python"
    ext_dir = bundle / "extensions"
    (py_prefix / "bin").mkdir(parents=True)
    (ext_dir / "navigation-move-base").mkdir(parents=True)
    (ext_dir / "ros1-hardware-safety").mkdir(parents=True)
    (ext_dir / "navigation-move-base" / "fireclaw.plugin.json").write_text("{}", encoding="utf-8")
    (ext_dir / "ros1-hardware-safety" / "fireclaw.plugin.json").write_text("{}", encoding="utf-8")
    fake_file = bundle / "other" / "a" / "b" / "real_draft.py"
    fake_file.parent.mkdir(parents=True)
    fake_file.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("fireclaw_core.infra.real_draft.__file__", str(fake_file))
    monkeypatch.setattr("sys.prefix", str(py_prefix))
    monkeypatch.setattr("sys.executable", str(py_prefix / "bin" / "python3"))
    monkeypatch.chdir(tmp_path)

    assert _default_extensions_path() == str(ext_dir.resolve())

    # If ~/fireclaw/extensions has exploration-explore-lite while bundle/extensions does not,
    # requesting exploration-explore-lite must select ~/fireclaw/extensions.
    home_ext = tmp_path / "fireclaw" / "extensions"
    for name in ("navigation-move-base", "ros1-hardware-safety", "exploration-explore-lite"):
        (home_ext / name).mkdir(parents=True)
        (home_ext / name / "fireclaw.plugin.json").write_text("{}", encoding="utf-8")
    assert _default_extensions_path(("exploration-explore-lite", "ros1-hardware-safety")) == str(home_ext.resolve())


def test_real_wizard_mapless_exploration_mode_selects_explore_lite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import StringIO
    from types import SimpleNamespace
    from fireclaw_core.infra.real_wizard import run_real_robot_wizard

    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError("offline")

    monkeypatch.setattr("xmlrpc.client.ServerProxy", disconnected)
    monkeypatch.setattr(
        "fireclaw_core.deployment.deployer.build_deployment_plan",
        lambda path: SimpleNamespace(fingerprint="expl0re123", plugins=(1, 2)),
    )
    ws = tmp_path / "wheeltec_robot" / "src" / "pkg"
    (ws / "launch").mkdir(parents=True)
    (ws / "launch" / "turn_on_wheeltec_robot.launch").write_text("<launch/>", encoding="utf-8")

    answers = iter([
        "wheeltec-exp",
        "1",            # built-in robot_base.launch
        "1",            # pick turn_on_wheeltec_robot.launch
        "",             # skip separate lidar launch
        "c",            # offline continue
        "1", "", "",    # chassis preset
        "",             # skip map
        "y",            # enable real-robot exploration mode
        "n",            # skip formation
        "0",            # skip AI
    ])
    assets_root = tmp_path / "fireclaw_assets"
    result = run_real_robot_wizard(
        runtime_root=tmp_path / "rt",
        assets_root=assets_root,
        out=StringIO(),
        input_fn=lambda _p="": next(answers),
        secret_fn=lambda _p="": "",
        search_roots=(tmp_path / "wheeltec_robot",),
    )
    assert result["include_exploration"] is True
    assert result["map_file"] is None
    assert result["plan_ok"] is True
    raw = tomllib.loads(Path(result["profile_path"]).read_text(encoding="utf-8"))
    assert "fireclaw.exploration.explore-lite" in raw["plugins"]["selected"]
    assert raw["plugins"]["config"]["fireclaw.exploration.explore-lite"]["real_exploration_enabled"] is False
    assert raw["plugins"]["config"]["fireclaw.exploration.explore-lite"]["output_dir"] == str(
        (assets_root / "maps").resolve()
    )
