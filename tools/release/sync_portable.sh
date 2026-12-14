#!/usr/bin/env bash
# Fetch the verified pair for this exact master commit. Never install or launch it.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
commit=$(git rev-parse HEAD)
tag="portable-${commit:0:12}"
base="https://github.com/honeyfrostshcolar/fireclaw/releases/download/$tag"
out="results/portable-install/$tag"
latest="最新安装包"
mkdir -p "$out"
files=(fireclaw-0.1.0-tui-linux-x86_64.tar.gz fireclaw-0.1.0-tui-linux-aarch64.tar.gz)
(
  cd "$out"
  for name in SHA256SUMS "${files[@]}" fireclaw-sim-turtlebot3-burger-v1.tar.gz; do
    if [[ ! -f "$name" ]]; then
      curl --fail --location --silent --show-error --retry 4 --connect-timeout 15 --max-time 240 \
        --output "$name.part" "$base/$name"
      mv -- "$name.part" "$name"
    fi
  done
  python3 - "$commit" "${files[@]}" <<'PY'
from pathlib import Path
import hashlib
import json
import sys
import tarfile

commit, *packages = sys.argv[1:]
digests = dict(line.split("  ", 1)[::-1] for line in Path("SHA256SUMS").read_text().splitlines())
for name in packages + ["fireclaw-sim-turtlebot3-burger-v1.tar.gz"]:
    if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digests[name]:
        raise SystemExit("Checksum mismatch: " + name)
    if name in packages:
        with tarfile.open(name, "r:gz") as archive:
            manifest = json.load(archive.extractfile(name[:-7] + "/installation.json"))
        if manifest["source_commit"] != commit or not name.endswith("-" + manifest["target"] + ".tar.gz"):
            raise SystemExit("Release mismatch: " + name)
    print("Verified", name)
PY
)
test "$(git rev-parse HEAD)" = "$commit"
mkdir -p "$latest"
for name in "${files[@]}"; do
  cp --reflink=auto -- "$out/$name" "$latest/.$name.tmp"
done
for name in "${files[@]}"; do
  mv -f -- "$latest/.$name.tmp" "$latest/$name"
done
printf 'Verified %s in %s/%s\n' "$tag" "$PWD" "$latest"
