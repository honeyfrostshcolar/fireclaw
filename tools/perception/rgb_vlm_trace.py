"""Finite, operator-invoked RGB/VLM evidence trace. Never commands robot motion.

Creates an isolated ROS/Gazebo camera-only simulation, sends exactly one image
to the configured Provider through the real RGB Plugin, and exports its actual
request/response/memory artifacts. All owned child processes are reaped.
"""

from __future__ import annotations

import argparse
import base64
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from fireclaw_core.agent.tool_runtime import AgentToolRuntime
from fireclaw_core.gateway.config import load_config
from fireclaw_core.gateway.gateway import FireClawGateway, GatewayConfig
from fireclaw_core.memory.mission_memory_facade import MemoryAccessContext, MissionMemoryFacade
from fireclaw_core.memory.world_scope import WorldMemoryScope
from fireclaw_core.plugin.extension_loader import load_fireclaw_extensions
from fireclaw_core.plugin.plugin_host import FireClawPluginHost
from fireclaw_core.provider.provider import OpenAICompatProvider
from fireclaw_plugin_sdk import ToolSpec


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def free_port(excluded: set[int]) -> int:
    for _ in range(10):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in excluded:
            return port
    raise RuntimeError("isolated_port_unavailable")


def stop_owned(process: subprocess.Popen | None) -> dict[str, Any]:
    if process is None:
        return {"started": False}
    # Only the process group created by this harness, never pgrep/killall.
    for sig, timeout in ((signal.SIGINT, 6), (signal.SIGTERM, 3), (signal.SIGKILL, 3)):
        if process.poll() is not None:
            break
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            continue
    code = process.poll()
    if code is None:
        raise RuntimeError("owned_simulation_cleanup_failed")
    return {"started": True, "pid": process.pid, "returncode": code, "reaped": True}


