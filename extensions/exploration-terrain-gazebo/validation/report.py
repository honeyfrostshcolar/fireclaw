"""Portable report generated only from recorded simulator evidence."""
import argparse
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import re


def load_case(folder):
    summary_path = folder / "summary.json"
    if not summary_path.is_file():
        return {"case": folder.name, "passed": False, "missing": True}
    summary = json.loads(summary_path.read_text())
    result = summary["result"]
    report = {k: summary[k] for k in ("passed", "targets", "reference_targets", "actual_travel_m",
                                       "height_gain_m", "horizontal_rmse_m", "stopped", "clearance_m")}
    report.update(case=folder.name, segments=result.get("segments", 0),
                  scans=result.get("map", {}).get("scans", 0), reason=result.get("termination"),
                  start=result.get("initial_area_m2", 0), area=result.get("observed_ground_m2", 0),
                  rings=json.loads((folder / "hardware.json").read_text())["rings_with_returns"],
                  photos={}, voxels=[], frames={}, decisions=[])
    tracks = json.loads((folder / "trajectories.json").read_text())
    for label in ("actual", "estimated"):
        report[label] = [[round(n, 3) for n in row[:4]] for row in tracks[label]]
    voxels = folder / "occupied.xyzs"
    if voxels.is_file():
        # Heights are measured relative to the starting floor.
        for line in voxels.read_text().splitlines():
            x, y, z, size = map(float, line.split())
            report["voxels"].append([x, y, round(z + .60, 3), size])
    def camera_frame(digest):
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("invalid_image_reference")
        if digest not in report["frames"]:
            raw = (folder / "images" / (digest + ".jpg")).read_bytes()
            if sha256(raw).hexdigest() != digest:
                raise ValueError("invalid_report_image")
            report["frames"][digest] = b64encode(raw).decode("ascii")
        return digest

    for name, images in summary.get("memory", {}).get("images", {}).items():
        report["photos"][name] = {"id": camera_frame(images[len(images) // 2]), "count": len(images)}
    frontiers = folder / "frontiers.jsonl"
    if frontiers.exists():
        images = []
        for event in (folder / "embodied.jsonl").read_text().splitlines():
            observation = json.loads(event)["content"]
            image = observation.get("image")
            if image and "ros_stamp_seconds" in image and "entities" in observation:
                images.append((image["ros_stamp_seconds"], image["sha256"]))
        for line in frontiers.read_text().splitlines():
            row = json.loads(line)
            stamp = row["stamp"]
            recent = max((f for f in images if f[0] <= stamp), default=None)
            report["decisions"].append({
                "stamp": stamp, "pose": row["pose"], "area": row["area"],
                "candidates": row["candidates"], "goal": (row["selected"] or {}).get("frontier"),
                "id": camera_frame(recent[1]) if recent else None,
                "age": stamp - recent[0] if recent else None,
            })
    return report


def render(root):
    names = ("original", "mirrored", "gap", "cancel")
    cases = [load_case(root / name) for name in names if (root / name).is_dir()]
    if not cases:
        raise ValueError("no_scenario_results")
    template = Path(__file__).with_name("report.html").read_text(encoding="utf-8")
    payload = json.dumps(cases, separators=(",", ":"), allow_nan=False).replace("<", r"\u003c")
    path = root / "index.html"
    path.write_text(template.replace("__FIRECLAW_CASES__", payload), encoding="utf-8")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    print("Report", render(parser.parse_args().root))
