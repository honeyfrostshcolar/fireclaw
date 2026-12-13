"""Procedural multi-world, multi-prop, and RGB-D Gazebo assets for Level 7."""

from __future__ import annotations

import argparse
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from fireclaw_core.memory.entity_memory import ENTITY_KINDS
from fireclaw_core.memory.semantic_zone_graph import SemanticZoneGraph
from fireclaw_core.memory.world_scope import WorldMemoryScope

LEVEL7_FIXTURES = ROOT / "tests/fixtures/embodied_eval/firefighting/fixtures_level7.json"
LEVEL7_CASES = ROOT / "tests/fixtures/embodied_eval/firefighting/level7_cases.json"
BASE_WORLD = ROOT / "extensions/navigation-move-base/worlds/fireclaw_acceptance.world"
RGBD_LAUNCH = ROOT / "extensions/navigation-move-base/launch/fireclaw_rgbd_two_robot_world.launch"
BASE_MAP_YAML = ROOT / "robots/turtlebot3_burger/ros_ws/src/turtlebot3/turtlebot3_navigation/maps/map.yaml"


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _vector(value: Any, length: int, *, positive: bool = False) -> tuple[float, ...]:
    if (
        not isinstance(value, list)
        or len(value) != length
        or any(not _is_finite_number(item) or (positive and float(item) <= 0.0) for item in value)
    ):
        raise ValueError("invalid_level7_vector")
    return tuple(float(item) for item in value)


def _world_scope_for(world: Mapping[str, Any]) -> WorldMemoryScope:
    return WorldMemoryScope(
        environment_id=str(world["environment_id"]),
        map_id=str(world["map_id"]),
        map_revision=str(world["map_revision"]),
        frame_id=str(world["frame_id"]),
        access_group=str(world["access_group"]),
    )


def load_level7_pack(path: Path = LEVEL7_FIXTURES) -> dict[str, Any]:
    pack = json.loads(Path(path).read_text(encoding="utf-8"))
    if pack.get("fixture_version") != "0.1.0" or pack.get("split") != "development":
        raise ValueError("unsupported_level7_fixture_pack")
    models = pack.get("models") or {}
    if not models:
        raise ValueError("missing_level7_models")
    for name, spec in models.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", str(name)):
            raise ValueError(f"invalid_level7_model_name:{name}")
        shape = spec.get("shape")
        if shape not in {"box", "cylinder"}:
            raise ValueError(f"unsupported_level7_shape:{name}")
        _vector(spec.get("size"), 3 if shape == "box" else 2, positive=True)
        _vector(spec.get("pose"), 3)
        rgba = _vector(spec.get("rgba"), 4)
        if any(not 0.0 <= channel <= 1.0 for channel in rgba):
            raise ValueError(f"invalid_level7_color:{name}")
        if spec.get("entity_kind") and spec.get("entity_kind") not in ENTITY_KINDS:
            raise ValueError(f"invalid_level7_entity_kind:{name}:{spec.get('entity_kind')}")

    worlds = pack.get("worlds") or {}
    if not worlds:
        raise ValueError("missing_level7_worlds")
    for world_id, world in worlds.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", str(world_id)):
            raise ValueError(f"invalid_level7_world_id:{world_id}")
        if world.get("kind") not in {"turtlebot3_world", "procedural_rooms"}:
            raise ValueError(f"unsupported_level7_world_kind:{world_id}")
        for key in ("environment_id", "map_id", "map_revision", "frame_id", "access_group"):
            val = str(world.get(key) or "").strip()
            if not val:
                raise ValueError(f"missing_world_scope_field:{world_id}:{key}")
        poses = world.get("initial_robot_poses") or {}
        if set(poses) != {"gazebo_turtlebot3", "gazebo_turtlebot3_2"}:
            raise ValueError(f"missing_robot_initial_poses:{world_id}")
        for rpose in poses.values():
            _vector(rpose, 3)
        default_models = world.get("default_models") or {}
        if set(default_models) - set(models):
            raise ValueError(f"unknown_world_model:{world_id}")
        for mpose in default_models.values():
            _vector(mpose, 3)
        if world.get("kind") == "procedural_rooms" and not world.get("walls"):
            raise ValueError(f"missing_procedural_walls:{world_id}")
        for wall in world.get("walls") or ():
            for k in ("cx", "cy", "sx", "sy"):
                if not _is_finite_number(wall.get(k)):
                    raise ValueError(f"invalid_wall_geometry:{world_id}")
            if float(wall["sx"]) <= 0.0 or float(wall["sy"]) <= 0.0:
                raise ValueError(f"nonpositive_wall_size:{world_id}")
        if world.get("semantic_zones") is not None:
            SemanticZoneGraph.from_mapping(
                world["semantic_zones"],
                world_scope=_world_scope_for(world),
            )

    views = pack.get("rgbd_views") or []
    if not views:
        raise ValueError("missing_level7_rgbd_views")
    view_ids: set[str] = set()
    for view in views:
        vid = str(view.get("view_id") or "")
        if vid in view_ids or not re.fullmatch(r"[a-z][a-z0-9_]*", vid):
            raise ValueError(f"invalid_or_duplicate_view_id:{vid}")
        view_ids.add(vid)
        if view.get("world_id") not in worlds:
            raise ValueError(f"unknown_view_world:{vid}")
        if view.get("target_model") not in models:
            raise ValueError(f"unknown_view_target:{vid}")
        if view.get("occluder_model") and view["occluder_model"] not in models:
            raise ValueError(f"unknown_view_occluder:{vid}")
        _vector(view.get("pose"), 3)
        for topic_key in ("image_topic", "depth_topic", "camera_info_topic", "frame_id"):
            if not str(view.get(topic_key) or "").strip():
                raise ValueError(f"missing_view_topic_field:{vid}:{topic_key}")
    return pack


