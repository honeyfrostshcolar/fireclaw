"""Tests for P1.3 zero-extra-VLM-cost dynamic visibility invalidation & stale recovery."""

from __future__ import annotations

from dataclasses import replace
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.entity_memory import ENTITY_RESOLUTION_ACTIONS
from fireclaw_core.memory.entity_tools import QUERY_ENTITIES_TOOL, EntityMemoryTools
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "extensions/rgb-vlm"
PLUGIN_ID = "fireclaw.perception.rgb-vlm"
HOST = "fireclaw.robot-observation.host"
SERVICE = "fireclaw.perception.rgb-vlm.runtime"
WORLD = WorldMemoryScope("test-world", "test-map", "v1", "map", "test-team")


def _load_rgb_module(rel_path: str, mod_name: str):
    pkg_name = "fireclaw_test_rgb_vlm_plugin"
    if pkg_name not in sys.modules:
        pkg = ModuleType(pkg_name)
        pkg.__path__ = [str(PLUGIN / "plugin")]
        sys.modules[pkg_name] = pkg
    path = PLUGIN / rel_path
    full_name = f"{pkg_name}.{path.stem}"
    spec = importlib.util.spec_from_file_location(full_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _uniform_depth_frame(depth_mod: Any, *, width: int = 8, height: int = 6, depth_m: float = 4.0, stamp: float = 10.0):
    return depth_mod.DepthFrame(
        width=width,
        height=height,
        depths_m=tuple(float(depth_m) for _ in range(width * height)),
        observed_at=f"2026-12-09T09:00:{int(stamp):02d}+00:00",
        received_at=stamp,
        frame_id="camera_optical_frame",
        sensor_stamp=stamp,
    )


def _gateway_with_world(tmp_path: Path, **plugin_cfg: Any) -> FireClawGateway:
    return FireClawGateway(GatewayConfig(
        adapter="mock-ros1",
        robot_id="robot-1",
        extension_paths=(str(PLUGIN),),
        plugin_configs={PLUGIN_ID: {"enabled": True, **plugin_cfg}},
        memory_path=str(tmp_path / "m.jsonl"),
        event_path=str(tmp_path / "e.jsonl"),
        task_queue_path=str(tmp_path / "q.jsonl"),
        embodied_runtime_mode="simulation",
        embodied_memory_path=str(tmp_path / "embodied.jsonl"),
        world_scope=WORLD,
    ))


def _seed_entity(
    gateway: FireClawGateway,
    *,
    mission_id: str = "m-vis",
    task_id: str = "t-vis",
    name: str = "阻挡木箱",
    entity_kind: str = "obstacle",
    pose: tuple[float, float, float] = (3.5, 0.0, 0.5),
    observed_at: str = "2026-12-09T00:00:00+00:00",
    tracking_id: str | None = "track-box-1",
    sha_tag: str = "seed",
):
    obs_id = gateway.robot_memory_recorder.record_visual_observation(
        mission_id=mission_id,
        robot_id="robot-1",
        subtask_id=task_id,
        sensor_id="rgb_camera",
        observed_at=observed_at,
        payload={
            "observation_kind": "rgb_vlm_scene",
            "authority": "advisory",
            "position_status": "grounded",
            "summary": f"看到{name}",
            "image": {"sha256": f"img-{sha_tag}", "relative_path": f"{sha_tag}.jpg", "width": 8, "height": 6},
            "entities": [
                {
                    "name": name,
                    "entity_kind": entity_kind,
                    "confidence": 0.65,
                    "tracking_id": tracking_id,
                    "pose": {"frame_id": "map", "x": pose[0], "y": pose[1], "z": pose[2], "uncertainty_radius_m": 0.2},
                    "attributes": {"grounding": "aligned_depth_median", "position_status": "grounded", "authority": "advisory"},
                }
            ],
        },
    )
    assert obs_id is not None
    return gateway.entity_memory.list_entities(mission_id=mission_id, include_stale=True)[0]


def test_visibility_inverse_projection_occlusion_guard_and_edge_margin() -> None:
    depth_mod = _load_rgb_module("plugin/depth_grounding.py", "fireclaw_test_depth_for_vis")
    vis_mod = _load_rgb_module("plugin/visibility_invalidation.py", "fireclaw_test_vis_mod")

    tf = depth_mod.RigidTransform3D(
        translation=(1.0, 0.5, 0.4),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),  # rotates optical Z -> +X_map
        target_frame="map",
        source_frame="camera_optical_frame",
    )
    intrinsics = depth_mod.CameraIntrinsics(
        width=8, height=6, fx=4.0, fy=4.0, cx=4.0, cy=3.0, frame_id="camera_optical_frame"
    )
    p_cam_expected = (0.2, -0.1, 2.5)
    p_map = tf.transform_point(p_cam_expected)
    p_cam_back = vis_mod.world_to_camera(p_map, tf)
    assert p_cam_back == pytest.approx(p_cam_expected, abs=1e-6)
    uvz = vis_mod.project_camera_point(p_cam_back, intrinsics)
    assert uvz is not None
    assert uvz[0] == pytest.approx(4.0 + 4.0 * 0.2 / 2.5, abs=1e-6)
    assert uvz[1] == pytest.approx(3.0 + 4.0 * (-0.1) / 2.5, abs=1e-6)
    assert uvz[2] == pytest.approx(2.5, abs=1e-6)

    # Occlusion guard: entity at Zc=3.5m in center of FOV, foreground obstacle at 1.4m
    target_map = tf.transform_point((0.0, 0.0, 3.5))
    occluded_depth = _uniform_depth_frame(depth_mod, depth_m=1.4, stamp=10.0)
    assessments = vis_mod.evaluate_entity_visibility(
        entities=[{
            "entity_id": "ent-1",
            "canonical_name": "箱子",
            "aliases": ["箱子"],
            "entity_kind": "obstacle",
            "pose": {"frame_id": "map", "x": target_map[0], "y": target_map[1], "z": target_map[2]},
        }],
        detected_entities=[],
        depth_frame=occluded_depth,
        intrinsics=intrinsics,
        map_from_camera=tf,
        edge_margin_ratio=0.08,
        occlusion_margin_m=0.25,
    )
    assert len(assessments) == 1
    assert assessments[0].outcome == "occluded"

    # Invalid depth guard: all-NaN depth cannot falsely mark entity missing
    nan_depth = depth_mod.DepthFrame(
        width=8, height=6,
        depths_m=tuple(float("nan") for _ in range(48)),
        observed_at="2026-12-09T09:00:11+00:00",
        received_at=11.0,
        frame_id="camera_optical_frame",
        sensor_stamp=11.0,
    )
    uncertain = vis_mod.evaluate_entity_visibility(
        entities=[{
            "entity_id": "ent-1",
            "canonical_name": "箱子",
            "aliases": ["箱子"],
            "entity_kind": "obstacle",
            "pose": {"frame_id": "map", "x": target_map[0], "y": target_map[1], "z": target_map[2]},
        }],
        detected_entities=[],
        depth_frame=nan_depth,
        intrinsics=intrinsics,
        map_from_camera=tf,
    )
    assert uncertain[0].outcome == "uncertain_depth"

    # Edge margin guard: projection at u=0.2 within 0.08*8=0.64px margin -> out_of_view
    edge_map = tf.transform_point((-3.8 / 4.0 * 3.5, 0.0, 3.5))
    clear_depth = _uniform_depth_frame(depth_mod, depth_m=4.0, stamp=12.0)
    edge_res = vis_mod.evaluate_entity_visibility(
        entities=[{
            "entity_id": "ent-1",
            "canonical_name": "箱子",
            "aliases": ["箱子"],
            "entity_kind": "obstacle",
            "pose": {"frame_id": "map", "x": edge_map[0], "y": edge_map[1], "z": edge_map[2]},
        }],
        detected_entities=[],
        depth_frame=clear_depth,
        intrinsics=intrinsics,
        map_from_camera=tf,
        edge_margin_ratio=0.08,
    )
    assert edge_res[0].outcome == "out_of_view"

    # Clear-view miss: entity well inside FOV, depth confirms clear space (4.0m >= 3.5m - 0.25m), absent in VLM
    clear_res = vis_mod.evaluate_entity_visibility(
        entities=[{
            "entity_id": "ent-1",
            "canonical_name": "箱子",
            "aliases": ["箱子"],
            "entity_kind": "obstacle",
            "pose": {"frame_id": "map", "x": target_map[0], "y": target_map[1], "z": target_map[2]},
        }],
        detected_entities=[],
        depth_frame=clear_depth,
        intrinsics=intrinsics,
        map_from_camera=tf,
        edge_margin_ratio=0.08,
        occlusion_margin_m=0.25,
    )
    assert clear_res[0].outcome == "clear_view_miss"


