"""A bounded, cancellable, simulation-only frontier survey."""
from contextlib import ExitStack
import json
import math
import threading
import time

from .frontier import FrontierMap
from .session import Simulator, costs


def result(status, reason, stopped, **extra):
    return {"status": status, "error": None if status == "succeeded" else reason,
            "data": {"status": status, "termination": reason, "runtime_stopped": stopped,
                     "resource_release_safe": stopped,
                     "cancellation_acknowledged": status == "cancelled" and stopped, **extra}}


class Survey:
    def __init__(self, session):
        self.session = session
        self.closed = threading.Event()
        self.busy = threading.Lock()

    def close(self):
        self.closed.set()
        if self.busy.acquire(timeout=5):
            self.busy.release()

    def execute(self, args, lidar, cancel):
        if not isinstance(args, dict):
            return result("failed", "invalid_survey_budget", True)
        distance, seconds = args.get("distance_m"), args.get("duration_seconds")
        if (set(args) != {"distance_m", "duration_seconds"} or type(distance) not in (int, float)
                or not 1 <= distance <= 12 or type(seconds) is not int or not 10 <= seconds <= 180):
            return result("failed", "invalid_survey_budget", True)
        if not self.session.isolated() or lidar is None:
            return result("failed", "missing_simulation_stack", True)
        if not self.busy.acquire(blocking=False):
            return result("failed", "survey_busy", False)
        try:
            with ExitStack() as resources:
                def cancelled():
                    return self.closed.is_set() or bool(cancel and cancel())

                if cancelled():
                    return result("cancelled", "before_motion", True)
                sim = Simulator(self.session, resources)
                details = {}
                try:
                    status, reason = self.run(sim, lidar, cancelled, distance, seconds, details)
                except Exception as exc:
                    status, reason = "failed", str(exc)[:200]
                finally:
                    stopped = sim.stop()
                last = details.pop("_last_pose", None)
                if not stopped:
                    return result("failed", "stop_unverified", False, **details)
                if last is not None:
                    # Cancellation may land in the middle of a drive interval.
                    distance = details["estimated_travel_m"] + math.dist(last[:2], sim.read()[2][:2])
                    details["estimated_travel_m"] = round(distance, 3)
                if status == "succeeded" and not cancelled():
                    snapshot = lidar.execute("save_lidar_map", {}, cancellation_requested=cancelled)
                    if snapshot["status"] != "succeeded":
                        return result(snapshot["status"], snapshot["error"], True, **details)
                    details["map"] = snapshot["data"]
                if cancelled():
                    status, reason = "cancelled", "operator_cancelled"
                return result(status, reason, True, **details)
        except Exception as exc:
            return result("failed", str(exc)[:200], False)
        finally:
            self.busy.release()

    def run(self, sim, lidar, cancelled, budget, duration, stats):
        deadline = time.monotonic() + duration
        start = time.monotonic()
        while not sim.packet or not sim.pub.get_num_connections() or time.monotonic() - start < 1.6:
            if cancelled():
                return "cancelled", "operator_cancelled"
            if time.monotonic() - start > 6:
                return "failed", "simulation_not_ready"
            time.sleep(0.05)

        grid, travel, last, declines = FrontierMap(), 0., None, 0
        departures = []
        stats.update(segments=0, rejections=0)
        log = self.session.output / "frontiers.jsonl"
        while time.monotonic() < deadline:
            if cancelled():
                return "cancelled", "operator_cancelled"
            sim.check_graph()
            stamp, _, pose, cloud = sim.read()
            if last is not None:
                travel += math.dist(last[:2], pose[:2])
            last = pose
            ranked = grid.rank(costs(cloud), pose)
            stats.setdefault("initial_area_m2", grid.area)
            stats.update(observed_ground_m2=grid.area, estimated_travel_m=round(travel, 3), _last_pose=last)
            if travel >= budget - 0.025:
                return "succeeded", "distance_budget_reached"
            if len(departures) >= 4 and math.dist(departures[-4], pose[:2]) < 0.10:
                return "failed", "rover_not_progressing"
            chosen = None
            for candidate in ranked[:3]:
                if cancelled():
                    return "cancelled", "operator_cancelled"
                d, turn = candidate["range_m"], candidate["angle"]
                preview = lidar.execute("preview_terrain_path",
                                        {"forward_m": d*math.cos(turn), "left_m": d*math.sin(turn)},
                                        cancellation_requested=cancelled)
                if preview["status"] == "succeeded":
                    segment = preview["data"]["segment_xy_m"]
                    chosen = candidate
                    break
                if preview["error"] != "no_supported_path":
                    return preview["status"], preview["error"]
                stats["rejections"] += 1
            record = {"stamp": stamp, "pose": pose, "area": grid.area, "distance": travel,
                      "candidates": len(ranked), "selected": chosen}
            if chosen:
                record.update(request_id=preview["data"]["request_id"], end=segment[-1])
            with log.open("a") as stream:
                stream.write(json.dumps(record) + "\n")
            if not chosen:
                sim.command()
                declines += 1
                if declines >= 3:
                    return "failed", "no_supported_frontier"
                time.sleep(0.18)
                continue
            declines = 0
            departures.append(pose[:2])
            stats["segments"] += 1
            # Short pure-pursuit step in the selected path's vehicle frame.
            # Replan from new sensor data before reaching the end of this arc.
            px, py = next((p for p in segment if math.hypot(*p) >= 0.55), segment[-1])
            turn = math.atan2(py, px)
            rotation = max(-0.64, min(0.64, 0.54 * math.sin(turn) / math.hypot(px, py)))
            speed = 0.26 * max(0., math.cos(turn))
            until = min(1.1, (budget - travel) / 0.26)
            issued = sim.rospy.Time.now().to_sec()
            if not -0.03 <= issued - preview["data"]["stamp"] <= 0.45:
                return "failed", "stale_preview"
            try:
                while sim.rospy.Time.now().to_sec() - issued < until and time.monotonic() < deadline:
                    if cancelled():
                        return "cancelled", "operator_cancelled"
                    sim.read()
                    sim.command(speed, rotation)
                    time.sleep(0.055)
            finally:
                sim.command()
        return "timed_out", "survey_deadline"
