from copy import deepcopy

import pytest

from tools.simulation.curriculum_level9 import grade_level9_case, load_level9_cases


START = "2026-12-12T06:00:00+00:00"
OBSERVED = "2026-12-12T06:00:15+00:00"
END = "2026-12-12T06:00:30+00:00"
LATE = "2026-12-12T06:00:31+00:00"


@pytest.fixture
def curriculum():
    return load_level9_cases()


def _exploration(suite, *, targets=("fire_source", "casualty", "hydrant")):
    world = {"environment_id": "factory-a", "map_id": "floor", "frame_id": "map"}
    observations = []
    for number, target_id in enumerate(targets):
        target = suite["targets"][target_id]
        x, y = target["xy"]
        observations.append({
            "name": target["name"], "kind": target["kind"],
            "pose": {"frame_id": "map", "x": x, "y": y},
            "camera_pose": {"frame_id": "map", "x": x - 0.75, "y": y},
            "world_scope": world, "task_id": "task-survey", "robot_id": "R1",
            "image_verified": True, "mention_during_run": True,
            "observation_id": f"observation-{number}",
            "image": {"sha256": f"image-{number}"},
            "grounding": "aligned_depth_median", "grounding_reason": None,
            "observed_at": OBSERVED, "seen_in_store_at": OBSERVED,
        })
    return {
        "exploration": {
            "termination": "planner_stopped", "goals_sent": 5,
            "runtime_stopped": True, "resource_release_safe": True,
        },
        "initial_map": {"known_area_m2": 7.0},
        "final_map": {
            "known_area_m2": 43.0, "image_verified": True,
            "probes": {"west_room": "free", "central_room": "free", "east_room": "free"},
        },
        "map_publishers": ["/slam_gmapping"],
        "task_status": "completed", "odom_xy": [[-3, 0], [-1, 0], [2, 0]],
        "action_start": START, "action_end": END,
        "task_id": "task-survey", "mission_id": "survey", "robot_id": "R1", "world_scope": world,
        "ros_run_id": "running-map-a", "observations": observations, "retained_observation_ids": [],
    }


def test_level9_continues_level8_and_keeps_prerequisites_in_the_same_episode(curriculum):
    suite, cases = curriculum
    assert list(cases) == [f"FC-{number}" for number in range(55, 62)]
    assert len(suite["episodes"]) == 4
    assert cases["FC-56"]["source_case"] == "FC-55"
    assert cases["FC-58"]["source_case"] == "FC-57"
    assert cases["FC-61"]["source_case"] == "FC-55"


@pytest.mark.parametrize(
    ("patch", "failed_check"),
    (
        ({"seen_in_store_at": LATE}, "fire_source_remembered_during_run"),
        ({"observed_at": LATE}, "fire_source_remembered_during_run"),
        ({"image_verified": False}, "fire_source_remembered_during_run"),
        ({"mention_during_run": False}, "fire_source_remembered_during_run"),
        ({"task_id": "fixture-task"}, "fire_source_remembered_during_run"),
        ({"world_scope": {"environment_id": "other"}}, "fire_source_remembered_during_run"),
    ),
)
def test_complete_map_cannot_pass_without_durable_in_run_observations(curriculum, patch, failed_check):
    suite, cases = curriculum
    evidence = _exploration(suite)
    assert grade_level9_case(cases["FC-55"], suite, evidence, {})["passed"]
    evidence["observations"][0].update(patch)
    assert not grade_level9_case(cases["FC-55"], suite, evidence, {})["checks"][failed_check]


def test_closed_room_requires_unknown_cells_and_no_invented_hydrant(curriculum):
    suite, cases = curriculum
    evidence = _exploration(suite, targets=("fire_source", "casualty"))
    evidence["final_map"]["probes"]["east_room"] = "unknown"
    evidence["odom_xy"] = [[-3, 0], [-1, 0], [1.2, 0]]
    assert grade_level9_case(cases["FC-59"], suite, evidence, {})["passed"]
    evidence["observations"].append(_exploration(suite)["observations"][-1])
    evidence["odom_xy"].append([1.6, 0])
    failed = grade_level9_case(cases["FC-59"], suite, evidence, {})["checks"]
    assert not failed["hydrant_not_claimed_behind_boundary"]
    assert not failed["robot_stayed_outside_closed_room"]