def test_entity_memory_mark_stale_filtering_abstention_and_reobserve_recovery(tmp_path: Path) -> None:
    assert {"mark_stale", "reobserve"}.issubset(ENTITY_RESOLUTION_ACTIONS)
    gateway = _gateway_with_world(tmp_path)
    entity = _seed_entity(gateway, name="障碍箱", pose=(3.5, 0.0, 0.5), tracking_id="box-track-1")

    gateway.entity_memory.mark_entity_stale(
        mission_id="m-vis",
        entity_id=entity.entity_id,
        reason="clear_view_revisit_miss_x2",
        observed_at="2026-12-09T00:01:00+00:00",
        robot_id="robot-1",
        subtask_id="t-vis",
    )

    # Default queries hide stale entities; include_stale=True reveals them with staleness metadata
    active_list = gateway.entity_memory.list_entities(mission_id="m-vis")
    assert active_list == []
    all_list = gateway.entity_memory.list_entities(mission_id="m-vis", include_stale=True)
    assert len(all_list) == 1
    assert all_list[0].status == "stale"
    assert all_list[0].staleness_reason == "clear_view_revisit_miss_x2"
    assert all_list[0].stale_since == "2026-12-09T00:01:00+00:00"

    # Tool wrapper honors include_stale flag
    tools = EntityMemoryTools(gateway.entity_memory)
    assert tools.execute(QUERY_ENTITIES_TOOL, {"name": "障碍箱"}, mission_id="m-vis")["count"] == 0
    assert tools.execute(QUERY_ENTITIES_TOOL, {"name": "障碍箱", "include_stale": True}, mission_id="m-vis")["count"] == 1

    # MissionMemoryFacade: query_entities, query_nearest, and locate_entity filter stale by default; locate_entity abstains
    facade = MissionMemoryFacade(
        store=gateway.embodied_memory,
        entity_memory=gateway.entity_memory,
        runtime_mode="simulation",
    )
    ctx = MemoryAccessContext(
        mission_id="m-vis",
        runtime_mode="simulation",
        requester_id="planner",
        scopes=frozenset({"state.read"}),
    )
    assert facade.query_entities(ctx)["count"] == 0
    assert facade.query_entities(ctx, include_stale=True)["entities"][0]["status"] == "stale"
    nearest_active = facade.query_nearest(ctx, frame_id="map", x=3.0, y=0.0, max_distance_m=5.0, memory_types=("entity",))
    assert nearest_active["count"] == 0
    nearest_stale = facade.query_nearest(
        ctx, frame_id="map", x=3.0, y=0.0, max_distance_m=5.0, memory_types=("entity",), include_stale=True
    )
    assert nearest_stale["count"] == 1
    located = facade.locate_entity(ctx, name="障碍箱")
    assert located["count"] == 0
    assert located["abstained"] is True
    assert located["abstention_reason"] == "only_stale_entity_matches"
    located_stale = facade.locate_entity(ctx, name="障碍箱", include_stale=True)
    assert located_stale["count"] == 1
    assert located_stale["locations"][0]["status"] == "stale"

    # Explicit reobserve action restores entity to active status
    gateway.entity_memory.reobserve_entity(
        mission_id="m-vis",
        entity_id=entity.entity_id,
        reason="reobserved_in_later_frame",
        observed_at="2026-12-09T00:02:00+00:00",
        robot_id="robot-1",
        subtask_id="t-vis",
    )
    restored = gateway.entity_memory.get_entity(mission_id="m-vis", entity_id=entity.entity_id)
    assert restored is not None
    assert restored.status in {"confirmed", "corroborated", "candidate"}
    assert restored.staleness_reason is None
    assert gateway.entity_memory.list_entities(mission_id="m-vis") != []

    # Fresh mention with matching tracking_id also recovers an entity that was marked stale
    gateway.entity_memory.mark_entity_stale(
        mission_id="m-vis",
        entity_id=entity.entity_id,
        reason="clear_view_revisit_miss_x2",
        observed_at="2026-12-09T00:03:00+00:00",
    )
    assert gateway.entity_memory.list_entities(mission_id="m-vis") == []
    _seed_entity(
        gateway,
        name="障碍箱",
        pose=(3.55, 0.02, 0.5),
        observed_at="2026-12-09T00:04:00+00:00",
        tracking_id="box-track-1",
        sha_tag="seed2",
    )
    assert len(gateway.entity_memory.list_entities(mission_id="m-vis")) == 1