def load_level7_cases(
    cases_path: Path = LEVEL7_CASES,
    fixtures_path: Path = LEVEL7_FIXTURES,
) -> dict[str, Any]:
    pack = load_level7_pack(fixtures_path)
    suite = json.loads(Path(cases_path).read_text(encoding="utf-8"))
    if not suite.get("cases"):
        raise ValueError("missing_level7_cases")
    seen_ids: set[str] = set()
    for case in suite["cases"]:
        cid = str(case.get("case_id") or "")
        if not re.fullmatch(r"FC-\d{2}", cid) or cid in seen_ids:
            raise ValueError(f"invalid_or_duplicate_case_id:{cid}")
        seen_ids.add(cid)
        if case.get("world_id") not in pack["worlds"]:
            raise ValueError(f"unknown_case_world:{cid}")
        if not case.get("phases"):
            raise ValueError(f"missing_case_phases:{cid}")
        for phase in case["phases"]:
            for model_key in (
                "observe_model",
                "expect_missing_model",
                "target_model",
                "mark_stale_target",
                "anchor_model",
            ):
                val = phase.get(model_key)
                if val and val not in pack["models"]:
                    raise ValueError(f"unknown_phase_model:{cid}:{val}")
            for mut in phase.get("gazebo_mutations") or ():
                mname = mut.get("model")
                if mname and mname not in pack["models"]:
                    raise ValueError(f"unknown_mutation_model:{cid}:{mname}")
            for sub in phase.get("subphases") or ():
                for model_key in (
                    "observe_model",
                    "expect_missing_model",
                    "target_model",
                    "mark_stale_target",
                    "anchor_model",
                ):
                    val = sub.get(model_key)
                    if val and val not in pack["models"]:
                        raise ValueError(f"unknown_subphase_model:{cid}:{val}")
    return suite


def prop_model_element(name: str, spec: Mapping[str, Any], pose_xyz: tuple[float, float, float] | list[float]) -> ET.Element:
    model = ET.Element("model", name="level7_" + name)
    ET.SubElement(model, "static").text = "true"
    px, py, pz = (float(pose_xyz[0]), float(pose_xyz[1]), float(pose_xyz[2]))
    ET.SubElement(model, "pose").text = f"{px} {py} {pz} 0 0 0"
    link = ET.SubElement(model, "link", name="body")
    for tag in ("collision", "visual"):
        element = ET.SubElement(link, tag, name=tag)
        geometry = ET.SubElement(element, "geometry")
        shape = ET.SubElement(geometry, str(spec["shape"]))
        if spec["shape"] == "box":
            ET.SubElement(shape, "size").text = " ".join(str(float(x)) for x in spec["size"])
        else:
            ET.SubElement(shape, "radius").text = str(float(spec["size"][0]))
            ET.SubElement(shape, "length").text = str(float(spec["size"][1]))
        if tag == "visual":
            material = ET.SubElement(element, "material")
            rgba = " ".join(str(float(c)) for c in spec["rgba"])
            for channel in ("ambient", "diffuse"):
                ET.SubElement(material, channel).text = rgba
    return model


