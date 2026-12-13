#!/usr/bin/env python3
"""Provision pinned sources for this Noetic overlay. No sudo or global installs."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent
WS = ROOT / "ros_ws"
VENDOR = WS / "vendor"


def provision(name, spec, offline):
    archive = VENDOR / (name + ".tar.gz")
    if not archive.exists():
        if offline:
            raise SystemExit(f"Missing offline archive: {archive}")
        url = "https://codeload.github.com/{repository}/tar.gz/{ref}".format(**spec)
        with tempfile.NamedTemporaryFile(dir=VENDOR) as temp:
            with urllib.request.urlopen(url, timeout=60) as stream:
                shutil.copyfileobj(stream, temp)
            temp.flush()
            if hashlib.sha256(Path(temp.name).read_bytes()).hexdigest() != spec["sha256"]:
                raise SystemExit(f"Download checksum mismatch: {name}")
            shutil.copyfile(temp.name, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != spec["sha256"]:
        raise SystemExit(f"Archive checksum mismatch: {archive}")
    patch = ROOT / "patches" / (name + ".patch")
    digest = hashlib.sha256(patch.read_bytes()).hexdigest() if patch.exists() else ""
    dest = WS / "src" / "pointcloud_to_laserscan" if name == "scan" else VENDOR / name
    stamp = dest / ".fireclaw-source"
    version = spec["sha256"] + digest
    if stamp.is_file() and stamp.read_text() == version:
        return
    if dest.exists() and not stamp.is_file():
        raise SystemExit(f"Refusing to overwrite unmanaged sources: {dest}")
    with tempfile.TemporaryDirectory(dir=VENDOR) as temp:
        staged = Path(temp) / "source"
        with tarfile.open(archive) as bundle:
            for item in bundle:
                if not item.isfile():
                    continue
                relative = Path(item.name)
                if relative.is_absolute() or ".." in relative.parts or len(relative.parts) < 2:
                    raise SystemExit(f"Invalid archive member: {item.name}")
                path = staged.joinpath(*relative.parts[1:])
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(item) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output)
        if patch.exists():
            subprocess.run(["patch", "--batch", "--fuzz=0", "-p1", "-i", str(patch)],
                           cwd=staged, check=True)
        (staged / stamp.name).write_text(version)
        if dest.exists():
            dest.rename(Path(temp) / "previous")
        staged.rename(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--fetch-only", action="store_true")
    args = parser.parse_args()
    VENDOR.mkdir(parents=True, exist_ok=True)
    for name, spec in json.loads((ROOT / "sources.json").read_text()).items():
        provision(name, spec, args.offline)
        print("Verified", name, spec["ref"], flush=True)
    if args.fetch_only:
        return
    if not shutil.which("catkin_make"):
        raise SystemExit("Source ROS Noetic setup.bash before building.")
    subprocess.run(["catkin_make", "-C", str(WS), "install", "-j1", "-DCMAKE_BUILD_TYPE=Release",
                    "-DCATKIN_ENABLE_TESTING=OFF", "-DPYTHON_EXECUTABLE=/usr/bin/python3"],
                   cwd=WS, check=True)
    print("Overlay ready:", WS / "install/setup.bash")


if __name__ == "__main__":
    main()
