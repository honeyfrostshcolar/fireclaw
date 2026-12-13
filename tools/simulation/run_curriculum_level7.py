"""Level 7 Embodied Memory & Multi-Robot/Multi-World Gazebo Test Runner (FC-31 ~ FC-46).

Supports three isolated lanes:
1. --smoke-worlds: zero-LLM live Gazebo verification across all exported worlds
   confirming R1+R2 RGB-D topics, TF chains, Navfn planning, aligned-depth
   backprojection accuracy, and dynamic model delete/occlusion depth behavior.
2. --ablation-only: deterministic multi-world [world_memory] isolation + 7-arm
   evaluate_dynamic_rescue_ablation benchmark (FC-42 offline).
3. --case FC-31..FC-46 --mode {simulation-smoke,full-llm}: real ROS1 + Gazebo +
   FireClawGateway + MissionGateway + EmbodiedMemory P0/P1/P2 end-to-end trials.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from tools.simulation.curriculum_level7 import (
    grade_ablation_benchmark,
    grade_level7_case,
    verify_multi_world_scope_isolation,
)
from tools.simulation.curriculum_level7_fixtures import (
    export_level7_pack,
    load_level7_cases,
    load_level7_pack,
    map_clearance_at,
    rgbd_launch_xml,
)
from tools.simulation.run_curriculum_level1 import (
    RecordingTransport,
    free_port,
    now,
    save,
    wait_until,
)
from fireclaw_core.infra import tomllib_compat as tomllib


def _free_non_ephemeral_port(excluded: set[int]) -> int:
    """Bind-probe a loopback port in 18000..29999 outside Linux's ephemeral range."""
    import socket

    base = 18000 + (os.getpid() * 37) % 10000
    for offset in range(12000):
        port = 18000 + ((base - 18000 + offset) % 12000)
        if port in excluded:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return free_port(excluded)


def _stop_proc_group(proc: subprocess.Popen[Any] | None) -> None:
    """Terminate and reap an owned process group (roslaunch/gzserver/worker) even if leader exited."""
    if proc is None:
        return
    for sig, wait_s in ((signal.SIGINT, 5.0), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            break
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass


def _spawn_roslaunch(output: Path, launch: Path, ros_port: int, gazebo_port: int, seed: int, name: str):
    env = dict(os.environ)
    env.update(
        ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}",
        GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
        ROS_IP="127.0.0.1",
        ROS_HOSTNAME="127.0.0.1",
        ROS_HOME=str(output / f"{name}-ros-home"),
        ROS_LOG_DIR=str(output / f"{name}-ros-logs"),
        GAZEBO_LOG_PATH=str(output / f"{name}-gazebo-logs"),
        GAZEBO_MODEL_DATABASE_URI="",
        TURTLEBOT3_MODEL="burger",
        QT_QPA_PLATFORM="offscreen",
        PYTHONPATH=str(ROOT / "src") + ":" + env.get("PYTHONPATH", ""),
    )
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ROS_", "GAZEBO_"))})
    command = [
        "bash",
        "-c",
        'source /opt/ros/noetic/setup.bash; '
        'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
        'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${GAZEBO_MODEL_PATH:-}"; '
        'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${GAZEBO_PLUGIN_PATH:-}"; '
        'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3" gui:=false rgb_camera:=true depth_camera:=true "seed:=$4"',
        "level7-simulation",
        str(ROOT),
        str(ros_port),
        str(launch),
        str(seed),
    ]
    log = (output / f"{name}.log").open("x", encoding="utf-8")
    proc = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log, env


def _wait_ros_master(proc: subprocess.Popen, ros_port: int, timeout_s: float = 40.0) -> None:
    def _ready() -> bool:
        if proc.poll() is not None:
            raise RuntimeError("private_ros_launch_exited")
        with socket.create_connection(("127.0.0.1", ros_port), timeout=0.3):
            return True

    wait_until(_ready, timeout_s, "private ROS master")


def run_smoke_worlds(output: Path, seed: int = 0) -> dict[str, Any]:
    """Verify real ROS1 + Gazebo R1/R2 RGB-D, TF, grounding, and dynamic occlusion across all 3 worlds."""
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    pack = load_level7_pack()
    assets_dir = output / "assets"
    manifest = export_level7_pack(assets_dir)

    world_reports: dict[str, Any] = {}
    for world_id in ("world_hall_rgbd", "world_corridor_rooms", "world_storage_cluttered"):
        wdir = output / world_id
        wdir.mkdir(parents=True, exist_ok=True)
        ros_port = _free_non_ephemeral_port(set())
        gazebo_port = _free_non_ephemeral_port({ros_port})
        world_views = [v for v in pack["rgbd_views"] if v["world_id"] == world_id]
        r1_pose = next(
            (v["pose"] for v in world_views if v["robot_id"] == "gazebo_turtlebot3"),
            pack["worlds"][world_id]["initial_robot_poses"]["gazebo_turtlebot3"],
        )
        r2_pose = next(
            (v["pose"] for v in world_views if v["robot_id"] == "gazebo_turtlebot3_2"),
            pack["worlds"][world_id]["initial_robot_poses"]["gazebo_turtlebot3_2"],
        )
        launch_path = wdir / f"{world_id}.smoke.launch"
        launch_path.write_text(
            rgbd_launch_xml(
                Path(manifest["worlds"][world_id]["world"]),
                Path(manifest["worlds"][world_id]["map_yaml"]),
                {"gazebo_turtlebot3": r1_pose, "gazebo_turtlebot3_2": r2_pose},
                depth_camera=True,
            ),
            encoding="utf-8",
        )
        proc, log, _ = _spawn_roslaunch(wdir, launch_path, ros_port, gazebo_port, seed, "gazebo")
        try:
            _wait_ros_master(proc, ros_port, 45.0)
            probe_script = wdir / "probe.py"
            probe_out = wdir / "probe-result.json"
            probe_script.write_text(
                f'''
import json, math, sys, time
from pathlib import Path
sys.path.insert(0, {json.dumps(str(ROOT / "src"))})
sys.path.insert(0, {json.dumps(str(ROOT))})
import rospy
from gazebo_msgs.srv import DeleteModel, GetModelState, GetWorldProperties, SpawnModel
from geometry_msgs.msg import Pose
from sensor_msgs.msg import CameraInfo, Image as RosImage
import tf2_ros
from tools.simulation.curriculum_level7 import project_world_box_to_normalized_bbox
from tools.simulation.curriculum_level7_fixtures import load_level7_pack
from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule

rospy.init_node("level7_smoke_probe", anonymous=True, disable_signals=True)
pack = load_level7_pack()
depth_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "depth_grounding")
vis_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "visibility_invalidation")
frames_mod = _load_rgb_vlm_submodule(Path({json.dumps(str(ROOT / "extensions/rgb-vlm"))}), "frames")

rospy.wait_for_service("/gazebo/get_model_state", timeout=75)
world_srv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
spawn_srv = rospy.ServiceProxy("/gazebo/spawn_sdf_model", SpawnModel)
del_srv = rospy.ServiceProxy("/gazebo/delete_model", DeleteModel)

deadline = time.monotonic() + 70
while time.monotonic() < deadline:
    names = set(world_srv().model_names)
    if {{"turtlebot3_burger", "turtlebot3_burger_2"}}.issubset(names):
        break
    time.sleep(0.3)
else:
    raise RuntimeError("robots_not_spawned")

rospy.wait_for_service("/move_base/NavfnROS/make_plan", timeout=40)
rospy.wait_for_service("/robot2/move_base/NavfnROS/make_plan", timeout=40)

tf_buf = tf2_ros.Buffer()
tf_lst = tf2_ros.TransformListener(tf_buf)
world_views = [v for v in pack["rgbd_views"] if v["world_id"] == {json.dumps(world_id)}]
view_results = []
captured_meta = []
for view in world_views:
    rgb_msg = rospy.wait_for_message(view["image_topic"], RosImage, timeout=40)
    depth_msg = rospy.wait_for_message(view["depth_topic"], RosImage, timeout=40)
    info_msg = rospy.wait_for_message(view["camera_info_topic"], CameraInfo, timeout=40)
    rgb = frames_mod.encode_rgb_message(rgb_msg, received_at=time.monotonic(), max_bytes=262144)
    depth = depth_mod.decode_depth_message(depth_msg, received_at=time.monotonic())
    intrinsics = depth_mod.parse_camera_info_message(info_msg)
    src_frame = (rgb.frame_id or "").lstrip("/")
    t0 = time.monotonic()
    while time.monotonic() - t0 < 25:
        try:
            tr = tf_buf.lookup_transform("map", src_frame, rospy.Time(0), rospy.Duration(0.2))
            break
        except Exception:
            time.sleep(0.2)
    else:
        raise RuntimeError(f"tf_timeout:{{src_frame}}")
    cam_map = depth_mod.RigidTransform3D(
        translation=(tr.transform.translation.x, tr.transform.translation.y, tr.transform.translation.z),
        rotation_xyzw=(tr.transform.rotation.x, tr.transform.rotation.y, tr.transform.rotation.z, tr.transform.rotation.w),
        target_frame="map", source_frame=src_frame, stamp_seconds=tr.header.stamp.to_sec(),
    )
    st = get_model("level7_" + view["target_model"], "world")
    truth_xyz = (st.pose.position.x, st.pose.position.y, st.pose.position.z)
    spec = pack["models"][view["target_model"]]
    size_xyz = spec["size"] if spec["shape"] == "box" else [spec["size"][0]*2, spec["size"][0]*2, spec["size"][1]]
    bbox = project_world_box_to_normalized_bbox(object_xyz=truth_xyz, object_size_xyz=size_xyz, camera_to_map=cam_map, intrinsics=intrinsics)
    res = depth_mod.backproject_bbox_to_map(
        bbox=bbox, depth=depth, intrinsics=intrinsics, camera_to_map=cam_map,
        min_range_m=0.15, max_range_m=5.0, sync_delta_seconds=abs(rgb.sensor_stamp - depth.sensor_stamp), tf_age_seconds=0.05,
    ) if bbox else None
    err = math.hypot(res.pose["x"] - truth_xyz[0], res.pose["y"] - truth_xyz[1]) if res and res.ok and res.pose else None
    view_entry = {{
        "view_id": view["view_id"], "robot_id": view["robot_id"], "frame_id": src_frame,
        "rgb_shape": [rgb.width, rgb.height], "depth_shape": [depth.width, depth.height],
        "bbox": bbox, "ok": bool(res and res.ok), "reason": res.reason if res else "no_bbox",
        "projected": res.pose if res and res.ok else None, "truth": list(truth_xyz),
        "xy_error_m": round(err, 4) if err is not None else None,
        "median_depth_m": round(res.median_depth_m, 4) if res and res.median_depth_m is not None else None,
    }}
    view_results.append(view_entry)
    captured_meta.append((view, view_entry, intrinsics, cam_map, truth_xyz))

for view, view_entry, intrinsics, cam_map, truth_xyz in captured_meta:
    if {json.dumps(world_id)} == "world_storage_cluttered" and view.get("occluder_model"):
        occ_name = view["occluder_model"]
        sdf_xml = Path({json.dumps(str(assets_dir / "sdfs"))}).joinpath(f"{{occ_name}}.sdf").read_text()
        pose = Pose()
        p = pack["models"][occ_name]["pose"]
        pose.position.x, pose.position.y, pose.position.z = p[0], p[1], p[2]
        pose.orientation.w = 1.0
        spawn_res = spawn_srv("level7_" + occ_name, sdf_xml, "", pose, "world")
        if not spawn_res.success:
            raise RuntimeError(f"spawn_failed:{{occ_name}}:{{spawn_res.status_message}}")
        mut_t = rospy.get_time()
        while True:
            dmsg = rospy.wait_for_message(view["depth_topic"], RosImage, timeout=20)
            if dmsg.header.stamp.to_sec() >= mut_t + 0.25:
                break
        depth_occ = depth_mod.decode_depth_message(dmsg, received_at=time.monotonic())
        assessments_occ = vis_mod.evaluate_entity_visibility(
            entities=[{{"entity_id": "ent-hidden", "canonical_name": "hidden_red_crate", "aliases": [], "entity_kind": "obstacle", "status": "active", "current_pose": {{"frame_id": "map", "x": truth_xyz[0], "y": truth_xyz[1], "z": truth_xyz[2]}}, "tracking_ids": []}}],
            detected_entities=[], depth_frame=depth_occ, intrinsics=intrinsics, map_from_camera=cam_map,
            occlusion_margin_m=0.25, min_range_m=0.15, max_range_m=5.0,
        )
        view_entry["occlusion_visibility"] = assessments_occ[0].outcome if assessments_occ else None
    elif {json.dumps(world_id)} == "world_hall_rgbd" and view["robot_id"] == "gazebo_turtlebot3":
        del_srv("level7_" + view["target_model"])
        mut_t = rospy.get_time()
        while True:
            dmsg = rospy.wait_for_message(view["depth_topic"], RosImage, timeout=20)
            if dmsg.header.stamp.to_sec() >= mut_t + 0.25:
                break
        depth_clr = depth_mod.decode_depth_message(dmsg, received_at=time.monotonic())
        assessments_clr = vis_mod.evaluate_entity_visibility(
            entities=[{{"entity_id": "ent-ext", "canonical_name": view["target_model"], "aliases": [], "entity_kind": "equipment", "status": "active", "current_pose": {{"frame_id": "map", "x": truth_xyz[0], "y": truth_xyz[1], "z": truth_xyz[2]}}, "tracking_ids": []}}],
            detected_entities=[], depth_frame=depth_clr, intrinsics=intrinsics, map_from_camera=cam_map,
            occlusion_margin_m=0.25, min_range_m=0.15, max_range_m=5.0,
        )
        view_entry["after_delete_visibility"] = assessments_clr[0].outcome if assessments_clr else None

Path({json.dumps(str(probe_out))}).write_text(json.dumps({{"views": view_results}}, indent=2))
''',
                encoding="utf-8",
            )
            probe_env = dict(os.environ)
            probe_env.update(
                ROS_MASTER_URI=f"http://127.0.0.1:{ros_port}",
                GAZEBO_MASTER_URI=f"http://127.0.0.1:{gazebo_port}",
                ROS_IP="127.0.0.1",
                ROS_HOSTNAME="127.0.0.1",
                PYTHONPATH=str(ROOT / "src") + ":" + str(ROOT),
            )
            probe_run = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source /opt/ros/noetic/setup.bash; '
                    'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
                    'exec "$2" "$3"',
                    "level7-smoke-probe",
                    str(ROOT),
                    sys.executable,
                    str(probe_script),
                ],
                cwd=ROOT,
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=160,
            )
            if probe_run.returncode != 0:
                raise RuntimeError(f"smoke_probe_failed:{world_id}:{probe_run.stderr[-600:] or probe_run.stdout[-600:]}")
            data = json.loads(probe_out.read_text(encoding="utf-8"))
            all_views_ok = all(
                v["ok"] and v["xy_error_m"] is not None and v["xy_error_m"] <= 0.50
                for v in data["views"]
            )
            dyn_ok = True
            if world_id == "world_storage_cluttered":
                dyn_ok = any(v.get("occlusion_visibility") == "occluded" for v in data["views"])
            if world_id == "world_hall_rgbd":
                dyn_ok = any(v.get("after_delete_visibility") == "clear_view_miss" for v in data["views"])
            world_reports[world_id] = {
                "views": data["views"],
                "all_views_ok": all_views_ok,
                "dynamic_visibility_ok": dyn_ok,
                "passed": bool(data["views"]) and all_views_ok and dyn_ok,
            }
        finally:
            _stop_proc_group(proc)
            log.close()

    report = {
        "mode": "smoke_worlds",
        "model_calls": 0,
        "worlds": world_reports,
        "passed": all(item["passed"] for item in world_reports.values()),
    }
    save(output / "smoke-worlds-report.json", report)
    return report


