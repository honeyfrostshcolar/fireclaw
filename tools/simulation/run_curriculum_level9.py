"""Run the Level 9 exploration and embodied memory trials in ROS1 Gazebo."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from math import hypot
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

from PIL import Image
import yaml

from curriculum_level9 import CASES_PATH, ROOT, grade_level9_case, load_level9_cases

PLUGIN = ROOT / "extensions/exploration-explore-lite"
ROBOT_VISION_MODEL = "gazebo-fixture-vision"
EAST_FIRE_DOOR = "closed_east_fire_door"


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _load_smoke_harness():
    spec = spec_from_file_location("exploration_gazebo_smoke", PLUGIN / "validation/run_gazebo_smoke.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _world_file(world, directory):
    base = PLUGIN / "worlds/exploration_rooms.world"
    if world == "open_rooms":
        return base
    if world != "closed_east_door":
        raise ValueError(f"Unknown Level 9 world: {world}")
    document = ET.parse(base)
    model = ET.SubElement(document.find("world"), "model", name=EAST_FIRE_DOOR)
    ET.SubElement(model, "static").text = "true"
    ET.SubElement(model, "pose").text = "1.65 0.6 0.5 0 0 0"
    link = ET.SubElement(model, "link", name="door")
    for tag in ("collision", "visual"):
        door = ET.SubElement(link, tag, name=tag)
        ET.SubElement(door, "geometry").append(ET.fromstring("<box><size>0.12 1.36 1</size></box>"))
    filename = directory / "closed_east_door.world"
    document.write(filename, encoding="utf-8", xml_declaration=True)
    return filename


def _open_east_door():
    import rospy
    from gazebo_msgs.srv import DeleteModel, GetWorldProperties

    rospy.wait_for_service("/gazebo/delete_model", timeout=5)
    result = rospy.ServiceProxy("/gazebo/delete_model", DeleteModel)(EAST_FIRE_DOOR)
    if not result.success:
        raise RuntimeError(result.status_message)
    world = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)()
    if not world.success or EAST_FIRE_DOOR in world.model_names:
        raise RuntimeError("East fire door removal was not observed")
    return "open_east_fire_door"


def _verify_image(archive, descriptor):
    relative, digest = descriptor.get("relative_path"), descriptor.get("sha256")
    if not isinstance(relative, str) or Path(relative).name != relative:
        return False
    path = archive / relative
    return path.is_file() and sha256(path.read_bytes()).hexdigest() == digest


def _map_snapshot(files, probes):
    if not files:
        return {"known_area_m2": 0.0, "probes": {}, "image_verified": False}
    path = Path(files["pgm"])
    metadata = yaml.safe_load(Path(files["yaml"]).read_text(encoding="utf-8"))
    resolution = metadata["resolution"]
    origin_x, origin_y, _ = metadata["origin"]
    with Image.open(path) as image:
        sampled = {}
        for name, (x, y) in probes.items():
            column = int((x - origin_x) // resolution)
            row = image.height - 1 - int((y - origin_y) // resolution)
            pixel = image.getpixel((column, row)) if 0 <= column < image.width and 0 <= row < image.height else 205
            sampled[name] = {254: "free", 0: "occupied", 205: "unknown"}.get(pixel, "unknown")
        histogram = image.histogram()
    return {
        "known_area_m2": round((histogram[0] + histogram[254]) * resolution ** 2, 3),
        "probes": sampled,
        "image_verified": Path(files["yaml"]).parent / metadata["image"] == path,
        "pgm_sha256": sha256(path.read_bytes()).hexdigest(),
        "map_files": files,
    }


def _action_bounds(trace):
    events = [
        event for event in trace["events"] if event["payload"].get("action_type") == "explore_unknown_area"
    ]
    start = next((event["timestamp"] for event in events if event["type"] == "action.started"), None)
    end = next((event["timestamp"] for event in reversed(events) if event["type"] in {
        "action.succeeded", "action.failed", "action.cancelled", "action.timed_out", "action.lost",
    }), None)
    return start, end


def _collect_observations(events, archive, task_id, action_start, action_end, seen_in_store):
    # Inspect both the durable observation and the extracted entity mention.
    mentions = {
        (event.payload.get("observation_event_id"), event.payload.get("name"), event.payload.get("entity_kind"))
        for event in events
        if event.event_type == "entity_mention" and event.subtask_id == task_id
        and action_start and action_end and event.event_id in seen_in_store
        and action_start <= seen_in_store[event.event_id] <= action_end
    }
    rows = []
    for event in events:
        if event.event_type != "observation" or event.subtask_id != task_id or event.source_type != "rgb_vlm_scene":
            continue
        image = event.payload.get("image") or {}
        verified = _verify_image(archive, image)
        for entity in event.payload["entities"]:
            name, kind = entity["name"], entity["entity_kind"]
            attrs = entity["attributes"]
            rows.append({
                "name": name, "kind": kind,
                "pose": entity.get("pose"), "camera_pose": event.payload.get("camera_pose"),
                "image_verified": verified, "image": image,
                "grounding": attrs.get("grounding"), "grounding_reason": attrs.get("grounding_reason"),
                "mention_during_run": (event.event_id, name, kind) in mentions,
                "observation_id": event.event_id, "task_id": event.subtask_id, "robot_id": event.robot_id,
                "observed_at": event.observed_at, "seen_in_store_at": seen_in_store.get(event.event_id),
                "world_scope": event.world_scope.to_dict() if event.world_scope else None,
            })
    return rows


def _run_explore(case, suite, gateway, harness, output, mission_id, odom_xy):
    import rosgraph
    import rospy
    from nav_msgs.msg import OccupancyGrid

    live = rospy.wait_for_message("/map", OccupancyGrid, timeout=5)
    known = len(live.data) - live.data.count(-1)
    publishers, _, _ = rosgraph.Master(rospy.get_name()).getSystemState()
    map_publishers = sorted(node for topic, nodes in publishers if topic == "/map" for node in nodes)
    odom_xy.clear()
    seen_in_store = {}

    def witness_persisted_memory(task_id):
        events = gateway.embodied_memory.list_events(
            mission_id=mission_id, event_types=frozenset({"observation", "entity_mention"}),
        )
        now = datetime.now(timezone.utc).isoformat()
        for event in events:
            if event.subtask_id == task_id:
                seen_in_store.setdefault(event.event_id, now)

    trace, runtime = harness.execute_exploration(
        gateway,
        command=case["command"], mission_id=mission_id, phase_id=case["case_id"],
        duration=case["duration_seconds"], cancel_after=case.get("cancel_after_seconds"),
        observe=witness_persisted_memory,
    )
    action_start, action_end = _action_bounds(trace)
    events = gateway.embodied_memory.list_events(mission_id=mission_id)
    retained = []
    prior_target_id = case["assertions"].get("prior_target_retained")
    if prior_target_id:
        target = suite["targets"][prior_target_id]
        found = gateway.entity_memory_tools.execute(
            "query_firefighting_entities",
            {"name": target["name"], "entity_kind": target["kind"], "include_stale": True},
            mission_id=mission_id,
        )
        retained = sorted({
            observation_id for entity in found["entities"] for observation_id in entity["observation_event_ids"]
        })
    _write_json(output / case["case_id"] / "task-trace.json", trace)
    return {
        "mission_id": mission_id, "task_id": trace["task_id"], "task_status": trace["status"],
        "robot_id": harness.ROBOT, "world_scope": gateway.config.world_scope.to_dict(),
        "ros_run_id": rospy.get_param("/run_id"),
        "action_start": action_start, "action_end": action_end,
        "map_publishers": map_publishers, "initial_map": {"known_area_m2": known * live.info.resolution ** 2},
        "final_map": _map_snapshot(runtime.get("map_files"), suite["map_probes"]),
        "exploration": runtime, "odom_xy": list(odom_xy),
        "observations": _collect_observations(
            events, output / "images", trace["task_id"], action_start, action_end, seen_in_store,
        ),
        "retained_observation_ids": retained,
    }


def _first_grounded_observation(facade, access, result, target, archive, source):
    snapshot = result["snapshot_id"]
    observation_ids = set()
    for entity in result["entities"]:
        read = facade.read_world_evidence(
            access, snapshot_id=snapshot, entity_id=entity["entity_id"], field="/observation_event_ids",
        )
        if not read["field_coverage"]["complete"]:
            raise ValueError("Fire source evidence list exceeded the trial read budget")
        observation_ids.update(json.loads(read["text"]))

    found = []
    for observation_id in sorted(observation_ids):
        read = facade.read_world_evidence(access, snapshot_id=snapshot, event_id=observation_id, max_chars=24_000)
        if not read["record_complete"]:
            raise ValueError("Observation exceeded the trial read budget")
        event = json.loads(read["text"])
        content = event["content"]
        observed_at = content["_embodied"]["observed_at"]
        if (
            event["subtask_id"] != source["task_id"]
            or event["mission_id"] != source["mission_id"]
            or not source["action_start"] <= observed_at <= source["action_end"]
        ):
            continue
        for entity in content.get("entities", ()):
            if (entity["name"] == target["name"] and entity["entity_kind"] == target["kind"]
                    and entity.get("pose") and entity["attributes"].get("grounding") == "aligned_depth_median"):
                image = content["image"]
                found.append({
                    "observation_id": observation_id, "mission_id": event["mission_id"],
                    "task_id": event["subtask_id"], "observed_at": observed_at, "pose": entity["pose"],
                    "image_sha256": image["sha256"], "image_path": image["relative_path"],
                    "image_verified": _verify_image(archive, image),
                    "historical_only": read["historical_only"],
                    "can_authorize_action": read["safety"]["can_authorize_action"],
                })
    return min(found, key=lambda item: item["observed_at"], default=None)


def _run_recall(case, suite, output, prior, goal_count):
    from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
    from fireclaw_core.memory.entity_memory import EntityMemoryService
    from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
    from fireclaw_core.memory.world_scope import WorldMemoryScope

    source = prior[case["source_case"]]
    rule = case["assertions"]
    target = suite["targets"][rule["target"]]
    scope = (
        WorldMemoryScope.from_dict(source["world_scope"]) if rule["expected_recall"]
        else WorldMemoryScope("other_factory", "other-floor-plan", "0", "map", "simulation")
    )
    store = EmbodiedMemoryStore(output / "embodied.jsonl", world_scope=scope)
    producer = EmbodiedMemoryProducer(store, producer_type="entity_resolver", producer_id="level9-recall")
    entities = EntityMemoryService(store=store, resolver_producer=producer, runtime_mode="simulation")
    facade = MissionMemoryFacade(store=store, entity_memory=entities, runtime_mode="simulation")
    access = MemoryAccessContext(
        mission_id=f"level9-read-{case['case_id']}", runtime_mode="simulation",
        requester_id="level9-handoff", scopes=frozenset({"state.read"}),
    )
    previous_goals = len(goal_count)
    result = facade.query_world_entities(
        access, name=target["name"], entity_kind=target["kind"], limit=50, max_chars=64_000,
    )
    first = None
    denied = False
    if rule["expected_recall"]:
        first = _first_grounded_observation(facade, access, result, target, output / "images", source)
    else:
        foreign_id = next((
            row["observation_id"] for row in source["observations"]
            if row["name"] == target["name"] and row["pose"] and row["image_verified"]
        ), None)
        if foreign_id:
            try:
                facade.read_world_evidence(access, snapshot_id=result["snapshot_id"], event_id=foreign_id)
            except ValueError as exc:
                if str(exc) != "Evidence is unavailable in this authorized snapshot.":
                    raise
                denied = True
    return {
        "read": result, "new_navigation_goals": len(goal_count) - previous_goals,
        "first_observation": first, "foreign_observation_denied": denied,
    }


def _run_episode(directory, suite, cases, seed):
    import rospy
    from move_base_msgs.msg import MoveBaseActionGoal
    from nav_msgs.msg import Odometry
    from fireclaw_core.memory.world_scope import WorldMemoryScope

    harness = _load_smoke_harness()
    episode_id = cases[0]["episode"]
    episode = suite["episodes"][episode_id]
    world_file = _world_file(episode["world"], directory.parent)
    mission_id = f"level9-{episode_id}"
    scope = WorldMemoryScope(episode_id, "level9-floor", f"seed-{seed}", "map", "simulation")
    vision = {"depth_topic": "/level9/unavailable_depth"} if episode["depth"] == "unavailable" else {}
    prior = {}
    goals = []
    odom_xy = []

    def on_odom(message):
        point = message.pose.pose.position
        if not odom_xy or hypot(point.x - odom_xy[-1][0], point.y - odom_xy[-1][1]) >= 0.035:
            odom_xy.append([point.x, point.y])

    with harness.launch_gazebo(directory, world_file=world_file, seed=seed):
        with harness.exploration_gateway(directory, scope=scope, vision_options=vision,
                                         depth_dropout=episode["depth"] == "unavailable") as gateway:
            odom = rospy.Subscriber("/odom", Odometry, on_odom, queue_size=1)
            motion = rospy.Subscriber("/move_base/goal", MoveBaseActionGoal, lambda msg: goals.append(msg.goal_id.id))
            try:
                for case in cases:
                    if case["operation"] == "explore":
                        world_change = _open_east_door() if case.get("world_change") == "open_east_fire_door" else None
                        evidence = _run_explore(case, suite, gateway, harness, directory, mission_id, odom_xy)
                        if world_change:
                            evidence["world_change"] = world_change
                    else:
                        evidence = _run_recall(case, suite, directory, prior, goals)
                    case_id = case["case_id"]
                    result = grade_level9_case(case, suite, evidence, prior)
                    prior[case_id] = evidence
                    _write_json(directory / case_id / "evidence.json", evidence)
                    _write_json(directory / case_id / "summary.json", {
                        "case_id": case_id, "command": case["command"], "seed": seed,
                        "model": ROBOT_VISION_MODEL, **result,
                    })
            finally:
                odom.unregister()
                motion.unregister()


def main():
    suite, by_id = load_level9_cases()
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all", action="store_true")
    selection.add_argument("--case", nargs="+", choices=by_id)
    parser.add_argument("--mode", choices=("simulation-smoke",), default="simulation-smoke")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--episode-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    selected = set(by_id) if args.all else set(args.case)
    output = args.output_dir.resolve()
    if args.episode_worker:
        _run_episode(output, suite, [case for key, case in by_id.items() if key in selected], args.seed)
        return 0
    output.mkdir(parents=True)
    required = selected | {by_id[key]["source_case"] for key in selected if "source_case" in by_id[key]}
    records = {}
    for episode in suite["episodes"]:
        ids = [key for key, case in by_id.items() if key in required and case["episode"] == episode]
        if not ids:
            continue
        directory = output / episode
        with (output / f"{episode}.worker.log").open("w", encoding="utf-8") as log:
            worker = subprocess.run([
                sys.executable, str(Path(__file__).resolve()), "--episode-worker", "--case", *ids,
                "--output-dir", str(directory), "--seed", str(args.seed),
            ], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
        for key in ids:
            if key not in selected:
                continue
            path = directory / key / "summary.json"
            records[key] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {
                "case_id": key, "command": by_id[key]["command"], "passed": False,
                "failure_category": "episode_harness", "worker_exit_code": worker.returncode,
            }
            print(key, "PASS" if records[key]["passed"] else "FAIL", flush=True)
    passed = sum(record["passed"] for record in records.values())
    versions = (
        CASES_PATH, Path(__file__), Path(__file__).with_name("curriculum_level9.py"),
        PLUGIN / "validation/run_gazebo_smoke.py",
    )
    _write_json(output / "batch-summary.json", {
        "suite_id": suite["suite_id"], "suite_version": suite["suite_version"],
        "mode": args.mode, "seed": args.seed, "passed": passed, "total": len(selected),
        "input_sha256": {
            str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in versions
        },
        "cases": [records[key] for key in by_id if key in records],
    })
    return 0 if passed == len(selected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
