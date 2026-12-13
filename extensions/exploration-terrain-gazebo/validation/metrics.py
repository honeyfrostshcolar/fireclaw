"""Independent grading of saved evidence. Never import this module from the driver."""
from hashlib import sha256
from io import StringIO
import json
import math
from pathlib import Path
import subprocess

import numpy as np


def read_map(output, reader, metadata, sign):
    path = Path(metadata["map_file"])
    if path.resolve().parent != (output / "maps").resolve():
        raise ValueError("unexpected_map_path")
    if sha256(path.read_bytes()).hexdigest() != metadata["sha256"]:
        raise ValueError("map_digest_mismatch")
    text = subprocess.check_output([str(reader), str(path), "--occupied"], timeout=15, text=True)
    header, data = text.split("\n", 1)
    res, nodes, occupied, free = header.split()
    voxels = np.loadtxt(StringIO(data), ndmin=2)
    if (float(res) != metadata["resolution_m"] or int(nodes) != metadata["nodes"]
            or int(free) < 1 or voxels.shape != (int(occupied), 4) or not np.isfinite(voxels).all()):
        raise ValueError("invalid_octomap_readback")
    (output / "occupied.xyzs").write_text(data)
    # Coordinates are relative to the first lidar pose, 0.60 m above the floor.
    x, y, z, _ = voxels.T
    y = sign * y
    z = z + 0.60
    # Check interior samples only. Count occupied leaves, not ground-truth area.
    zones = {
        "start": (0., 1., -.5, .5, -.12, .12),
        "ramp": (2.2, 3.5, -.85, .75, .01, .24),
        "deck": (4.3, 5.1, -.45, .45, .08, .33),
        "stairs": (2.4, 3.7, 1.25, 1.95, .30, .86),
        "pit": (4.45, 5.45, -2.15, -.85, -.65, -.33),
        "debris": (5.65, 7.05, .50, 1.90, .36, .86),
    }
    hits = {name: int(((x > x1) & (x < x2) & (y > y1) & (y < y2)
                       & (z > z1) & (z < z2)).sum())
            for name, (x1, x2, y1, y2, z1, z2) in zones.items()}
    return {"occupied": int(occupied), "free": int(free), "zone_hits": hits,
            "sha256_verified": True, "resolution_m": float(res)}


def memory_evidence(output, mission, frame, metadata):
    observations = {}
    cameras = []
    matched_digest = False
    for line in (output / "embodied.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event.get("mission_id") != mission:
            continue
        if metadata and metadata["sha256"] in line:
            matched_digest = True
        content = event["content"]
        camera = content.get("camera_pose")
        if not camera or camera["frame_id"] != frame:
            continue
        for entity in content.get("entities", []):
            pose = entity.get("pose")
            attr = entity["attributes"]
            if (not pose or pose["frame_id"] != frame or attr.get("grounding") != "aligned_depth_median"):
                continue
            digest = attr["image_sha256"]
            image = output / "images" / (digest + ".jpg")
            if sha256(image.read_bytes()).hexdigest() != digest:
                raise ValueError("invalid_image_digest")
            cameras.append((camera["x"], camera["y"]))
            images = observations.setdefault(entity["name"], [])
            if digest not in images:
                images.append(digest)
    return {"map_recorded": matched_digest, "images": observations,
            "viewpoint_span_m": max((math.dist(cameras[0], c) for c in cameras), default=0.0)}


def trajectory(actual, estimated, sign):
    rows = np.asarray(actual)
    stamps, x, y, z, _, speeds, turns = rows.T
    y = y * sign
    t, ex, ey, _, _ = np.asarray(estimated).T
    residuals = np.hypot(ex - np.interp(t, stamps, x), ey * sign - np.interp(t, stamps, y))

    def clearance(x0, x1, y0, y1):
        dx = np.maximum(0, np.maximum(x0 - x, x - x1))
        dy = np.maximum(0, np.maximum(y0 - y, y - y1))
        return float(np.hypot(dx, dy).min())

    return {
        "actual_travel_m": float(np.hypot(np.diff(x), np.diff(y)).sum()),
        "end": actual[-1], "estimated_end": estimated[-1],
        "horizontal_rmse_m": float(np.sqrt(np.mean(residuals**2))),
        "clearance_m": {"pit": clearance(4.35, 5.55, -2.30, -.70),
                        "stairs": clearance(1.8, 3.8, 1.16, 2.30),
                        "debris": clearance(5.60, 7.08, .45, 1.96)},
        "stopped": len(rows) >= 5 and bool((speeds[-5:] < .035).all() and (turns[-5:] < .06).all()),
        "height_gain_m": float(z[-1] - z[0]),
    }


def passed(summary, scenario, truth):
    result = summary["result"]
    if not summary["stopped"] or min(summary["clearance_m"].values()) <= 0.32:
        return False
    if scenario == "cancel":
        return (summary["status"] == "cancelled" and summary["actual_travel_m"] > 0.05
                and not result.get("map") and result.get("cancellation_acknowledged") is True)
    if scenario == "gap":
        return (summary["status"] == "failed" and result.get("termination") == "no_supported_frontier"
                and result.get("runtime_stopped") and summary["actual_travel_m"] < 0.03)
    if summary["status"] != "completed" or not result.get("map"):
        return False
    evidence = summary["memory"]
    return (result.get("runtime_stopped") is True and result["map"]["scans"] > 10
            and summary["height_gain_m"] > .15 and summary["end"][1] > 5.55
            and summary["horizontal_rmse_m"] < .25
            and result["observed_ground_m2"] > result["initial_area_m2"] + 7
            and min(summary["readback"]["zone_hits"].values()) >= 3
            and evidence["map_recorded"] and evidence["viewpoint_span_m"] > 3.
            and set(truth) == set(summary["targets"]) == set(evidence["images"])
            and all(t["error_m"] < .65 for t in summary["targets"].values()))