def export_trace(output: Path) -> dict[str, Any]:
    """Readable exports computed only from already persisted trace artifacts."""
    def read(name):
        return json.loads((output / name).read_text(encoding="utf-8"))
    def write(name, value):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest = read("manifest.json")
    request = read("vlm-request.exact.json")
    completion = read("vlm-output.json")
    response = read("vlm-response.raw.json")
    image_path = output / manifest["image_file"]
    parts = [part for message in request["messages"] if isinstance(message.get("content"), list)
             for part in message["content"] if part.get("type") == "image_url"]
    if len(parts) != 1:
        raise ValueError("trace_expected_exactly_one_image")
    data_url = parts[0]["image_url"]["url"]
    if not data_url.startswith("data:image/jpeg;base64,"):
        raise ValueError("trace_expected_inline_jpeg")
    sent_image = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    records = [json.loads(line) for line in (output / "embodied-memory.jsonl").read_text().splitlines() if line.strip()]
    mentions = [item for item in records if item["record_type"] == "entity_mention"]
    scenes = [item for item in records if item["content"].get("observation_kind") == "rgb_vlm_scene"]
    visible = json.loads(completion["content"]) if completion.get("content") else None
    usage = response.get("usage", {})
    reasoning_tokens = usage.get("completion_tokens_details", {}).get("reasoning_tokens")
    verification = {
        "status": manifest["status"], "image_sha256": hashlib.sha256(sent_image).hexdigest(),
        "sent_bytes_equal_saved_jpeg": sent_image == image_path.read_bytes(),
        "image_hash_matches_manifest": hashlib.sha256(sent_image).hexdigest() == manifest["image_sha256"],
        "raw_content_equals_exported_content": response["choices"][0]["message"].get("content") == completion.get("content"),
        "record_counts": dict(Counter(item["record_type"] for item in records)),
        "relation_counts": dict(Counter(item["content"].get("_relation", {}).get("relation_type")
                                        for item in records if item["record_type"] == "relation")),
        "entity_candidates": len(mentions), "provider_seconds": manifest.get("provider_seconds"),
        "request_max_tokens": request["max_tokens"], "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": reasoning_tokens,
        "visible_output_tokens": (usage.get("completion_tokens", 0) - reasoning_tokens) if isinstance(reasoning_tokens, int) else None,
        "entity_poses_all_unknown": all(item["content"].get("pose") is None and item["content"].get("_embodied", {}).get("pose") is None for item in mentions),
        "motion_commands_sent": manifest["motion_commands_sent"],
        "formal_memory_modified": manifest["formal_memory_modified"],
        "production_limits_modified": manifest.get("production_limits_modified", False),
    }
    write("verification.json", verification)
    write("memory-records-readable.json", records)
    if visible is not None:
        write("vlm-scene-output.json", visible)
    if mentions:
        write("entity-mention-example.json", mentions[0])
    if scenes:
        write("scene-observation.json", scenes[0])
    return verification


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "fireclaw.sim.toml")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--camera-timeout-seconds", type=float, default=55)
    parser.add_argument("--openrouter-reasoning-off", action="store_true",
                        help="Diagnostic comparison only: send OpenRouter reasoning.enabled=false, not the native thinking field")
    parser.add_argument("--diagnostic-max-tokens", type=int, default=4096,
                        help="Test-only total reasoning+answer budget; defaults to the production limit of 4096")
    parser.add_argument("--diagnostic-timeout-seconds", type=float, default=30,
                        help="Test-only Provider deadline; production remains at 30 seconds")
    parser.add_argument("--export-only", action="store_true", help="Export a completed trace; no ROS/Provider calls")
    args = parser.parse_args()
    if not 1 <= args.camera_timeout_seconds <= 90:
        parser.error("camera timeout must be in [1, 90]")
    if not 1600 <= args.diagnostic_max_tokens <= 8192 or not 1 <= args.diagnostic_timeout_seconds <= 90:
        parser.error("diagnostic request limits are out of bounds")
    output = args.output_dir.resolve()
    try:
        output.relative_to(ROOT / "results")
    except ValueError:
        parser.error("trace output must be under this workspace's results directory")
    if args.export_only:
        print(json.dumps(export_trace(output), ensure_ascii=False, indent=2))
        return 0
    output.mkdir(parents=True, exist_ok=False)
    config = load_config(args.config.resolve())
    if config.get("robot_gateway_embodied_runtime_mode") != "simulation":
        raise ValueError("trace_requires_simulation_profile")
    key = str(config.get("robot_agent_provider_api_key") or "")
    if not key:
        key = os.environ.get(str(config.get("provider_api_key_env") or "FIRECLAW_PROVIDER_API_KEY"), "")
    if not key:
        raise ValueError("trace_provider_key_missing")

    def scrub(value):
        if isinstance(value, str):
            return value.replace(key, "[REDACTED]") if key else value
        if isinstance(value, dict):
            return {name: scrub(item) for name, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [scrub(item) for item in value]
        return value

    def save(name: str, value: Any) -> None:
        (output / name).write_text(json.dumps(scrub(value), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    manifest: dict[str, Any] = {
        "started_at": timestamp(), "kind": "stationary_simulation_rgb_vlm_trace",
        "motion_commands_sent": 0, "formal_memory_modified": False,
        "api_requests": 0, "status": "preparing",
        "request_parameter_override": {"reasoning": {"enabled": False}} if args.openrouter_reasoning_off else None,
        "diagnostic_max_tokens": args.diagnostic_max_tokens,
        "diagnostic_timeout_seconds": args.diagnostic_timeout_seconds,
        "production_limits_modified": False,
    }
    simulation = None
    source = None
    log_handle = None
    initialized_ros = False
    try:
        ros_port = free_port(set())
        gazebo_port = free_port({ros_port})
        ros_home = output / "ros-home"
        ros_home.mkdir()
        environment = dict(os.environ)
        environment.update({
            "ROS_MASTER_URI": f"http://127.0.0.1:{ros_port}",
            "GAZEBO_MASTER_URI": f"http://127.0.0.1:{gazebo_port}",
            "ROS_IP": "127.0.0.1", "ROS_HOME": str(ros_home),
            "ROS_LOG_DIR": str(output / "ros-logs"),
            "GAZEBO_MODEL_DATABASE_URI": "", "TURTLEBOT3_MODEL": "burger",
        })
        if not environment.get("DISPLAY") and Path("/tmp/.X11-unix/X0").exists():
            environment["DISPLAY"] = ":0"
        # rospy uses the same isolated graph as our camera-only launch.
        os.environ.update({name: environment[name] for name in (
            "ROS_MASTER_URI", "ROS_IP", "ROS_HOME", "ROS_LOG_DIR", "GAZEBO_MASTER_URI",
        )})
        os.environ.pop("ROS_HOSTNAME", None)
        environment.pop("ROS_HOSTNAME", None)
        command = [
            "bash", "-c",
            'source /opt/ros/noetic/setup.bash; '
            'source "$1/robots/turtlebot3_burger/ros_ws/devel/setup.bash"; '
            'export GAZEBO_MODEL_PATH="$1/robots/turtlebot3_burger/ros_ws/src/turtlebot3_simulations/turtlebot3_gazebo/models:${GAZEBO_MODEL_PATH:-}"; '
            'export GAZEBO_PLUGIN_PATH="$1/extensions/navigation-move-base/ros_ws/devel/lib:${GAZEBO_PLUGIN_PATH:-}"; '
            'exec /opt/ros/noetic/bin/roslaunch -p "$2" '
            '"$1/robots/turtlebot3_burger/ros_ws/src/fireclaw_turtlebot3_burger/launch/robot_base.launch" '
            'gui:=false headless:=true rgb_camera:=true '
            '"world_file:=$1/extensions/navigation-move-base/worlds/fireclaw_acceptance.world"',
            "rgb-vlm-trace", str(ROOT), str(ros_port),
        ]
        manifest.update(ros_master_uri=environment["ROS_MASTER_URI"], gazebo_master_uri=environment["GAZEBO_MASTER_URI"],
                        camera_topic="/camera/image_raw", simulation_log="simulation.log")
        log_handle = (output / "simulation.log").open("x", encoding="utf-8")
        simulation = subprocess.Popen(command, env=environment, cwd=ROOT,
                                      stdout=log_handle, stderr=subprocess.STDOUT, start_new_session=True)
        manifest["simulation_pid"] = simulation.pid
        save("manifest.json", manifest)
        print(json.dumps({"phase": "camera_starting", "output_dir": str(output), "ros_port": ros_port}, ensure_ascii=False), flush=True)

        import rospy
        # init_node waits for our own master, bounded by this preflight loop.
        deadline = time.monotonic() + args.camera_timeout_seconds
        while True:
            if simulation.poll() is not None:
                raise RuntimeError("isolated_camera_launch_exited")
            try:
                with socket.create_connection(("127.0.0.1", ros_port), timeout=0.3):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("isolated_ros_master_timeout")
                time.sleep(0.2)
        rospy.init_node("fireclaw_rgb_vlm_trace", anonymous=True, disable_signals=True)
        initialized_ros = True

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        scope = {"mission_id": "vlm-trace-" + stamp, "task_id": "observe-one-frame", "session_id": "rgb-vlm-trace"}
        gateway = FireClawGateway(GatewayConfig(
            adapter="mock-ros1", robot_id="gazebo_turtlebot3", extension_paths=(),
            memory_path=str(output / "robot-runs.jsonl"), event_path=str(output / "robot-events.jsonl"),
            task_queue_path=str(output / "robot-tasks.jsonl"),
            embodied_memory_path=str(output / "embodied-memory.jsonl"),
            embodied_memory_index_path=str(output / "embodied-index.sqlite3"), embodied_runtime_mode="simulation",
            world_scope=WorldMemoryScope("rgb-vlm-test-world", "rgb-vlm-test-map", stamp, "map", "isolated-observation-test"),
        ))

        class TraceProvider(OpenAICompatProvider):
            def _post(self, body):
                if args.openrouter_reasoning_off:
                    # Explicit test-only parameter comparison. Production
                    # Provider/Gateway behavior is not patched by this trace.
                    body = {name: value for name, value in body.items() if name != "thinking"}
                    body["reasoning"] = {"enabled": False}
                if args.diagnostic_max_tokens != 4096:
                    body = {name: value for name, value in body.items() if name != "thinking"}
                    body["max_tokens"] = args.diagnostic_max_tokens
                manifest["api_requests"] += 1
                save("vlm-request.exact.json", body)
                readable = json.loads(json.dumps(body))
                for message in readable["messages"]:
                    if isinstance(message.get("content"), list):
                        for part in message["content"]:
                            if part.get("type") == "image_url":
                                part["image_url"]["url"] = "[JPEG base64 omitted here; exact bytes in vlm-request.exact.json; image file linked in manifest]"
                save("vlm-input-readable.json", readable)
                started = time.monotonic()
                response = super()._post(body)
                manifest["provider_seconds"] = round(time.monotonic() - started, 3)
                manifest["provider_http_status"] = response.status_code
                try:
                    save("vlm-response.raw.json", response.json())
                except ValueError:
                    save("vlm-response.raw.json", {"status_code": response.status_code, "body": response.text})
                return response

        provider = TraceProvider(
            base_url=str(config["robot_agent_provider_base_url"]), api_key=key,
            timeout=args.diagnostic_timeout_seconds, total_timeout_seconds=args.diagnostic_timeout_seconds,
            thinking=False, max_response_bytes=128 * 1024,
        )
        model = str(config["robot_agent_model"])

        def complete(messages, max_tokens):
            print(json.dumps({"phase": "vlm_request", "model": model, "images": 1}, ensure_ascii=False), flush=True)
            completion = provider.chat_completion(messages, model, temperature=0, max_tokens=min(4096, max_tokens))
            save("vlm-output.json", {"content": completion.content, "model": completion.model,
                                     "finish_reason": completion.finish_reason, "tool_calls": [item.__dict__ for item in (completion.tool_calls or [])],
                                     "usage": completion.usage.__dict__})
            if completion.tool_calls or completion.finish_reason != "stop":
                raise ValueError("invalid_visual_completion")
            return completion.content or ""

        host_bridge = replace(gateway._extension_services()["fireclaw.robot-observation.host"],
                              model=model, complete=complete)
        plugin_host = FireClawPluginHost()
        report = load_fireclaw_extensions(
            plugin_host, (ROOT / "extensions/rgb-vlm",), mode="simulation", role="robot_agent",
            plugin_configs={"fireclaw.perception.rgb-vlm": {"enabled": True}},
            services={"adapter": "ros1", "fireclaw.robot-observation.host": host_bridge,
                      "fireclaw.robot-observation.scope": scope},
        )
        if not report.ok:
            raise RuntimeError("rgb_plugin_load_failed")
        service = plugin_host.get("service", "fireclaw.perception.rgb-vlm.runtime").value
        service.on_robot_event({"type": "observation.task_started", "task_id": scope["task_id"], "payload": scope})
        source = service.source
        ready = threading.Event()
        latest = []
        count = 0
        def accept_frame(frame):
            nonlocal count
            service.offer_frame(frame)
            latest[:] = [frame]
            count += 1
            if count >= 3:
                ready.set()
        source.start(accept_frame)
        while not ready.wait(0.25):
            if simulation.poll() is not None:
                raise RuntimeError("isolated_camera_launch_exited")
            if time.monotonic() >= deadline:
                raise TimeoutError("rgb_image_capture_timeout")
        source.stop()
        frame = latest[0]
        manifest.update(captured_at=frame.observed_at, camera_frames_received=count,
                        image_sha256=hashlib.sha256(frame.jpeg).hexdigest(), image_bytes=len(frame.jpeg),
                        image_width=frame.width, image_height=frame.height, image_frame_id=frame.frame_id,
                        model=model, scope=scope)
        print(json.dumps({"phase": "rgb_captured", "width": frame.width, "height": frame.height,
                          "bytes": len(frame.jpeg), "frames_received": count}, ensure_ascii=False), flush=True)
        runtime = AgentToolRuntime(plugin_host=plugin_host, profile=gateway.config.deployment_profile)
        tool_name = "observe_scene"
        if args.diagnostic_timeout_seconds > 30:
            original = plugin_host.get("tool", "observe_scene").value
            # Same Plugin handler/scope/parser/memory sink, but an explicitly
            # named diagnostic Tool makes the test-only deadline visible.
            tool_name = "trace_observe_scene"
            diagnostic_tool = ToolSpec(
                name=tool_name, description="Test-only observe_scene with an explicitly extended request deadline.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                handler=original.handler, roles=("robot_agent",), modes=("simulation",), effect="read",
                max_execution_seconds=args.diagnostic_timeout_seconds + 5, max_result_bytes=32768,
                metadata={"diagnostic_only": True, "production_handler": "observe_scene"},
            )
            plugin_host.activate("fireclaw.trace.observation-deadline", lambda api: api.register_tool(diagnostic_tool),
                                 name="Diagnostic observation deadline", trust_level="trusted")
        manifest["invoked_tool"] = tool_name
        result = runtime.execute(tool_name, {})
        save("tool-result.json", result.to_dict())
        events = gateway.embodied_memory.list_events(mission_id=scope["mission_id"])
        save("memory-events.json", [event.to_mission_record().to_dict() for event in events])
        facade = MissionMemoryFacade(store=gateway.embodied_memory, entity_memory=gateway.entity_memory,
                                     runtime_mode="simulation")
        recall = facade.query_world_entities(MemoryAccessContext(
            mission_id="later-independent-task", runtime_mode="simulation", requester_id="operator-trace",
            scopes=frozenset({"state.read"}),
        ), limit=12)
        save("cross-task-recall.json", recall)
        # Resolve the actual image reference saved by the Plugin, not a second
        # camera encoding or screenshot with different contents.
        scene_event = next((event for event in events if event.source_type == "rgb_vlm_scene"), None)
        if scene_event is not None:
            image_name = scene_event.payload["image"]["relative_path"]
            manifest["image_file"] = str((host_bridge.evidence_dir / image_name).relative_to(output))
        payload = result.output if isinstance(result.output, dict) else {}
        manifest.update(status=payload.get("status", result.status), reason=payload.get("reason"),
                        event_count=len(events), recalled_candidates=recall["count"],
                        tool_runtime_status=result.status)
        save("manifest.json", manifest)
        print(json.dumps({"phase": "completed", "status": manifest["status"], "event_count": len(events),
                          "recalled_candidates": recall["count"], "api_requests": manifest["api_requests"]}, ensure_ascii=False), flush=True)
        return 0 if manifest["status"] == "observed" else 2
    except Exception as exc:
        manifest.update(status="error", error_type=type(exc).__name__, message=scrub(str(exc))[:500])
        print(json.dumps({"phase": "error", "error_type": type(exc).__name__, "message": scrub(str(exc))[:500]}, ensure_ascii=False), flush=True)
        return 2
    finally:
        if source is not None:
            source.stop()
        if initialized_ros:
            import rospy
            rospy.signal_shutdown("one-shot RGB trace finished")
        manifest["cleanup"] = stop_owned(simulation)
        if log_handle is not None:
            log_handle.close()
        manifest["finished_at"] = timestamp()
        save("manifest.json", manifest)
        print(json.dumps({"phase": "cleanup", **manifest["cleanup"]}), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