def wall_model_element(wall: Mapping[str, Any], height_m: float = 0.65) -> ET.Element:
    model = ET.Element("model", name="wall_" + str(wall["name"]))
    ET.SubElement(model, "static").text = "true"
    cx, cy = float(wall["cx"]), float(wall["cy"])
    sx, sy = float(wall["sx"]), float(wall["sy"])
    ET.SubElement(model, "pose").text = f"{cx} {cy} {height_m / 2.0} 0 0 0"
    link = ET.SubElement(model, "link", name="body")
    for tag in ("collision", "visual"):
        element = ET.SubElement(link, tag, name=tag)
        box = ET.SubElement(ET.SubElement(element, "geometry"), "box")
        ET.SubElement(box, "size").text = f"{sx} {sy} {height_m}"
        if tag == "visual":
            material = ET.SubElement(element, "material")
            for channel in ("ambient", "diffuse"):
                ET.SubElement(material, channel).text = "0.72 0.72 0.75 1.0"
    return model


def prop_sdf_xml(name: str, spec: Mapping[str, Any], pose_xyz: list[float] | tuple[float, float, float]) -> str:
    sdf = ET.Element("sdf", version="1.6")
    sdf.append(prop_model_element(name, spec, pose_xyz))
    return ET.tostring(sdf, encoding="unicode") + "\n"


def world_xml_for(
    pack: Mapping[str, Any],
    world_id: str,
    *,
    extra_models: Mapping[str, list[float]] | None = None,
) -> str:
    world_spec = pack["worlds"][world_id]
    base_root = ET.parse(BASE_WORLD).getroot()
    world_el = base_root.find("world")
    if world_el is None:
        raise ValueError("invalid_base_world")

    if world_spec["kind"] != "turtlebot3_world":
        for inc in list(world_el.findall("include")):
            uri = inc.findtext("uri") or ""
            if "turtlebot3_world" in uri:
                world_el.remove(inc)

    # Ensure both TurtleBot3 Burger robots have dedicated contact monitor topics.
    plugin1 = world_el.find("plugin[@name='fireclaw_gazebo_contact_monitor']")
    if plugin1 is not None:
        plugin2 = deepcopy(plugin1)
        plugin2.set("name", "fireclaw_gazebo_contact_monitor_robot2")
        plugin2.find("robot_model").text = "turtlebot3_burger_2"
        plugin2.find("topic").text = "/fireclaw/acceptance/robot2/contacts"
        world_el.append(plugin2)

    for wall in world_spec.get("walls") or ():
        world_el.append(wall_model_element(wall))

    merged_models = dict(world_spec.get("default_models") or {})
    if extra_models:
        merged_models.update({k: list(v) for k, v in extra_models.items()})
    for model_name, pose_xyz in merged_models.items():
        world_el.append(prop_model_element(model_name, pack["models"][model_name], pose_xyz))

    return ET.tostring(base_root, encoding="unicode") + "\n"


def write_procedural_map(
    walls: list[Mapping[str, Any]],
    output_dir: Path,
    stem: str,
    *,
    resolution: float = 0.05,
    width_px: int = 384,
    height_px: int = 384,
) -> tuple[Path, Path]:
    from PIL import Image, ImageDraw
    import yaml

    origin_x = -(width_px * resolution) / 2.0
    origin_y = -(height_px * resolution) / 2.0
    image = Image.new("L", (width_px, height_px), color=254)
    draw = ImageDraw.Draw(image)
    for wall in walls:
        cx, cy = float(wall["cx"]), float(wall["cy"])
        sx, sy = float(wall["sx"]), float(wall["sy"])
        x0, x1 = cx - sx / 2.0, cx + sx / 2.0
        y0, y1 = cy - sy / 2.0, cy + sy / 2.0
        col0 = max(0, math.floor((x0 - origin_x) / resolution))
        col1 = min(width_px - 1, math.ceil((x1 - origin_x) / resolution) - 1)
        row0 = max(0, math.floor((y0 - origin_y) / resolution))
        row1 = min(height_px - 1, math.ceil((y1 - origin_y) / resolution) - 1)
        # Image y=0 is top (north, max y); PGM map row 0 is bottom (south, min y).
        draw.rectangle((col0, height_px - 1 - row1, col1, height_px - 1 - row0), fill=0)

    pgm_path = output_dir / f"{stem}.pgm"
    yaml_path = output_dir / f"{stem}.yaml"
    image.save(pgm_path)
    yaml_cfg = {
        "image": pgm_path.name,
        "resolution": resolution,
        "origin": [origin_x, origin_y, 0.0],
        "negate": 0,
        "occupied_thresh": 0.65,
        "free_thresh": 0.196,
    }
    yaml_path.write_text(yaml.safe_dump(yaml_cfg), encoding="utf-8")
    return yaml_path, pgm_path


