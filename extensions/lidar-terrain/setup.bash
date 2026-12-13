#!/usr/bin/env bash
# Build a local, unsourced-by-default ROS overlay. No global package changes.
set -eo pipefail
plugin="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd -- "$plugin/../.." && pwd)"
offline=()
check=false
for option in "$@"; do
  case "$option" in
    --offline) offline=(--offline) ;;
    --check) check=true ;;
    *) echo "Usage: bash setup.bash [--offline] [--check]" >&2; exit 2 ;;
  esac
done
if [[ ! -f /opt/ros/noetic/setup.bash ]]; then
  echo "ROS Noetic was not found in /opt/ros/noetic." >&2
  exit 1
fi
for tool in cmake g++ patch; do
  command -v "$tool" >/dev/null || { echo "Missing dependency: $tool" >&2; exit 1; }
done
if [[ -f "$root/src/fireclaw_core/__init__.py" ]]; then
  export PYTHONPATH="$root/src${PYTHONPATH:+:$PYTHONPATH}"
else
  root="$PWD"
fi
mkdir -p "$root/results/lidar-terrain"
result="$(mktemp -d "$root/results/lidar-terrain/run.XXXXXXXX")"
export ROS_HOME="$result/ros"
mkdir -p "$ROS_HOME"
# Noetic setup scripts use positional arguments, so keep ours out of scope.
set --
source /opt/ros/noetic/setup.bash
echo "Building for $(uname -m). Log: $result/build.log"
if ! /usr/bin/python3 "$plugin/build.py" "${offline[@]}" >"$result/build.log" 2>&1; then
  tail -40 "$result/build.log" >&2
  exit 1
fi
echo "Overlay available at $plugin/ros_ws/install/setup.bash"
if ! "$check"; then exit 0; fi
source "$plugin/ros_ws/install/setup.bash" --extend
python="${FIRECLAW_PYTHON:-python3}"
probe='import sys; assert sys.version_info >= (3, 10); import fireclaw_core, numpy, rospy, fireclaw_lidar_terrain.msg'
if ! "$python" -c "$probe" 2>/dev/null && [[ -z "$FIRECLAW_PYTHON" ]] && command -v conda >/dev/null; then
  python="$(conda info --base)/envs/py310/bin/python"
fi
if ! "$python" -c "$probe"; then
  echo "Set FIRECLAW_PYTHON to a Python 3.10+ executable with FireClaw and ROS Python dependencies." >&2
  exit 1
fi
echo "Running isolated ROS tests with $python"
"$python" "$plugin/validation/run_ros_smoke.py" --output "$result/ramp"
"$python" "$plugin/validation/run_ros_smoke.py" --output "$result/upstream" --upstream
echo "Checks passed. Reports and maps: $result"