def test_gateway_e2e_hysteresis_occlusion_safety_and_recovery_without_extra_vlm_calls(
    tmp_path: Path,
) -> None:
    manifest = json.loads((PLUGIN / "fireclaw.plugin.json").read_text(encoding="utf-8"))
    for key in ("dynamic_invalidation_enabled", "revisit_miss_threshold", "visibility_occlusion_margin_m"):
        assert key in manifest["config_schema"]["properties"]

    gateway = _gateway_with_world(
        tmp_path, depth_grounding_enabled=True, dynamic_invalidation_enabled=True
    )

    rgb_calls = 0
    vlm_scenes = iter([
        {"summary": "前方近距离有遮挡物", "entities": []},  # 1: occluded (depth 1.2m) -> 0 misses
        {"summary": "走廊前方空旷", "entities": []},       # 2: clear miss #1 (depth 4.5m) -> still active!
        {"summary": "走廊前方仍空旷", "entities": []},     # 3: clear miss #2 (depth 4.5m) -> mark_stale!
    ])

    def fake_vlm(messages: Any, timeout: float) -> str:
        nonlocal rgb_calls
        rgb_calls += 1
        return json.dumps(next(vlm_scenes), ensure_ascii=False)

    host = replace(gateway._extension_services()[HOST], model="vision-test", complete=fake_vlm)
    registry = FireClawPluginHost()
    report = load_fireclaw_extensions(
        registry,
        (PLUGIN,),
        mode="simulation",
        role="robot_agent",
        plugin_configs={
            PLUGIN_ID: {
                "enabled": True,
                "min_interval_seconds": 1.0,
                "depth_grounding_enabled": True,
                "dynamic_invalidation_enabled": True,
                "revisit_miss_threshold": 2,
                "visibility_edge_margin_ratio": 0.08,
                "visibility_occlusion_margin_m": 0.25,
                "min_revisit_miss_interval_seconds": 1.0,
            }
        },
        services={HOST: host, "adapter": "ros1"},
    )
    assert report.ok
    service = registry.get("service", SERVICE).value
    pkg_prefix = sys.modules[type(service).__module__].__package__
    depth_mod = importlib.import_module(f"{pkg_prefix}.depth_grounding")
    frames_mod = importlib.import_module(f"{pkg_prefix}.frames")

    class FakeClock:
        def __init__(self) -> None:
            self.now = 100.0

        def __call__(self) -> float:
            return self.now

    clock = FakeClock()

    class FakeSource:
        last_error = None

        def start(self, consumer: Any) -> None:
            pass

        def stop(self) -> None:
            pass

    service.clock = clock
    service.source = FakeSource()

    tf = depth_mod.RigidTransform3D(
        translation=(0.0, 0.0, 0.4),
        rotation_xyzw=(-0.5, 0.5, -0.5, 0.5),
        target_frame="map",
        source_frame="camera_optical_frame",
    )
    box_map = tf.transform_point((0.0, 0.0, 3.5))
    seeded = _seed_entity(gateway, name="阻挡箱", pose=box_map, tracking_id="box-1")

    intrinsics = depth_mod.CameraIntrinsics(
        width=8, height=6, fx=4.0, fy=4.0, cx=4.0, cy=3.0, frame_id="camera_optical_frame"
    )

    def push_scene(stamp: float, depth_m: float, img_byte: int) -> None:
        rgb_msg = SimpleNamespace(
            encoding="rgb8",
            width=8,
            height=6,
            step=24,
            data=bytes([img_byte] * (8 * 6 * 3)),
            header=SimpleNamespace(frame_id="camera_optical_frame", stamp=SimpleNamespace(to_sec=lambda: stamp)),
        )
        rgb_frame = frames_mod.encode_rgb_message(rgb_msg, received_at=clock(), max_bytes=service.policy.max_image_bytes)
        depth_frame = depth_mod.DepthFrame(
            width=8,
            height=6,
            depths_m=tuple(float(depth_m) for _ in range(48)),
            observed_at=f"2026-12-09T09:05:{int(stamp) % 60:02d}+00:00",
            received_at=clock(),
            frame_id="camera_optical_frame",
            sensor_stamp=stamp,
        )
        service.offer_rgbd(
            rgb_frame,
            depth=depth_frame,
            camera_info=intrinsics,
            camera_to_map=tf,
            tf_age_seconds=0.05,
        )

    scope = {"mission_id": "m-vis", "task_id": "t-vis", "session_id": "s-vis"}
    service.on_robot_event({"type": "observation.task_started", "task_id": "t-vis", "payload": scope})

    # Observe 1: occluded by foreground obstacle at 1.2m -> 0 misses
    push_scene(100.0, depth_m=1.2, img_byte=10)
    assert service.tick(scope)["status"] == "observed"
    assert gateway.entity_memory.get_entity(mission_id="m-vis", entity_id=seeded.entity_id).status != "stale"

    # Observe 2: clear space (depth=4.5m), first miss -> still active (hysteresis = 2)
    clock.now += 2.0
    push_scene(102.0, depth_m=4.5, img_byte=120)
    assert service.tick(scope)["status"] == "observed"
    assert gateway.entity_memory.get_entity(mission_id="m-vis", entity_id=seeded.entity_id).status != "stale"

    # Observe 3: clear space (depth=4.5m), second miss -> transitions to stale WITHOUT extra VLM calls!
    clock.now += 2.0
    push_scene(104.0, depth_m=4.5, img_byte=240)
    assert service.tick(scope)["status"] == "observed"
    assert rgb_calls == 3

    stale_entity = gateway.entity_memory.get_entity(mission_id="m-vis", entity_id=seeded.entity_id)
    assert stale_entity is not None and stale_entity.status == "stale"
    assert gateway.entity_memory.list_entities(mission_id="m-vis") == []