def map_clearance_at(map_yaml: Path, goal: Mapping[str, Any], *, required_m: float = 0.20) -> dict[str, Any]:
    from PIL import Image
    import yaml

    cfg = yaml.safe_load(Path(map_yaml).read_text(encoding="utf-8"))
    image_path = Path(map_yaml).parent / cfg["image"]
    image = Image.open(image_path).convert("L")
    res = float(cfg["resolution"])
    ox, oy, angle = [float(v) for v in cfg["origin"]]
    dx, dy = float(goal["x"]) - ox, float(goal["y"]) - oy
    x = math.cos(angle) * dx + math.sin(angle) * dy
    y = -math.sin(angle) * dx + math.cos(angle) * dy
    col, row = math.floor(x / res), math.floor(y / res)
    if not (0 <= col < image.width and 0 <= row < image.height):
        raise ValueError("level7_goal_outside_map")
    points: list[float] = []
    search_cells = max(20, int(math.ceil(1.0 / res)))
    for j in range(max(0, row - search_cells), min(image.height, row + search_cells + 1)):
        for i in range(max(0, col - search_cells), min(image.width, col + search_cells + 1)):
            pixel = image.getpixel((i, image.height - 1 - j))
            occupancy = pixel / 255.0 if cfg.get("negate", 0) else (255 - pixel) / 255.0
            if occupancy > float(cfg["free_thresh"]):
                points.append(math.hypot((i + 0.5) * res - x, (j + 0.5) * res - y))
    clearance = max(0.0, min(points) - res / math.sqrt(2.0)) if points else search_cells * res
    return {
        "conservative_clearance_m": clearance,
        "required_clearance_m": required_m,
        "passed": clearance >= required_m,
    }


def has_clear_map_line_of_sight(
    map_yaml: Path,
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    step_m: float = 0.02,
) -> bool:
    from PIL import Image
    import yaml

    cfg = yaml.safe_load(Path(map_yaml).read_text(encoding="utf-8"))
    image_path = Path(map_yaml).parent / cfg["image"]
    image = Image.open(image_path).convert("L")
    res = float(cfg["resolution"])
    ox, oy, _ = [float(v) for v in cfg["origin"]]
    dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
    steps = max(1, int(math.ceil(dist / step_m)))
    for idx in range(steps + 1):
        t = idx / steps
        x = p0[0] + t * (p1[0] - p0[0])
        y = p0[1] + t * (p1[1] - p0[1])
        c, r = int((x - ox) / res), int((y - oy) / res)
        if not (0 <= c < image.width and 0 <= r < image.height):
            return False
        px = image.getpixel((c, image.height - 1 - r))
        occ = px / 255.0 if cfg.get("negate", 0) else (255 - px) / 255.0
        if occ > float(cfg["free_thresh"]):
            return False
    return True


def rgbd_launch_xml(
    world_path: Path,
    map_yaml: Path,
    initial_poses: Mapping[str, list[float]],
    *,
    depth_camera: bool = True,
) -> str:
    launch = ET.Element("launch")
    ET.SubElement(launch, "arg", name="gui", default="false")
    ET.SubElement(launch, "arg", name="seed", default="0")
    ET.SubElement(launch, "arg", name="rgb_camera", default="true")
    ET.SubElement(launch, "arg", name="depth_camera", default="true" if depth_camera else "false")

    r1 = initial_poses["gazebo_turtlebot3"]
    r2 = initial_poses["gazebo_turtlebot3_2"]
    include = ET.SubElement(launch, "include", file=str(RGBD_LAUNCH.resolve()))
    args = {
        "gui": "$(arg gui)",
        "seed": "$(arg seed)",
        "rgb_camera": "$(arg rgb_camera)",
        "depth_camera": "$(arg depth_camera)",
        "world_file": str(world_path.resolve()),
        "map_file": str(map_yaml.resolve()),
        "first_x": str(r1[0]),
        "first_y": str(r1[1]),
        "first_yaw": str(r1[2]),
        "second_x": str(r2[0]),
        "second_y": str(r2[1]),
        "second_yaw": str(r2[2]),
    }
    for key, val in args.items():
        ET.SubElement(include, "arg", name=key, value=val)
    return ET.tostring(launch, encoding="unicode") + "\n"