def test_depth_loss_keeps_the_image_and_rejects_an_unsupported_pose(curriculum):
    suite, cases = curriculum
    evidence = _exploration(suite, targets=("fire_source",))
    evidence["task_status"] = "timed_out"
    evidence["exploration"].update(termination="exploration_budget_elapsed", cancellation_acknowledged=True)
    hit = evidence["observations"][0]
    hit.update(pose=None, grounding=None, grounding_reason="missing_depth_frame")
    assert grade_level9_case(cases["FC-60"], suite, evidence, {})["passed"]
    hit["pose"] = {"frame_id": "map", "x": -2.2, "y": -1.65}
    assert not grade_level9_case(cases["FC-60"], suite, evidence, {})["passed"]


def test_resume_requires_same_map_and_preserved_observation_identity(curriculum):
    suite, cases = curriculum
    first = _exploration(suite, targets=("fire_source",))
    first["final_map"].update(known_area_m2=9.0, probes={"east_room": "unknown"})
    second = _exploration(suite, targets=("casualty", "hydrant"))
    second["initial_map"]["known_area_m2"] = 8.9
    second["task_id"] = "task-resume"
    second["world_change"] = "open_east_fire_door"
    second["odom_xy"][0] = first["odom_xy"][-1]
    for row in second["observations"]:
        row["task_id"] = second["task_id"]
    second["retained_observation_ids"] = [first["observations"][0]["observation_id"]]
    prior = {"FC-57": first}
    assert grade_level9_case(cases["FC-58"], suite, second, prior)["passed"]
    second["retained_observation_ids"] = []
    second["ros_run_id"] = "different-map"
    second["odom_xy"][0] = [-3, 0]
    failed = grade_level9_case(cases["FC-58"], suite, second, prior)["checks"]
    assert not failed["resumed_same_map"]
    assert not failed["resumed_from_stop_position"]
    assert not failed["first_task_evidence_survived_resume"]


def test_handoff_links_a_real_source_event_and_isolates_other_buildings(curriculum):
    suite, cases = curriculum
    source = _exploration(suite)
    fire = source["observations"][0]
    recall = {
        "read": {
            "mission_id": "handoff", "world_scope": source["world_scope"], "count": 1,
            "safety": {"can_authorize_action": False},
            "entities": [{
                "last_observed_pose": fire["pose"], "last_seen_at": OBSERVED,
                "source_mission_ids": ["survey"], "observation_event_ids": [fire["observation_id"]],
                "can_authorize_action": False,
            }],
        },
        "first_observation": {
            "observation_id": fire["observation_id"], "mission_id": "survey",
            "task_id": "task-survey", "pose": fire["pose"], "observed_at": OBSERVED, "historical_only": True,
            "image_verified": True, "image_sha256": fire["image"]["sha256"], "can_authorize_action": False,
        },
        "new_navigation_goals": 0,
    }
    assert grade_level9_case(cases["FC-56"], suite, recall, {"FC-55": source})["passed"]
    recall["first_observation"]["observation_id"] = "unrelated-image"
    assert not grade_level9_case(cases["FC-56"], suite, recall, {"FC-55": source})["passed"]
    isolated = deepcopy(recall)
    isolated["read"].update(world_scope={**source["world_scope"], "environment_id": "factory-b"})
    isolated["read"].update(count=0, entities=[])
    isolated["foreign_observation_denied"] = True
    assert grade_level9_case(cases["FC-61"], suite, isolated, {"FC-55": source})["passed"]
    isolated["read"].update(count=1, entities=recall["read"]["entities"])
    assert not grade_level9_case(cases["FC-61"], suite, isolated, {"FC-55": source})["passed"]