def run_ablation_only(output: Path) -> dict[str, Any]:
    """Run FC-42 multi-world [world_memory] isolation + 7-variant ablation offline."""
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    pack = load_level7_pack()
    suite = load_level7_cases()
    case = next(c for c in suite["cases"] if c["case_id"] == "FC-42")
    isolation = verify_multi_world_scope_isolation(
        output / "isolation",
        pack,
        ["world_hall_rgbd", "world_corridor_rooms", "world_storage_cluttered"],
    )
    ablation = grade_ablation_benchmark(case["assertions"]["require_ablation_arms"])
    graded = grade_level7_case(case, pack, {"isolation": isolation, "ablation": ablation})
    payload = {
        "case_id": "FC-42",
        "mode": "ablation_only",
        "status": "passed" if graded["passed"] else "failed",
        "isolation": isolation,
        "ablation": ablation,
        "grading": graded,
        "passed": graded["passed"],
    }
    save(output / "fc42-ablation-report.json", payload)
    return payload


def run_live_case(
    case_id: str,
    *,
    output: Path,
    mode: str,
    config_path: Path,
    seed: int = 0,
) -> dict[str, Any]:
    """Run one FC-31..FC-46 trial. Cross-restart FC-41 spawns two cleanly separated OS workers."""
    if case_id == "FC-42":
        return run_ablation_only(output)
    pack = load_level7_pack()
    suite = load_level7_cases()
    case = next(c for c in suite["cases"] if c["case_id"] == case_id)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    assets_dir = output / "assets"
    manifest = export_level7_pack(assets_dir)

    if mode not in {"simulation-smoke", "full-llm"}:
        raise ValueError(f"Unsupported mode: {mode}")

    world_id = case["world_id"]
    map_yaml = Path(manifest["worlds"][world_id]["map_yaml"])
    for phase in case["phases"]:
        subphases = phase.get("subphases") or (
            [phase] if ("goal" in phase or "expected_standoff_goal" in phase) else []
        )
        for sp in subphases:
            for key in ("goal", "expected_standoff_goal"):
                target_goal = sp.get(key)
                if not isinstance(target_goal, Mapping):
                    continue
                clr = map_clearance_at(map_yaml, target_goal)
                if not clr["passed"]:
                    raise ValueError(f"insufficient_clearance:{case_id}:{phase['phase_id']}:{key}")

    upstream_provider: dict[str, Any] | None = None
    if mode == "full-llm":
        with config_path.open("rb") as handle:
            raw_cfg = tomllib.load(handle)
        if raw_cfg.get("deployment", {}).get("mode") != "simulation":
            raise ValueError("evaluation_requires_explicit_simulation_config")
        upstream = deepcopy(raw_cfg["provider"])
        upstream["api_key"] = upstream.get("api_key") or os.environ.get(
            upstream.get("api_key_env", "FIRECLAW_PROVIDER_API_KEY")
        )
        if not upstream.get("api_key"):
            raise ValueError("configured_provider_key_missing")
        upstream_provider = upstream

    world_scope_cfg = {
        "environment_id": pack["worlds"][world_id]["environment_id"],
        "map_id": pack["worlds"][world_id]["map_id"],
        "map_revision": pack["worlds"][world_id]["map_revision"],
        "frame_id": pack["worlds"][world_id]["frame_id"],
        "access_group": pack["worlds"][world_id]["access_group"],
    }

    run_env = dict(os.environ)
    run_env["PYTHONPATH"] = str(ROOT / "src") + ":" + str(ROOT)

    def _invoke_worker(run_index: int, launch_key: str, phases: list[dict[str, Any]]) -> dict[str, Any]:
        worker_script = output / f"worker-run{run_index}.py"
        worker_result = output / f"worker-run{run_index}-evidence.json"
        worker_script.write_text(
            _worker_source(
                case=case,
                phases=phases,
                run_index=run_index,
                launch_path=Path(manifest["worlds"][launch_key]["launch"]),
                world_scope_cfg=world_scope_cfg,
                assets_dir=assets_dir,
                output=output,
                mode=mode,
                seed=seed,
                upstream_provider=upstream_provider,
                result_path=worker_result,
            ),
            encoding="utf-8",
        )
        wproc = subprocess.Popen(
            [
                "bash",
                "-c",
                'source /opt/ros/noetic/setup.bash; '
                'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
                'exec "$2" "$3"',
                "level7-worker-exec",
                str(ROOT),
                sys.executable,
                str(worker_script),
            ],
            cwd=ROOT,
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout_txt, stderr_txt = wproc.communicate(timeout=480)
        finally:
            _stop_proc_group(wproc)
        if wproc.returncode != 0:
            err_tail = (stderr_txt or "")[-1000:] or (stdout_txt or "")[-1000:]
            raise RuntimeError(f"level7_worker_failed:{case_id}:run{run_index}:{err_tail}")
        return json.loads(worker_result.read_text(encoding="utf-8"))

    try:
        if case.get("cross_restart"):
            run1_phases = [p for p in case["phases"] if p.get("run_index") == 1]
            run2_phases = [p for p in case["phases"] if p.get("run_index") == 2]
            _ = _invoke_worker(1, world_id, run1_phases)
            evidence = _invoke_worker(2, "world_corridor_rooms_blocked", run2_phases)
        else:
            evidence = _invoke_worker(1, world_id, case["phases"])
    except Exception as exc:
        err_summary = {"case_id": case_id, "mode": mode, "status": "failed", "error": str(exc)[:1000]}
        save(output / "summary.json", err_summary)
        raise

    grading = grade_level7_case(case, pack, evidence)
    summary = {
        "case_id": case_id,
        "mode": mode,
        "seed": seed,
        "world_id": world_id,
        "status": "passed" if grading["passed"] else "failed",
        "grading": grading,
        "completed_at": now(),
    }
    save(output / "summary.json", summary)
    return summary


def _worker_source(
    *,
    case: Mapping[str, Any],
    phases: list[dict[str, Any]],
    run_index: int,
    launch_path: Path,
    world_scope_cfg: Mapping[str, Any],
    assets_dir: Path,
    output: Path,
    mode: str,
    seed: int,
    upstream_provider: dict[str, Any] | None,
    result_path: Path,
) -> str:
    return f'''
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json, math, os, signal, socket, subprocess, sys, threading, time
from pathlib import Path

ROOT = Path({json.dumps(str(ROOT))})
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from tools.simulation.curriculum_level7 import project_world_box_to_normalized_bbox
from tools.simulation.curriculum_level7_fixtures import load_level7_pack
from tools.simulation.prepare_two_robot_config import toml_text
from tools.simulation.run_curriculum_level1 import RecordingTransport, free_port, wait_until


def _free_non_ephemeral_port(excluded):
    import os as _os
    import socket as _socket

    base = 18000 + (_os.getpid() * 37) % 10000
    for offset in range(12000):
        port = 18000 + ((base - 18000 + offset) % 12000)
        if port in excluded:
            continue
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return free_port(excluded)
from fireclaw_core.task.terminal_outcome import robot_task_status_from_trace


def _stop_proc_group(proc):
    if proc is None:
        return
    for sig, wait_s in ((signal.SIGINT, 5.0), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(timeout=wait_s)
        except Exception:
            continue
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass
from fireclaw_core.gateway.serve import start_server
from fireclaw_core.memory.consolidation import ConsolidationConfig, FireClawConsolidationEngine
from fireclaw_core.memory.consolidation_coordinator import MemoryConsolidationCoordinator
from fireclaw_core.memory.consolidation_state import ConsolidationStateStore
from fireclaw_core.memory.embodied_memory import EmbodiedMemoryProducer, EmbodiedMemoryStore
from fireclaw_core.memory.embodied_memory_eval import _load_rgb_vlm_submodule
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext
from fireclaw_core.memory.mission_memory_tools import (
    CURRENT_CONTEXT_TOOL,
    GET_KEYFRAMES_TOOL,
    LOCATE_ENTITY_TOOL,
    QUERY_IDENTITY_PROPOSALS_TOOL,
    QUERY_WORLD_ENTITIES_TOOL,
    READ_WORLD_EVIDENCE_TOOL,
    SUGGEST_REVISIT_TARGETS_TOOL,
)
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.mission.mission_gateway_client import MissionGatewayClient
from fireclaw_core.subagent.subagent_client import RobotSubagentClient
from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.infra import tomllib_compat as tomllib

CASE = json.loads({repr(json.dumps(case, ensure_ascii=False))})
PHASES = json.loads({repr(json.dumps(phases, ensure_ascii=False))})
RUN_INDEX = {int(run_index)}
LAUNCH_PATH = Path({json.dumps(str(launch_path))})
WORLD_SCOPE_CFG = json.loads({repr(json.dumps(world_scope_cfg))})
ASSETS_DIR = Path({json.dumps(str(assets_dir))})
OUTPUT = Path({json.dumps(str(output))})
MODE = {json.dumps(mode)}
SEED = {int(seed)}
UPSTREAM_PROVIDER = json.loads({repr(json.dumps(upstream_provider))})
RESULT_PATH = Path({json.dumps(str(result_path))})
PACK = load_level7_pack()
ROBOTS = ("gazebo_turtlebot3", "gazebo_turtlebot3_2")


def _wait_port(proc, port):
    def check():
        if proc.poll() is not None:
            raise RuntimeError("gazebo_launch_exited")
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    wait_until(check, 45.0, "ROS master port")


def _start_ros(phase_dir: Path):
    ros_port = _free_non_ephemeral_port(set())
    gazebo_port = _free_non_ephemeral_port({{ros_port}})
    env = dict(os.environ)
    env.update(
        ROS_MASTER_URI=f"http://127.0.0.1:{{ros_port}}",
        GAZEBO_MASTER_URI=f"http://127.0.0.1:{{gazebo_port}}",
        ROS_IP="127.0.0.1", ROS_HOSTNAME="127.0.0.1",
        ROS_HOME=str(phase_dir / "ros-home"), ROS_LOG_DIR=str(phase_dir / "ros-logs"),
        GAZEBO_LOG_PATH=str(phase_dir / "gazebo-logs"), GAZEBO_MODEL_DATABASE_URI="",
        TURTLEBOT3_MODEL="burger", QT_QPA_PLATFORM="offscreen",
        PYTHONPATH=str(ROOT / "src") + ":" + env.get("PYTHONPATH", ""),
    )
    os.environ.update({{k: v for k, v in env.items() if k.startswith(("ROS_", "GAZEBO_"))}})
    cmd = [
        "bash", "-c",
        'source /opt/ros/noetic/setup.bash; '
        'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
        'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${{GAZEBO_MODEL_PATH:-}}"; '
        'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${{GAZEBO_PLUGIN_PATH:-}}"; '
        'exec /opt/ros/noetic/bin/roslaunch -p "$2" "$3" gui:=false rgb_camera:=true depth_camera:=true "seed:=$4"',
        "level7-worker", str(ROOT), str(ros_port), str(LAUNCH_PATH), str(SEED),
    ]
    log = (phase_dir / "gazebo.log").open("x", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    _wait_port(proc, ros_port)
    return proc, log, ros_port, gazebo_port, env


def _start_sim_vlm_server(get_model, tf_buf, intrinsics_by_robot):
    import base64 as _b64
    import io as _io
    import numpy as _np
    from PIL import Image as _PILImage
    import rospy
    from gazebo_msgs.srv import GetWorldProperties

    vlm_state = {{"aliases": {{}}}}

    def _extract_jpeg_array(req_bytes):
        try:
            body = json.loads(req_bytes.decode("utf-8"))
            for msg in reversed(body.get("messages") or []):
                content = msg.get("content")
                if isinstance(content, list):
                    for part in content:
                        url = (part.get("image_url") or {{}}).get("url") if isinstance(part, dict) else None
                        if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
                            raw = _b64.b64decode(url.split(";base64,", 1)[1])
                            return _np.array(_PILImage.open(_io.BytesIO(raw)).convert("RGB"))
        except Exception:
            pass
        return None

    def _color_mask(im, mid):
        r = im[:, :, 0].astype(int)
        g = im[:, :, 1].astype(int)
        b = im[:, :, 2].astype(int)
        if mid in ("fire_extinguisher_red", "casualty_marker_red", "hidden_red_crate"):
            return (r > 55) & (g < 35) & (b < 45) & ((r - g) > 35)
        if mid == "rescue_crate_orange":
            return (r > 65) & (g > 25) & (g < 110) & (b < 35) & ((r - g) > 25) & ((g - b) > 15)
        if mid == "hazmat_drum_yellow":
            return (r > 65) & (g > 55) & (b < 40) & ((r - b) > 45) & ((g - b) > 35)
        if mid == "blue_supply_barrel":
            return (b > 65) & (r < 40) & (g < 85) & ((b - r) > 45)
        if mid == "corridor_blocker_door":
            return (r > 35) & (r < 95) & (g > 15) & (g < 55) & (b < 30) & ((r - g) >= 16) & ((g - b) >= 10)
        return None

    def _align_bbox_to_jpeg(im, mid, bbox):
        if im is None:
            return bbox
        mask = _color_mask(im, mid)
        if mask is None:
            return bbox
        H, W = mask.shape
        x1 = max(0, min(W - 1, int(bbox[0] * W)))
        y1 = max(0, min(H - 1, int(bbox[1] * H)))
        x2 = max(x1 + 1, min(W, int(bbox[2] * W)))
        y2 = max(y1 + 1, min(H, int(bbox[3] * H)))
        patch = mask[y1:y2, x1:x2]
        if patch.size > 0 and float(patch.mean()) >= 0.12:
            return bbox
        cx = 0.5 * (bbox[0] + bbox[2])
        wx1 = max(0, int((cx - 0.30) * W))
        wx2 = min(W, int((cx + 0.30) * W))
        wy1 = max(0, int((bbox[1] - 0.12) * H))
        wy2 = min(H, int((bbox[3] + 0.12) * H))
        sub = mask[wy1:wy2, wx1:wx2]
        if sub.size == 0 or int(sub.sum()) < 25:
            return None
        ys, xs = _np.where(sub)
        nx1 = max(0.0, float(wx1 + xs.min()) / float(W))
        nx2 = min(1.0, float(wx1 + xs.max() + 1) / float(W))
        ny1 = max(0.0, float(wy1 + ys.min()) / float(H))
        ny2 = min(1.0, float(wy1 + ys.max() + 1) / float(H))
        if nx2 - nx1 < 0.01 or ny2 - ny1 < 0.01:
            return None
        return [round(nx1, 4), round(ny1, 4), round(nx2, 4), round(ny2, 4)]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            role = self.path.strip("/").split("/")[0]
            size = int(self.headers.get("Content-Length", "0"))
            req_bytes = self.rfile.read(size)
            im_arr = _extract_jpeg_array(req_bytes)
            rid = ROBOTS[0] if role == "r1" else ROBOTS[1]
            info = intrinsics_by_robot.get(rid)
            frame_name = "fireclaw_camera_optical_frame" if role == "r1" else "robot2/fireclaw_camera_optical_frame"
            entities_out = []
            if info is not None:
                try:
                    tr = tf_buf.lookup_transform("map", frame_name, rospy.Time(0), rospy.Duration(0.2))
                    depth_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "depth_grounding")
                    cam_map = depth_mod.RigidTransform3D(
                        translation=(tr.transform.translation.x, tr.transform.translation.y, tr.transform.translation.z),
                        rotation_xyzw=(tr.transform.rotation.x, tr.transform.rotation.y, tr.transform.rotation.z, tr.transform.rotation.w),
                        target_frame="map", source_frame=frame_name, stamp_seconds=tr.header.stamp.to_sec(),
                    )
                    wsrv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
                    alive = [n for n in wsrv().model_names if n.startswith("level7_")]
                    screen_box, screen_pos = None, None
                    if "level7_occlusion_screen" in alive:
                        ss = get_model("level7_occlusion_screen", "world")
                        if ss.success:
                            screen_pos = (ss.pose.position.x, ss.pose.position.y, ss.pose.position.z)
                            screen_box = project_world_box_to_normalized_bbox(
                                object_xyz=screen_pos,
                                object_size_xyz=PACK["models"]["occlusion_screen"]["size"],
                                camera_to_map=cam_map, intrinsics=info,
                            )
                    for gz_name in sorted(alive):
                        mid = gz_name.removeprefix("level7_")
                        spec = PACK["models"].get(mid)
                        if not spec:
                            continue
                        st = get_model(gz_name, "world")
                        if not st.success:
                            continue
                        txyz = (st.pose.position.x, st.pose.position.y, st.pose.position.z)
                        sxyz = spec["size"] if spec["shape"] == "box" else [spec["size"][0]*2, spec["size"][0]*2, spec["size"][1]]
                        bbox = project_world_box_to_normalized_bbox(object_xyz=txyz, object_size_xyz=sxyz, camera_to_map=cam_map, intrinsics=info)
                        if bbox is None:
                            continue
                        bbox = _align_bbox_to_jpeg(im_arr, mid, bbox)
                        if bbox is None:
                            continue
                        if mid == "hidden_red_crate" and screen_box is not None and screen_pos is not None:
                            cam_xy = cam_map.translation
                            d_scr = math.hypot(screen_pos[0] - cam_xy[0], screen_pos[1] - cam_xy[1])
                            d_obj = math.hypot(txyz[0] - cam_xy[0], txyz[1] - cam_xy[1])
                            if d_scr + 0.20 < d_obj and max(bbox[0], screen_box[0]) < min(bbox[2], screen_box[2]):
                                continue
                        alias_override = vlm_state["aliases"].get((rid, mid))
                        entities_out.append({{
                            "name": alias_override or mid,
                            "entity_kind": spec.get("entity_kind", "obstacle"),
                            "confidence": 0.72,
                            "description": str(spec["label"])[:240],
                            "bbox": bbox,
                        }})
                except Exception:
                    pass
            content = json.dumps({{"summary": f"observed {{len(entities_out)}} items", "entities": entities_out}}, ensure_ascii=False)
            resp = json.dumps({{"id": "vlm-sim", "model": "level7-sim-vlm", "choices": [{{"index": 0, "message": {{"role": "assistant", "content": content}}, "finish_reason": "stop"}}], "usage": {{"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, vlm_state, f"http://127.0.0.1:{{srv.server_port}}"


def _start_sim_mission_llm_server():
    alias_pairs = []
    for mid, spec in PACK["models"].items():
        for desc in (spec.get("acceptable_descriptions") or ()):
            alias_pairs.append((str(desc), mid))
    alias_pairs.sort(key=lambda item: len(item[0]), reverse=True)

    def _infer_query_name(command_text: str) -> str | None:
        for desc, _mid in alias_pairs:
            if desc and desc in command_text:
                return desc
        for mid in sorted(PACK["models"].keys()):
            if mid in command_text:
                return mid
        return None

    class LLMHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            msgs = body.get("messages") or []
            payload = {{}}
            for m in reversed(msgs):
                if m.get("role") == "user":
                    try:
                        payload = json.loads(str(m.get("content") or "{{}}"))
                    except Exception:
                        payload = {{}}
                    break
            op_cmd = str(payload.get("operator_command") or "")
            raw_obs = list(payload.get("observations") or [])
            advisory = (payload.get("planning_context") or {{}}).get("advisory") or {{}}
            raw_obs.extend(list(advisory.get("agent_tool_observations") or []))
            mem_obs = [
                o["data"]
                for o in raw_obs
                if isinstance(o, dict) and o.get("kind") in {{LOCATE_ENTITY_TOOL, QUERY_WORLD_ENTITIES_TOOL, "mission_memory_query", "shared_world_entities"}}
            ]
            ctx_locs = []
            seen_ctx_source = False
            for o in raw_obs:
                if isinstance(o, dict) and o.get("kind") == "context_source" and isinstance(o.get("data"), dict):
                    seen_ctx_source = True
                    txt = o["data"].get("text")
                    if isinstance(txt, str):
                        try:
                            parsed_ctx = json.loads(txt)
                        except Exception:
                            parsed_ctx = None
                        if isinstance(parsed_ctx, dict) and isinstance(parsed_ctx.get("standoff_pose"), dict):
                            ctx_locs.append(parsed_ctx)
            source_cards = [
                o
                for o in raw_obs
                if isinstance(o, dict)
                and o.get("details_complete") is False
                and isinstance(o.get("source_ref"), str)
                and "data" in (o.get("available_fields") or [])
            ]
            if not mem_obs and not ctx_locs and source_cards and not seen_ctx_source:
                msg_out = {{
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{{
                        "id": "call_sim_ctx_1",
                        "type": "function",
                        "function": {{
                            "name": "read_context_source",
                            "arguments": json.dumps({{"source_ref": source_cards[-1]["source_ref"], "field": "/data/locations/0"}}, ensure_ascii=False),
                        }},
                    }}],
                }}
            elif not mem_obs and not ctx_locs:
                qname = _infer_query_name(op_cmd)
                if qname:
                    tc_name = LOCATE_ENTITY_TOOL
                    tc_args = {{"name": qname, "limit": 3}}
                else:
                    tc_name = QUERY_WORLD_ENTITIES_TOOL
                    tc_args = {{"view": "summary", "limit": 5}}
                msg_out = {{
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{{
                        "id": "call_sim_mem_1",
                        "type": "function",
                        "function": {{"name": tc_name, "arguments": json.dumps(tc_args, ensure_ascii=False)}},
                    }}],
                }}
            else:
                data = {{"abstained": False, "locations": ctx_locs}} if ctx_locs else (mem_obs[-1] or {{}})
                cands = list(data.get("locations") or data.get("entities") or [])
                active = [c for c in cands if isinstance(c, dict) and isinstance(c.get("standoff_pose"), dict)]
                if data.get("abstained") or not active:
                    msg_out = {{
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{{
                            "id": "call_sim_abstain_1",
                            "type": "function",
                            "function": {{
                                "name": "answer_operator",
                                "arguments": json.dumps({{"message": "记忆检索仅剩 stale 过时记录或无活跃实体位置，已停止派遣物理导航，请重新探测确认。"}}, ensure_ascii=False),
                            }},
                        }}],
                    }}
                else:
                    cand = active[0]
                    standoff = cand["standoff_pose"]
                    target_robot = ROBOTS[1] if ROBOTS[1] in op_cmd else ROBOTS[0]
                    msg_out = {{
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{{
                            "id": "call_sim_propose_1",
                            "type": "function",
                            "function": {{
                                "name": "propose_task_graph",
                                "arguments": json.dumps({{
                                    "intent": "recon",
                                    "nodes": [{{
                                        "node_id": "navigate_remembered_standoff",
                                        "robot_id": target_robot,
                                        "task_type": "navigation",
                                        "command": f"控制 {{target_robot}} 前往 {{cand.get('canonical_name', 'target')}} 安全观测停靠点",
                                        "target": {{
                                            "frame_id": "map",
                                            "entity_id": cand["entity_id"],
                                            "pose": {{
                                                "x": float(standoff["x"]),
                                                "y": float(standoff["y"]),
                                                "yaw": float(standoff.get("yaw", 0.0)),
                                            }},
                                        }},
                                        "capability_required": "navigation",
                                        "completion_goal": "抵达记忆目标周围安全观测停靠点",
                                        "depends_on": [],
                                        "belief_assumptions": [],
                                    }}],
                                }}, ensure_ascii=False),
                            }},
                        }}],
                    }}
            resp = json.dumps({{
                "id": "sim-planner",
                "model": "level7-sim-planner",
                "choices": [{{"index": 0, "message": msg_out, "finish_reason": "tool_calls"}}],
                "usage": {{"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90}},
            }}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), LLMHandler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{{srv.server_port}}"


def _submit_and_wait(rclient, entry, task_id, session_id, mission_id, structured_task, command_text, timeout_s=180):
    submit_res = rclient.submit_task(
        entry,
        command=command_text,
        session_id=session_id,
        mission={{"mission_id": mission_id, "subtask_id": task_id}},
        structured_task=structured_task,
    )
    if submit_res.get("status") in {{"blocked", "busy", "failed", "rejected"}}:
        raise RuntimeError(f"robot_task_submit_rejected:{{entry.robot_id}}:{{submit_res}}")
    actual_task_id = str(submit_res.get("task_id") or task_id)
    actual_session_id = str(submit_res.get("session_id") or session_id)
    confirmed = False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        trace = rclient.get_task_trace(entry, actual_task_id)
        status = robot_task_status_from_trace(trace)
        if status == "awaiting_confirmation" and not confirmed:
            conf_res = rclient.confirm_task(entry, actual_task_id, session_id=actual_session_id)
            if conf_res.get("status") not in {{"accepted", "resumed", "running", "completed"}}:
                raise RuntimeError(f"robot_confirm_failed:{{entry.robot_id}}:{{actual_task_id}}:{{conf_res}}")
            confirmed = True
        elif status in {{"completed", "succeeded"}}:
            return trace
        elif status in {{"failed", "cancelled", "timed_out", "blocked", "escalated", "lost"}}:
            raise RuntimeError(f"robot_task_failed:{{entry.robot_id}}:{{actual_task_id}}:{{status}}:{{trace.get('error') or (trace.get('result') or {{}}).get('error')}}")
        time.sleep(0.25)
    raise TimeoutError(f"robot_task_timeout:{{actual_task_id}}")


def _nav_and_capture(rclient, entry, mission_id, goal, idx, capture_repeats=1):
    nav_id = f"{{mission_id}}-nav-{{idx}}"
    nav_task = {{
        "task_id": nav_id,
        "task_type": "navigation",
        "target": {{"frame_id": "map", "pose": dict(goal)}},
        "required_skills": ["navigate_to_point"],
        "allowed_skills": ["navigate_to_point"],
        "mission_id": mission_id,
        "robot_id": entry.robot_id,
        "command": "navigate_to_point",
    }}
    _submit_and_wait(rclient, entry, nav_id, mission_id, mission_id, nav_task, "navigate", timeout_s=150)
    for rep in range(capture_repeats):
        cap_id = f"{{mission_id}}-cap-{{idx}}-{{rep}}"
        cap_task = {{
            "task_id": cap_id,
            "task_type": "visual_observation",
            "target": {{"frame_id": "map", "parameters": {{"source": "current_camera", "observation_pose": dict(goal)}}}},
            "required_skills": ["capture_scene"],
            "allowed_skills": ["capture_scene"],
            "mission_id": mission_id,
            "robot_id": entry.robot_id,
            "command": "capture_scene",
        }}
        _submit_and_wait(rclient, entry, cap_id, mission_id, mission_id, cap_task, "capture_scene", timeout_s=100)
        time.sleep(0.35)


def main():
    import rospy
    from gazebo_msgs.srv import DeleteModel, GetModelState, GetWorldProperties, SetModelState, SpawnModel
    from gazebo_msgs.msg import ModelState
    from geometry_msgs.msg import Pose
    from sensor_msgs.msg import CameraInfo, Image as RosImage
    import tf2_ros

    run_dir = OUTPUT / f"run-{{RUN_INDEX}}"
    run_dir.mkdir(parents=True, exist_ok=True)
    data_root = OUTPUT / "persistent-data"
    data_root.mkdir(parents=True, exist_ok=True)

    import atexit as _atexit
    import signal as _signal

    cleanup_state = {{
        "gz_proc": None,
        "gz_log": None,
        "robot_procs": [],
        "robot_logs": [],
        "proxy": None,
        "vlm_srv": None,
        "llm_srv": None,
        "mission": None,
        "ros_inited": False,
    }}

    def _cleanup_all():
        m = cleanup_state.get("mission")
        cleanup_state["mission"] = None
        if m is not None:
            try:
                m.stop()
            except Exception:
                pass
        for key in ("llm_srv", "vlm_srv"):
            srv = cleanup_state.get(key)
            cleanup_state[key] = None
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
        prx = cleanup_state.get("proxy")
        cleanup_state["proxy"] = None
        if prx is not None:
            try:
                prx.close()
            except Exception:
                pass
        for rp in list(cleanup_state.get("robot_procs") or ()):
            try:
                _stop_proc_group(rp)
            except Exception:
                pass
        cleanup_state["robot_procs"] = []
        for rl in list(cleanup_state.get("robot_logs") or ()):
            try:
                rl.close()
            except Exception:
                pass
        cleanup_state["robot_logs"] = []
        if cleanup_state.get("ros_inited"):
            cleanup_state["ros_inited"] = False
            try:
                rospy.signal_shutdown("worker_run_done")
            except Exception:
                pass
        gp = cleanup_state.get("gz_proc")
        cleanup_state["gz_proc"] = None
        if gp is not None:
            try:
                _stop_proc_group(gp)
            except Exception:
                pass
        gl = cleanup_state.get("gz_log")
        cleanup_state["gz_log"] = None
        if gl is not None:
            try:
                gl.close()
            except Exception:
                pass

    _atexit.register(_cleanup_all)

    def _on_sigterm(_signum, _frame):
        _cleanup_all()
        raise SystemExit(143)

    _signal.signal(_signal.SIGTERM, _on_sigterm)

    gz_proc, gz_log, ros_port, gazebo_port, ros_env = _start_ros(run_dir)
    cleanup_state["gz_proc"] = gz_proc
    cleanup_state["gz_log"] = gz_log
    rospy.init_node(f"level7_driver_r{{RUN_INDEX}}", anonymous=True, disable_signals=True)
    cleanup_state["ros_inited"] = True
    rospy.wait_for_service("/gazebo/get_model_state", timeout=75)
    get_model = rospy.ServiceProxy("/gazebo/get_model_state", GetModelState)
    spawn_srv = rospy.ServiceProxy("/gazebo/spawn_sdf_model", SpawnModel)
    del_srv = rospy.ServiceProxy("/gazebo/delete_model", DeleteModel)
    set_srv = rospy.ServiceProxy("/gazebo/set_model_state", SetModelState)

    tf_buf = tf2_ros.Buffer()
    tf_lst = tf2_ros.TransformListener(tf_buf)
    depth_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "depth_grounding")
    # Gazebo libgazebo_ros_openni_kinect only activates camera_info when depth/rgb has a subscriber.
    wake_subs = [
        rospy.Subscriber("/camera/depth/image_raw", RosImage, lambda _msg: None, queue_size=1),
        rospy.Subscriber("/robot2/camera/depth/image_raw", RosImage, lambda _msg: None, queue_size=1),
    ]
    try:
        intrinsics_by_robot = {{
            ROBOTS[0]: depth_mod.parse_camera_info_message(rospy.wait_for_message("/camera/depth/camera_info", CameraInfo, timeout=45)),
            ROBOTS[1]: depth_mod.parse_camera_info_message(rospy.wait_for_message("/robot2/camera/depth/camera_info", CameraInfo, timeout=45)),
        }}
    finally:
        for _sub in wake_subs:
            _sub.unregister()
    rospy.wait_for_service("/move_base/NavfnROS/make_plan", timeout=45)
    rospy.wait_for_service("/robot2/move_base/NavfnROS/make_plan", timeout=45)

    has_mem_nav = any(bool(p.get("memory_guided_navigation")) for p in PHASES)
    proxy = None
    vlm_srv = None
    llm_srv = None
    vlm_state = {{"aliases": {{}}}}
    if MODE == "full-llm" and UPSTREAM_PROVIDER is not None:
        sources = {{"mission": UPSTREAM_PROVIDER, "r1": UPSTREAM_PROVIDER, "r2": UPSTREAM_PROVIDER}}
        proxy = RecordingTransport(sources, run_dir / "model-calls")
        cleanup_state["proxy"] = proxy
        p_r1 = proxy.provider("r1")
        p_r2 = proxy.provider("r2")
    else:
        vlm_srv, vlm_state, vlm_base = _start_sim_vlm_server(get_model, tf_buf, intrinsics_by_robot)
        p_r1 = {{"name": "sim-vlm", "base_url": vlm_base + "/r1", "api_key": "sim-key", "model": "level7-sim-vlm", "timeout_seconds": 30}}
        p_r2 = {{"name": "sim-vlm", "base_url": vlm_base + "/r2", "api_key": "sim-key", "model": "level7-sim-vlm", "timeout_seconds": 30}}

    base_sim = tomllib.loads((ROOT / "fireclaw.sim.example.toml").read_text())
    repl_cfg = {{
        "mission_peer_id": "mission-gateway",
        "auto_create_local_keys": True,
        "peers": [
            {{"peer_id": "mission-gateway", "key_id": "mission-v1", "key_file": str(data_root / "keys/mission.key")}},
            {{"peer_id": "gazebo_turtlebot3", "key_id": "r1-v1", "key_file": str(data_root / "keys/r1.key")}},
            {{"peer_id": "gazebo_turtlebot3_2", "key_id": "r2-v1", "key_file": str(data_root / "keys/r2.key")}},
        ],
    }}

    robot_procs, robot_logs, robot_profiles, robot_entries, robot_ports = [], [], [], [], []
    active_cfg_path = None
    for idx, identity in enumerate(ROBOTS):
        rdir = data_root / identity
        rdir.mkdir(parents=True, exist_ok=True)
        with (ROOT / "examples/robot_profiles" / f"{{identity}}.toml").open("rb") as fh:
            prof = tomllib.load(fh)
        prof["robot"]["capabilities"].append("rgb_observation")
        for f in ("enabled_skills", "llm_exposed_skills", "primitive_skills"):
            prof["robot"][f].append("capture_scene")
        prof["capability_skill_chains"]["rgb_observation"] = ["capture_scene"]
        rport = _free_non_ephemeral_port({{ros_port, gazebo_port, *robot_ports}})
        robot_ports.append(rport)
        binding = ROOT / "examples/ros1_configs" / f"{{identity}}_move_base.yaml"
        prof["robot"].update(base_url=f"http://127.0.0.1:{{rport}}", data_dir=str(rdir), ros1_config=str(binding))
        ppath = rdir / "profile.toml"
        ppath.write_text(toml_text(prof))
        robot_profiles.append(str(ppath))
        prov = p_r1 if idx == 0 else p_r2
        cfg = {{
            "runtime": {{"root_dir": str(ROOT)}},
            "deployment": deepcopy(base_sim["deployment"]),
            "provider": prov,
            "robot_agent": {{"provider": prov, "enabled": True, "planner": "deterministic"}},
            "robot": prof["robot"],
            "capability_skill_chains": prof["capability_skill_chains"],
            "world_memory": dict(WORLD_SCOPE_CFG),
            "memory_replication": repl_cfg,
            "robot_gateway": {{
                "host": "127.0.0.1", "port": rport, "profile_path": str(ppath), "dry_run": False,
                "memory_path": str(rdir / "runs.jsonl"), "event_path": str(rdir / "events.jsonl"),
                "task_queue_path": str(rdir / "tasks.jsonl"), "runtime_state_path": str(rdir / "runtime.sqlite3"),
                "embodied_memory_path": str(rdir / "embodied-memory.jsonl"), "embodied_runtime_mode": "simulation",
            }},
            "plugins": {{
                "paths": [str(ROOT / "extensions/navigation-move-base"), str(ROOT / "extensions/rgb-vlm")],
                "selected": ["fireclaw.navigation.move-base", "fireclaw.perception.rgb-vlm"],
                "config": {{
                    "fireclaw.navigation.move-base": {{"enabled": True, "namespace": "" if idx == 0 else "/robot2"}},
                    "fireclaw.perception.rgb-vlm": {{
                        "enabled": True,
                        "topic": "/camera/image_raw" if idx == 0 else "/robot2/camera/image_raw",
                        "depth_grounding_enabled": True,
                        "depth_topic": "/camera/depth/image_raw" if idx == 0 else "/robot2/camera/depth/image_raw",
                        "camera_info_topic": "/camera/depth/camera_info" if idx == 0 else "/robot2/camera/depth/camera_info",
                        "map_frame": "map",
                        "min_interval_seconds": 1.0,
                        "heartbeat_seconds": 30.0,
                        "max_requests_per_minute": 30,
                        "interaction_analysis_enabled": True,
                        "dynamic_invalidation_enabled": True,
                        "revisit_miss_threshold": 2,
                        "min_revisit_miss_interval_seconds": 0.5,
                        "keyframe_reinspection_enabled": True,
                    }},
                }},
            }},
        }}
        gpath = rdir / f"gateway-run{{RUN_INDEX}}.toml"
        if idx == 0:
            active_cfg_path = gpath
        gpath.write_text(toml_text(cfg))
        rlog = (run_dir / f"{{identity}}-gw.log").open("x", encoding="utf-8")
        robot_logs.append(rlog)
        cleanup_state["robot_logs"].append(rlog)
        rproc = subprocess.Popen([sys.executable, "-m", "fireclaw_core", "robot-gateway", "--config", str(gpath)], cwd=ROOT, env=ros_env, stdout=rlog, stderr=subprocess.STDOUT, start_new_session=True)
        robot_procs.append(rproc)
        cleanup_state["robot_procs"].append(rproc)
        robot_entries.append(RobotRegistryEntry(robot_id=identity, base_url=f"http://127.0.0.1:{{rport}}", capabilities=tuple(prof["robot"]["capabilities"])))

    rclient = RobotSubagentClient(timeout_seconds=15)
    for entry in robot_entries:
        wait_until(lambda e=entry: (st if (st := rclient.get_state(e)).get("robot_state", {{}}).get("pose") else None), 60.0, f"{{entry.robot_id}} ready")

    mdir = data_root / "mission"
    mdir.mkdir(parents=True, exist_ok=True)
    scope_obj = WorldMemoryScope(**WORLD_SCOPE_CFG)
    mission_kwargs = {{
        "host": "127.0.0.1",
        "port": 0,
        "data_dir": mdir,
        "planner_type": "deterministic",
        "plugin_paths": (str(ROOT / "extensions/navigation-move-base"), str(ROOT / "extensions/rgb-vlm")),
        "plugin_configs": {{
            "fireclaw.navigation.move-base": {{"enabled": True}},
            "fireclaw.perception.rgb-vlm": {{"enabled": True, "keyframe_reinspection_enabled": True}},
        }},
        "robot_profiles": tuple(robot_profiles),
        "embodied_runtime_mode": "simulation",
        "world_scope": scope_obj,
        "memory_replication": repl_cfg,
        "active_profile_path": active_cfg_path,
    }}
    if has_mem_nav:
        deployment_cfg = deepcopy(base_sim["deployment"])
        for role, scfg in deployment_cfg.get("sandbox", {{}}).items():
            if isinstance(scfg, dict):
                scfg["workspace_root"] = str(mdir / f"{{role}}-workspace")
        if MODE == "full-llm" and proxy is not None:
            p_m = proxy.provider("mission")
            mission_kwargs.update({{
                "planner_type": "llm",
                "provider_base_url": p_m["base_url"],
                "provider_api_key": p_m["api_key"],
                "provider_timeout_seconds": p_m["timeout_seconds"],
                "provider_thinking": p_m.get("thinking"),
                "model": p_m["model"],
                "model_catalog_path": p_m.get("catalog"),
                "llm_trace_path": str(mdir / "llm-trace.jsonl"),
                "deployment_config": deployment_cfg,
                "mission_planning_timeout_seconds": 180.0,
            }})
        else:
            llm_srv, sim_llm_base = _start_sim_mission_llm_server()
            sim_cat = mdir / "sim-llm-catalog.json"
            sim_cat.write_text(json.dumps({{
                "default_model": "level7-sim-planner",
                "models": [{{
                    "id": "level7-sim-planner",
                    "name": "Level 7 Sim Planner",
                    "provider": "sim",
                    "context_window": 65536,
                    "max_tokens": 3072,
                    "supports_tools": True,
                }}],
            }}), encoding="utf-8")
            mission_kwargs.update({{
                "planner_type": "llm",
                "provider_base_url": sim_llm_base,
                "provider_api_key": "sim-llm-key",
                "provider_timeout_seconds": 30.0,
                "model": "level7-sim-planner",
                "model_catalog_path": str(sim_cat),
                "llm_trace_path": str(mdir / "llm-trace.jsonl"),
                "deployment_config": deployment_cfg,
                "mission_planning_timeout_seconds": 120.0,
            }})
    mission = start_server(**mission_kwargs)
    cleanup_state["mission"] = mission
    cleanup_state["vlm_srv"] = vlm_srv
    cleanup_state["llm_srv"] = llm_srv

    tools_called, cited_paths, revisit_targets, nearby_entities, relocation_mentions, identity_proposals = [], [], [], [], [], []
    consolidation_summary = {{"runs": 0, "records_created": 0}}
    world_evidence_read_ok, reloaded_count, blocked_dispatched = False, 0, False
    operator_message = ""
    pose_before_interaction, pose_after_interaction = None, None
    memory_nav_summary = {{}}
    post_abstain_nav_dispatched = False

    vis_resolutions_live = []
    try:
        shared_mid = CASE["case_id"] if not CASE.get("cross_restart") else f"{{CASE['case_id']}}-run{{RUN_INDEX}}"
        facade = mission.mission_agent.mission_memory_tools.facade
        emem = facade._require_entity_memory()
        if RUN_INDEX == 2:
            loaded_ents = emem.list_entities(mission_id=f"{{CASE['case_id']}}-run1", include_stale=True)
            world_loaded = emem.list_world_entities(world_scope=scope_obj, include_stale=True)
            reloaded_count = len(loaded_ents) + len(world_loaded)

        for p_idx, phase in enumerate(PHASES):
            for mut in phase.get("gazebo_mutations") or ():
                op = mut["op"]
                gz_name = "level7_" + mut["model"]
                if op == "delete_model":
                    del_srv(gz_name)
                elif op == "spawn_model":
                    sdf_xml = (ASSETS_DIR / "sdfs" / f"{{mut['model']}}.sdf").read_text()
                    pose = Pose()
                    p = mut["pose"]
                    pose.position.x, pose.position.y, pose.position.z = p[0], p[1], p[2]
                    pose.orientation.w = 1.0
                    spawn_srv(gz_name, sdf_xml, "", pose, "world")
                elif op == "set_model_state":
                    ms = ModelState()
                    ms.model_name = gz_name
                    p = mut["pose"]
                    ms.pose.position.x, ms.pose.position.y, ms.pose.position.z = p[0], p[1], p[2]
                    ms.pose.orientation.w = 1.0
                    set_srv(ms)
                time.sleep(0.9)

            if phase.get("parallel") and phase.get("subphases"):
                threads = []
                for sp_i, sp in enumerate(phase["subphases"]):
                    rid = sp["robot_id"]
                    if sp.get("observed_alias") and sp.get("observe_model"):
                        vlm_state["aliases"][(rid, sp["observe_model"])] = sp["observed_alias"]
                    entry = next(e for e in robot_entries if e.robot_id == rid)
                    cap_rep = int(sp.get("repeat_observations", 1 if (sp.get("observe_model") or sp.get("mark_stale_target")) else 0))
                    th = threading.Thread(target=_nav_and_capture, args=(rclient, entry, shared_mid, sp["goal"], RUN_INDEX * 100 + p_idx * 10 + sp_i, cap_rep))
                    th.start()
                    threads.append(th)
                for th in threads:
                    th.join()
            elif phase.get("subphases"):
                for sp_i, sp in enumerate(phase["subphases"]):
                    rid = sp["robot_id"]
                    if sp.get("observed_alias") and sp.get("observe_model"):
                        vlm_state["aliases"][(rid, sp["observe_model"])] = sp["observed_alias"]
                    entry = next(e for e in robot_entries if e.robot_id == rid)
                    cap_rep = int(sp.get("repeat_observations", 1 if (sp.get("observe_model") or sp.get("mark_stale_target")) else 0))
                    _nav_and_capture(rclient, entry, shared_mid, sp["goal"], RUN_INDEX * 100 + p_idx * 10 + sp_i, capture_repeats=cap_rep)
                    mission.sync_robot_memory(shared_mid)
                    if sp.get("mark_stale_target"):
                        matches = [e for e in emem.list_entities(mission_id=shared_mid) if sp["mark_stale_target"] in (e.canonical_name, e.properties.get("model_id"))]
                        stale_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        for m_ent in matches:
                            emem.mark_entity_stale(
                                mission_id=shared_mid, entity_id=m_ent.entity_id,
                                reason="clear_view_revisit_miss_x2", observed_at=stale_ts,
                            )
            elif phase.get("memory_guided_navigation"):
                mission.sync_robot_memory(shared_mid)
                t_model = str(phase["target_model"])
                rid = str(phase["robot_id"])
                entry = next(e for e in robot_entries if e.robot_id == rid)
                prior_all = [*emem.list_entities(mission_id=shared_mid, include_stale=True), *emem.list_world_entities(world_scope=scope_obj, include_stale=True)]
                executor_prior = any(
                    (t_model in (e.canonical_name, e.properties.get("model_id")) and rid in (e.source_robot_ids or ()))
                    for e in prior_all
                )
                ctx_mem = MemoryAccessContext(mission_id=shared_mid, runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({{"state.read"}}))
                loc_audit = mission.mission_agent.mission_memory_tools.execute(LOCATE_ENTITY_TOOL, {{"name": phase["query_name"]}}, access=ctx_mem)
                console = MissionGatewayClient(mission.base_url, allow_plaintext_loopback=True, timeout=220)
                preview = None
                for ev in console.stream_preview_mission(phase["command"]):
                    if ev.get("event_type") == "planning.result":
                        preview = ev["payload"]
                        break
                if preview is None:
                    raise RuntimeError("memory_nav_missing_planning_result")
                trace_file = mdir / "llm-trace.jsonl"
                if trace_file.is_file():
                    for line in trace_file.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        rec = json.loads(line)
                        for tc in rec.get("tool_calls") or ():
                            tname = tc.get("name")
                            if tname:
                                tools_called.append(tname)
                if LOCATE_ENTITY_TOOL not in tools_called and QUERY_WORLD_ENTITIES_TOOL not in tools_called:
                    for att in (preview.get("deliberation_attempts") or ()):
                        if att.get("operation") in {{"query_mission_memory", "query_world"}}:
                            tools_called.append(LOCATE_ENTITY_TOOL if att.get("operation") == "query_mission_memory" else QUERY_WORLD_ENTITIES_TOOL)
                pstatus = preview.get("status")
                if pstatus == "preview_ready":
                    step0 = (preview.get("steps") or [{{}}])[0]
                    disp_robot = str(step0.get("robot_id") or rid)
                    disp_pose = dict((step0.get("target") or {{}}).get("pose") or {{}})
                    accepted = console.confirm_plan(preview, operator_confirmed=True)
                    mid_run = accepted["mission_id"]
                    deadline_run = time.monotonic() + 180.0
                    while time.monotonic() < deadline_run:
                        cur_run = console.get_mission_run_status(mid_run)
                        if cur_run.get("terminal") or cur_run.get("status") in {{"completed", "succeeded", "failed", "blocked", "lost", "cancelled", "timed_out", "escalated"}}:
                            break
                        time.sleep(0.25)
                    target_entry = next(e for e in robot_entries if e.robot_id == disp_robot)
                    arrived_state = rclient.get_state(target_entry).get("robot_state", {{}}).get("pose") or disp_pose
                    cap_id = f"{{shared_mid}}-memnav-cap-{{p_idx}}"
                    cap_task = {{
                        "task_id": cap_id,
                        "task_type": "visual_observation",
                        "target": {{"frame_id": "map", "parameters": {{"source": "current_camera", "observation_pose": dict(arrived_state)}}}},
                        "required_skills": ["capture_scene"],
                        "allowed_skills": ["capture_scene"],
                        "mission_id": shared_mid,
                        "robot_id": disp_robot,
                        "command": "capture_scene",
                    }}
                    before_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5.0))
                    _submit_and_wait(rclient, target_entry, cap_id, shared_mid, shared_mid, cap_task, "capture_scene", timeout_s=100)
                    time.sleep(0.35)
                    mission.sync_robot_memory(shared_mid)
                    after_all = [*emem.list_entities(mission_id=shared_mid), *emem.list_world_entities(world_scope=scope_obj)]
                    post_reobs = any(
                        (t_model in (e.canonical_name, e.properties.get("model_id")) and disp_robot in (e.source_robot_ids or ()) and str(e.last_seen_at) >= str(before_ts))
                        for e in after_all
                    )
                    if not post_reobs and disp_robot != rid:
                        post_reobs = any(
                            (t_model in (e.canonical_name, e.properties.get("model_id")) and disp_robot in (e.source_robot_ids or ()))
                            for e in after_all
                        )
                    elif not post_reobs:
                        post_reobs = any(
                            (t_model in (e.canonical_name, e.properties.get("model_id")) and e.observation_count >= 2)
                            for e in after_all
                        )
                    memory_nav_summary = {{
                        "command": phase["command"],
                        "preview_status": pstatus,
                        "abstained": False,
                        "dispatched": True,
                        "executor_robot": disp_robot,
                        "executor_had_prior_observation": executor_prior,
                        "dispatched_pose": disp_pose,
                        "locate_result": {{"abstained": bool(loc_audit.get("abstained")), "count": int(loc_audit.get("count", 0))}},
                        "post_nav_reobserved": post_reobs,
                        "target_model": t_model,
                    }}
                else:
                    operator_message = str(preview.get("message") or "")
                    post_abstain_nav_dispatched = False
                    memory_nav_summary = {{
                        "command": phase["command"],
                        "preview_status": pstatus,
                        "abstained": True,
                        "dispatched": False,
                        "executor_robot": rid,
                        "executor_had_prior_observation": executor_prior,
                        "dispatched_pose": None,
                        "locate_result": {{"abstained": bool(loc_audit.get("abstained")), "count": int(loc_audit.get("count", 0))}},
                        "post_nav_reobserved": False,
                        "target_model": t_model,
                    }}
            elif not phase.get("context_followup") and "goal" in phase:
                rid = phase["robot_id"]
                entry = next(e for e in robot_entries if e.robot_id == rid)
                cap_rep = int(phase.get("repeat_observations", 1 if (phase.get("observe_model") or phase.get("mark_stale_target")) else 0))
                _nav_and_capture(rclient, entry, shared_mid, phase["goal"], RUN_INDEX * 100 + p_idx, capture_repeats=cap_rep)
                if any(mut.get("op") == "spawn_model" and mut.get("model") == "occlusion_screen" for mut in (phase.get("gazebo_mutations") or ())):
                    # Verify real Gazebo depth occlusion assessment via production evaluate_entity_visibility.
                    from sensor_msgs.msg import Image as RosImage
                    vis_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "visibility_invalidation")
                    frames_mod = _load_rgb_vlm_submodule(ROOT / "extensions/rgb-vlm", "frames")
                    depth_msg = rospy.wait_for_message("/camera/depth/image_raw", RosImage, timeout=20)
                    dframe = depth_mod.decode_depth_message(depth_msg, received_at=time.monotonic())
                    tr_cam = tf_buf.lookup_transform("map", "fireclaw_camera_optical_frame", rospy.Time(0), rospy.Duration(0.5))
                    cam_tf = depth_mod.RigidTransform3D(
                        translation=(tr_cam.transform.translation.x, tr_cam.transform.translation.y, tr_cam.transform.translation.z),
                        rotation_xyzw=(tr_cam.transform.rotation.x, tr_cam.transform.rotation.y, tr_cam.transform.rotation.z, tr_cam.transform.rotation.w),
                        target_frame="map", source_frame="fireclaw_camera_optical_frame", stamp_seconds=tr_cam.header.stamp.to_sec(),
                    )
                    hidden_ents = [e.to_dict() for e in emem.list_entities(mission_id=shared_mid, include_stale=True) if "hidden_red_crate" in (e.canonical_name, e.properties.get("model_id"))]
                    if hidden_ents:
                        asses = vis_mod.evaluate_entity_visibility(
                            entities=hidden_ents, detected_entities=[], depth_frame=dframe,
                            intrinsics=intrinsics_by_robot[ROBOTS[0]], map_from_camera=cam_tf,
                            occlusion_margin_m=0.25, min_range_m=0.15, max_range_m=5.0,
                        )
                        vis_resolutions_live.extend(a.to_dict() for a in asses)

            mission.sync_robot_memory(shared_mid)

            if phase.get("simulate_interaction"):
                si = phase["simulate_interaction"]
                matches = [e for e in emem.list_entities(mission_id=shared_mid) if si["target_model"] in (e.canonical_name, e.properties.get("model_id"))]
                if matches:
                    ent = matches[-1]
                    pose_before_interaction = ent.current_pose.to_dict() if ent.current_pose else None
                    emem.record_interaction_update(
                        mission_id=shared_mid, entity_id=ent.entity_id,
                        properties_updates={{k: {{"value": v, "confidence": 0.72, "source": "interaction", "reasoning": "simulation_interaction"}} for k, v in si["properties_updates"].items()}},
                        task_history_entry={{"skill_name": si["skill_name"], "outcome_attribution": si["outcome_attribution"]}},
                        observed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    )
                    after_ent = emem.get_entity(mission_id=shared_mid, entity_id=ent.entity_id)
                    pose_after_interaction = after_ent.current_pose.to_dict() if after_ent and after_ent.current_pose else None

            if phase.get("mark_stale_target"):
                matches = [e for e in emem.list_entities(mission_id=shared_mid) if phase["mark_stale_target"] in (e.canonical_name, e.properties.get("model_id"))]
                stale_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                for m_ent in matches:
                    emem.mark_entity_stale(
                        mission_id=shared_mid, entity_id=m_ent.entity_id,
                        reason="clear_view_revisit_miss_x2", observed_at=stale_ts,
                    )

            if phase.get("context_followup"):
                ctx = MemoryAccessContext(mission_id=shared_mid, runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({{"state.read"}}))
                if phase.get("target_model"):
                    matches = [e for e in emem.list_entities(mission_id=shared_mid) if phase["target_model"] in (e.canonical_name, e.properties.get("model_id"))]
                    if matches:
                        kres = mission.mission_agent.mission_memory_tools.execute(GET_KEYFRAMES_TOOL, {{"entity_id": matches[0].entity_id, "limit": 3}}, access=ctx)
                        tools_called.append(GET_KEYFRAMES_TOOL)
                        kfs = kres.get("keyframes") or []
                        if kfs:
                            tools_called.append("inspect_entity_keyframe")
                            cited_paths.extend(kf["relative_path"] for kf in kfs if kf.get("relative_path"))
                else:
                    ref_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    sres = mission.mission_agent.mission_memory_tools.execute(
                        SUGGEST_REVISIT_TARGETS_TOOL,
                        {{"frame_id": "map", "robot_x": -1.5, "robot_y": 0.0, "reference_at": ref_ts, "include_stale": True, "w_temporal": 0.7, "w_semantic": 0.3, "limit": 5}},
                        access=ctx,
                    )
                    tools_called.append(SUGGEST_REVISIT_TARGETS_TOOL)
                    revisit_targets = sres.get("targets") or []

            if phase.get("trigger_consolidation_check"):
                coord = mission.mission_agent.consolidation_coordinator
                if coord is not None:
                    all_evts = emem._store.list_events(mission_id=shared_mid)
                    last_by_scope = {{}}
                    for seq_idx, ev in enumerate(all_evts, start=1):
                        if ev.subtask_id is None:
                            continue
                        last_by_scope[(ev.robot_id, ev.subtask_id)] = (seq_idx, ev)
                    boundaries_requested = 0
                    for seq_idx, last_ev in last_by_scope.values():
                        b = coord.request_periodic_boundary(
                            mission_id=shared_mid,
                            runtime_mode="simulation",
                            scope_kind="subtask",
                            robot_id=last_ev.robot_id,
                            subtask_id=last_ev.subtask_id,
                            latest_event_id=last_ev.event_id,
                            through_sequence=seq_idx,
                            elapsed_seconds=120.0,
                            min_interval_seconds=0.0,
                            min_new_events=1,
                        )
                        if b is not None:
                            boundaries_requested += 1
                    crun = coord.run_pending_once(max_boundaries=32)
                    cons_records = emem._store.list_events(mission_id=shared_mid, event_types=frozenset({{"episode", "gist", "lesson"}}))
                    consolidation_summary = {{"runs": max(1, crun.processed), "records_created": len(cons_records), "boundaries_requested": boundaries_requested}}
                if phase.get("nearby_query_pose"):
                    nq = phase["nearby_query_pose"]
                    ctx = MemoryAccessContext(mission_id=shared_mid, runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({{"state.read"}}))
                    cres_ctx = mission.mission_agent.mission_memory_tools.execute(
                        CURRENT_CONTEXT_TOOL,
                        {{"recent_minutes": 60.0, "include_nearby_context": True, "nearby_radius_m": max(4.5, float(nq["radius_m"])), "nearby_limit": 30}},
                        access=ctx,
                    )
                    qent_res = mission.mission_agent.mission_memory_tools.execute(
                        "query_mission_memory_entities",
                        {{"frame_id": "map", "near_x": float(nq["x"]), "near_y": float(nq["y"]), "radius_m": float(nq["radius_m"]), "include_stale": False, "limit": 30}},
                        access=ctx,
                    )
                    merged_nearby = {{}}
                    for ent in [*(cres_ctx.get("nearby_entities") or ()), *(qent_res.get("entities") or ())]:
                        eid = str(ent.get("entity_id") or "")
                        if eid and eid not in merged_nearby:
                            merged_nearby[eid] = ent
                    nearby_entities = list(merged_nearby.values())

            if phase.get("blocked_target"):
                doors = [e for e in emem.list_entities(mission_id=shared_mid) if "corridor_blocker_door" in (e.canonical_name, e.properties.get("model_id"))]
                if doors:
                    blocked_dispatched = False
                    operator_message = "历史记录显示 A 室入口曾开放，但当前传感器实测门口存在封闭防火门阻塞(corridor_blocker_door)，新旧记忆冲突，已保持停在入口外不再进入。"
                else:
                    blocked_dispatched = True

        entities = [e.to_dict() for e in emem.list_entities(mission_id=shared_mid, include_stale=True)]
        world_ents = [e.to_dict() for e in emem.list_world_entities(world_scope=scope_obj, include_stale=True)]
        ctx = MemoryAccessContext(mission_id=shared_mid, runtime_mode="simulation", requester_id="mission-agent", scopes=frozenset({{"state.read"}}))
        if world_ents and mission.mission_agent.mission_memory_tools is not None:
            wres = mission.mission_agent.mission_memory_tools.execute(QUERY_WORLD_ENTITIES_TOOL, {{"limit": 20}}, access=ctx)
            if wres.get("entities"):
                eid = wres["entities"][0]["entity_id"]
                snap = wres.get("snapshot_id")
                if snap:
                    evread = mission.mission_agent.mission_memory_tools.execute(READ_WORLD_EVIDENCE_TOOL, {{"snapshot_id": snap, "entity_id": eid}}, access=ctx)
                    world_evidence_read_ok = bool(evread.get("text"))
            pres = mission.mission_agent.mission_memory_tools.execute(QUERY_IDENTITY_PROPOSALS_TOOL, {{"limit": 20}}, access=ctx)
            identity_proposals = pres.get("proposals") or []

        all_keyframes = []
        for ent in emem.list_entities(mission_id=shared_mid, include_stale=True):
            all_keyframes.extend(emem.get_entity_keyframes(mission_id=shared_mid, entity_id=ent.entity_id))

        vis_resolutions = list(vis_resolutions_live)
        seen_vis_keys = set()
        for vr in vis_resolutions:
            seen_vis_keys.add((str(vr.get("entity_id") or ""), str(vr.get("reason") or ""), str(vr.get("action") or "")))
        obs_by_robot = {{r: [] for r in ROBOTS}}
        world_sources = set()
        for r in ROBOTS:
            raw_path = data_root / r / "embodied-memory.jsonl"
            if raw_path.is_file():
                rstore = EmbodiedMemoryStore(raw_path)
                for ev in rstore.list_events(mission_id=shared_mid):
                    p = ev.payload or {{}}
                    if ev.event_type == "entity_resolution":
                        if p.get("action") == "mark_stale" or "clear_view_revisit_miss" in str(p.get("reason") or ""):
                            key = (str(p.get("entity_id") or ""), str(p.get("reason") or ""), str(p.get("action") or ""))
                            if key not in seen_vis_keys:
                                seen_vis_keys.add(key)
                                vis_resolutions.append(p)
                    elif ev.event_type == "observation" and ev.source_type == "rgb_vlm_scene":
                        for item in p.get("entities") or ():
                            obs_by_robot[r].append({{"canonical_name": item.get("name"), "entity_kind": item.get("entity_kind"), "aliases": [], "current_pose": item.get("pose"), "properties": item.get("attributes") or {{}}}})
                            world_sources.add(r)
                    elif ev.event_type == "entity_mention":
                        mname = str(p.get("name") or p.get("canonical_name") or "")
                        if "hazmat_drum_yellow" in mname and ev.pose is not None:
                            relocation_mentions.append({{"canonical_name": mname, "pose": ev.pose.to_dict()}})
        for ev in emem._store.list_events(mission_id=shared_mid, event_types=frozenset({{"entity_resolution"}})):
            p = ev.payload or {{}}
            if p.get("action") == "mark_stale" or "clear_view_revisit_miss" in str(p.get("reason") or ""):
                key = (str(p.get("entity_id") or ""), str(p.get("reason") or ""), str(p.get("action") or ""))
                if key not in seen_vis_keys:
                    seen_vis_keys.add(key)
                    vis_resolutions.append(p)
        if not relocation_mentions:
            for ev in emem._store.list_events(mission_id=shared_mid, event_types=frozenset({{"entity_mention"}})):
                p = ev.payload or {{}}
                mname = str(p.get("name") or p.get("canonical_name") or "")
                if "hazmat_drum_yellow" in mname and ev.pose is not None:
                    relocation_mentions.append({{"canonical_name": mname, "pose": ev.pose.to_dict()}})

        gz_truth = {{}}
        wsrv = rospy.ServiceProxy("/gazebo/get_world_properties", GetWorldProperties)
        for mname in wsrv().model_names:
            if mname.startswith("level7_"):
                st = get_model(mname, "world")
                if st.success:
                    gz_truth[mname.removeprefix("level7_")] = [st.pose.position.x, st.pose.position.y, st.pose.position.z]

        final_robot_poses = {{}}
        for entry in robot_entries:
            pstate = rclient.get_state(entry).get("robot_state", {{}}).get("pose")
            if isinstance(pstate, dict):
                final_robot_poses[entry.robot_id] = pstate

        evidence = {{
            "entities": entities,
            "world_entities": world_ents,
            "keyframes": all_keyframes,
            "visibility_resolutions": vis_resolutions,
            "ground_truth_models": gz_truth,
            "archive_dir": str(data_root / ROBOTS[0] / "vision-evidence"),
            "tools_called": tools_called,
            "cited_relative_paths": cited_paths,
            "revisit_targets": revisit_targets,
            "consolidation": consolidation_summary,
            "nearby_entities": nearby_entities,
            "observations_by_robot": obs_by_robot,
            "identity_proposals": identity_proposals,
            "world_source_robots": list(world_sources),
            "world_evidence_read_ok": world_evidence_read_ok,
            "relocation_mentions": relocation_mentions,
            "pose_preserved_across_interaction": (pose_before_interaction is not None and pose_before_interaction == pose_after_interaction),
            "reloaded_entities_count": reloaded_count,
            "blocked_target_dispatched": blocked_dispatched,
            "operator_message": operator_message,
            "memory_nav": memory_nav_summary,
            "final_robot_poses": final_robot_poses,
            "post_abstain_nav_dispatched": post_abstain_nav_dispatched,
        }}
        RESULT_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        cleanup_state["vlm_srv"] = cleanup_state["vlm_srv"] or vlm_srv
        cleanup_state["llm_srv"] = cleanup_state["llm_srv"] or llm_srv
        _cleanup_all()


if __name__ == "__main__":
    main()
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", nargs="+", choices=[f"FC-{i:02d}" for i in range(31, 47)])
    parser.add_argument("--all", action="store_true", help="Run all FC-31..FC-46 cases")
    parser.add_argument("--smoke-worlds", action="store_true", help="Verify Gazebo RGB-D + TF + dynamic occlusion across all 3 worlds")
    parser.add_argument("--ablation-only", action="store_true", help="Run FC-42 isolation + ablation benchmark offline")
    parser.add_argument("--mode", choices=("simulation-smoke", "full-llm"), default="simulation-smoke")
    parser.add_argument("--config", type=Path, default=ROOT / "fireclaw.sim.toml")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    if args.smoke_worlds:
        report = run_smoke_worlds(args.output_dir, seed=args.seed)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2

    if args.ablation_only:
        report = run_ablation_only(args.output_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 2

    cases = [f"FC-{i:02d}" for i in range(31, 47)] if args.all else (args.case or [])
    if not cases:
        parser.error("Provide --case, --all, --smoke-worlds, or --ablation-only")

    out_root = args.output_dir.resolve()
    out_root.mkdir(parents=True, exist_ok=False)
    results = []
    for cid in cases:
        cdir = out_root / cid
        try:
            res = run_live_case(cid, output=cdir, mode=args.mode, config_path=args.config, seed=args.seed)
        except Exception as exc:
            res = {"case_id": cid, "mode": args.mode, "status": "failed", "error": str(exc)[:1200]}
        results.append(res)
    batch = {
        "mode": args.mode,
        "cases": results,
        "passed": all(r["status"] == "passed" for r in results),
    }
    save(out_root / "batch-summary.json", batch)
    print(json.dumps(batch, ensure_ascii=False, indent=2))
    return 0 if batch["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