def export_level7_pack(
    output: Path,
    *,
    pack_path: Path = LEVEL7_FIXTURES,
    cases_path: Path | None = None,
) -> dict[str, Any]:
    resolved_pack = Path(pack_path).resolve()
    resolved_cases = (
        Path(cases_path).resolve()
        if cases_path is not None
        else (LEVEL7_CASES.resolve() if resolved_pack == LEVEL7_FIXTURES.resolve() else None)
    )
    pack = load_level7_pack(resolved_pack)
    suite = load_level7_cases(resolved_cases, fixtures_path=resolved_pack) if resolved_cases is not None else None
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)

    exported_worlds: dict[str, dict[str, str]] = {}
    for world_id, world_spec in pack["worlds"].items():
        world_path = output / f"{world_id}.world"
        world_path.write_text(world_xml_for(pack, world_id), encoding="utf-8")
        if world_spec["kind"] == "turtlebot3_world":
            map_yaml = BASE_MAP_YAML.resolve()
        else:
            map_yaml, _ = write_procedural_map(world_spec["walls"], output, f"{world_id}_map")
        launch_path = output / f"{world_id}.rgbd.launch"
        launch_path.write_text(
            rgbd_launch_xml(world_path, map_yaml, world_spec["initial_robot_poses"]),
            encoding="utf-8",
        )
        world_entry: dict[str, str] = {
            "world": str(world_path),
            "map_yaml": str(map_yaml),
            "launch": str(launch_path),
        }
        if world_spec.get("semantic_zones") is not None:
            sz_payload = dict(world_spec["semantic_zones"])
            sz_payload.setdefault("world_scope", _world_scope_for(world_spec).to_dict())
            sz_path = output / f"{world_id}_semantic_zones.json"
            sz_path.write_text(json.dumps(sz_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            world_entry["semantic_zones"] = str(sz_path)
        exported_worlds[world_id] = world_entry

    # Blocked variant of world_corridor_rooms for cross-restart conflict case (FC-41).
    if "world_corridor_rooms" in pack["worlds"] and "corridor_blocker_door" in pack["models"]:
        blocked_world = output / "world_corridor_rooms_blocked.world"
        blocked_spec = pack["worlds"]["world_corridor_rooms"]
        blocker_pose = pack["models"]["corridor_blocker_door"]["pose"]
        blocked_world.write_text(
            world_xml_for(
                pack,
                "world_corridor_rooms",
                extra_models={"corridor_blocker_door": list(blocker_pose)},
            ),
            encoding="utf-8",
        )
        corridor_map = Path(exported_worlds["world_corridor_rooms"]["map_yaml"])
        blocked_launch = output / "world_corridor_rooms_blocked.rgbd.launch"
        blocked_launch.write_text(
            rgbd_launch_xml(blocked_world, corridor_map, blocked_spec["initial_robot_poses"]),
            encoding="utf-8",
        )
        exported_worlds["world_corridor_rooms_blocked"] = {
            "world": str(blocked_world),
            "map_yaml": str(corridor_map),
            "launch": str(blocked_launch),
        }

    sdf_dir = output / "sdfs"
    sdf_dir.mkdir(parents=True, exist_ok=True)
    for model_name, spec in pack["models"].items():
        (sdf_dir / f"{model_name}.sdf").write_text(
            prop_sdf_xml(model_name, spec, [0.0, 0.0, 0.0]),
            encoding="utf-8",
        )

    source_hashes = (
        {
            "fixtures_level7": sha256(LEVEL7_FIXTURES.read_bytes()).hexdigest(),
            "level7_cases": sha256(LEVEL7_CASES.read_bytes()).hexdigest(),
        }
        if resolved_pack == LEVEL7_FIXTURES.resolve() and resolved_cases == LEVEL7_CASES.resolve()
        else {
            "fixtures": sha256(resolved_pack.read_bytes()).hexdigest(),
            **({"cases": sha256(resolved_cases.read_bytes()).hexdigest()} if resolved_cases is not None else {}),
        }
    )

    provenance = {
        "fixture_version": pack["fixture_version"],
        "suite_version": str((suite or {}).get("suite_version") or pack.get("suite_version") or pack["fixture_version"]),
        "split": pack["split"],
        "world_count": len(pack["worlds"]),
        "case_count": len(suite["cases"]) if suite is not None else 0,
        "worlds": exported_worlds,
        "source_sha256": source_hashes,
    }
    (output / "manifest.json").write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return provenance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--pack", type=Path, default=LEVEL7_FIXTURES)
    parser.add_argument("--cases", type=Path, default=None)
    args = parser.parse_args()
    print(
        json.dumps(
            export_level7_pack(args.output_dir, pack_path=args.pack, cases_path=args.cases),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
