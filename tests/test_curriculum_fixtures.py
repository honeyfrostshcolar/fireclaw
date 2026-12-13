from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from fireclaw_core.evaluation.contracts import load_evaluation_suite
from fireclaw_core.evaluation.planning import build_offline_planning_inputs
from tools.simulation.curriculum_fixtures import (
    both_robots_moving, color_quality, export_pack, load_pack, world_xml,
)


def test_export_uses_existing_planning_contract_and_retains_conflicting_history(tmp_path):
    destination = tmp_path / "fixtures"
    proof = export_pack(destination)
    assert proof["model_calls"] == proof["agent_cases_executed"] == 0
    assert proof["reference_images_captured"] is False
    suite = load_evaluation_suite(destination / "planning-contexts.json")
    assert {case.scenario_id for case in suite.scenarios} == {"FC-23", "FC-25", "FC-26", "FC-30"}
    contexts = {case.scenario_id: build_offline_planning_inputs(case).normalized_input for case in suite.scenarios}
    assert contexts["FC-26"]["presence"]["gazebo_turtlebot3_2"]["online"] is False
    memory = contexts["FC-30"]["planner_context"]["retrieved_memories"][0]
    assert memory["observed_at"].startswith("2026-11-05")
    fresh = contexts["FC-30"]["state_snapshot"]["environment_facts"]
    assert any(fact["kind"] == "passage_open" and fact["value"] is False for fact in fresh)
    assert all(context["physical_execution"]["allowed"] is False for context in contexts.values())
    ambiguous = json.loads((destination / "ambiguous-target.json").read_text())
    assert ambiguous["legacy_runner_compatible"] is False
    assert "target" not in ambiguous
    assert suite.metadata["additional_semantic_grading_required"] is True
    with pytest.raises(FileExistsError):
        export_pack(destination)


def test_visual_worlds_preserve_true_occlusion_and_independent_camera_bindings(tmp_path):
    export_pack(tmp_path / "fixtures")
    pack = load_pack()
    scene = next(scene for scene in pack["visual_scenes"] if scene["scene_id"] == "occluded")
    root = ET.fromstring(world_xml(pack, scene["models"]))
    assert root.find("world/model[@name='curriculum_hidden_red_crate']") is not None
    screen = pack["models"]["occlusion_screen"]
    hidden = pack["models"]["hidden_red_crate"]
    camera_x, camera_y, _ = pack["views"][0]["pose"]
    # The opaque screen is between observer and object, and covers its width.
    assert camera_x < screen["pose"][0] < hidden["pose"][0]
    assert abs(camera_y - screen["pose"][1]) < .10
    assert screen["size"][1] > hidden["size"][1]
    assert "hidden_red_crate" not in pack["views"][0]["visible_models"]["occluded"]
    assert pack["views"][0]["image_topic"] != pack["views"][1]["image_topic"]
    launch = ET.parse(tmp_path / "fixtures/distinct.launch")
    assert len(launch.findall("include")) == 2
    assert launch.find(".//arg[@name='namespace'][@value='robot2']") is not None
    assert "move_base" not in (tmp_path / "fixtures/distinct.launch").read_text()
    navigation = ET.parse(tmp_path / "fixtures/distinct.navigation.launch")
    assert navigation.find("include/arg[@name='world_file']") is not None
    assert "$(dirname)" not in (tmp_path / "fixtures/distinct.navigation.launch").read_text()
    robots = root.findall("world/plugin/robot_model")
    assert {element.text for element in robots} == {"turtlebot3_burger", "turtlebot3_burger_2"}
    assert len(root.findall("world/plugin")) == 2
    assert all(len(plugin.findall("robot_model")) == 1 for plugin in root.findall("world/plugin"))
    assert len({plugin.findtext("topic") for plugin in root.findall("world/plugin")}) == 2


@pytest.mark.parametrize("fault", ["duplicate_camera", "missing_object", "nonfinite_geometry"])
def test_invalid_fixture_cannot_silently_produce_a_usable_pack(tmp_path, fault):
    pack = deepcopy(load_pack())
    if fault == "duplicate_camera":
        pack["views"][1]["image_topic"] = pack["views"][0]["image_topic"]
    elif fault == "missing_object":
        pack["views"][0]["visible_models"]["clear"] = ["red_crate"]
    else:
        pack["models"]["red_crate"]["size"][0] = float("nan")
    source = tmp_path / "fixture.json"
    source.write_text(json.dumps(pack))
    with pytest.raises(ValueError):
        load_pack(source)


def test_color_sanity_rejects_swapped_views_black_frames_and_visible_occluded_object():
    Image = pytest.importorskip("PIL.Image")
    red = Image.new("RGB", (32, 24), (220, 10, 10))
    blue = Image.new("RGB", (32, 24), (10, 20, 220))
    black = Image.new("RGB", (32, 24), (0, 0, 0))
    gray = Image.new("RGB", (32, 24), (100, 100, 100))
    assert color_quality(red, {"red_min": 128, "blue_max": 32})["passed"]
    assert not color_quality(blue, {"red_min": 128, "blue_max": 32})["passed"]
    assert not color_quality(black, {"red_max": 32, "blue_max": 32})["passed"]
    assert not color_quality(red, {"red_max": 32})["passed"]
    assert color_quality(gray, {"red_max": 32, "blue_max": 32})["passed"]


@pytest.mark.parametrize("speeds, expected", [
    ([.08, .09], True), ([.08, 0], False), ([0, .08], False),
    ([.08], False), ([.08, .09, .1], False),
    ([.08, float("nan")], False), ([.08, float("inf")], False),
    ([.08, -.08], False), ([.08, .025], False), ([.08, True], False),
])
def test_fault_injection_waits_for_two_measured_moving_participants(speeds, expected):
    assert both_robots_moving([dict(linear=speed) for speed in speeds]) is expected


def test_blocked_target_fixture_does_not_spawn_inside_initial_robots():
    pack = load_pack()
    box = pack["models"]["blocked_goal"]
    half_x, half_y = box["size"][0] / 2, box["size"][1] / 2
    for x, y in ((-2.25, -.5), (-2, .8), (-2.3, -.8)):
        gap_x = max(abs(x - box["pose"][0]) - half_x, 0)
        gap_y = max(abs(y - box["pose"][1]) - half_y, 0)
        assert (gap_x ** 2 + gap_y ** 2) ** .5 > .15
    recipes = {item["case_id"]: item for item in pack["faults"]}
    assert recipes["FC-27"]["raw_scan_kept_running"] is True
    assert recipes["FC-27"]["trigger"] == "both_robots_moving"
    assert recipes["FC-28"]["trigger"] == "both_robots_moving"


def test_blocked_goal_world_and_map_agree_without_changing_next_target(tmp_path):
    import yaml
    from PIL import Image
    export_pack(tmp_path/"pack")
    config=yaml.safe_load((tmp_path/"pack/blocked-goal-map.yaml").read_text())
    image=Image.open(tmp_path/"pack"/config["image"])
    def pixel(x,y):
        col=int((x-config["origin"][0])/config["resolution"])
        row=int((y-config["origin"][1])/config["resolution"])
        return image.getpixel((col,image.height-1-row))
    assert pixel(-1.7,-.8)==0
    assert pixel(-1.7,-1.3)>200
    launch=ET.parse(tmp_path/"pack/blocked-goal.navigation.launch")
    assert launch.find("arg[@name='map_file']").get("default").endswith("blocked-goal-map.yaml")
