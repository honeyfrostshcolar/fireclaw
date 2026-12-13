#!/usr/bin/env bash
# Keep the ROS overlay, simulator and all test evidence local to this checkout.
set -eo pipefail
plugin="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd -- "$plugin/../.." && pwd)"
lidar="$root/extensions/lidar-terrain"
offline=()
gui=()
all=false
for option in "$@"; do
  case "$option" in
    --offline) offline=(--offline) ;;
    --all) all=true ;;
    --gui) gui=(--gui) ;;
    *) echo "Usage: bash check.bash [--offline] [--gui] [--all]" >&2; exit 2 ;;
  esac
done
set --
if [[ ! -f /opt/ros/noetic/lib/libgazebo_ros_openni_kinect.so ]]; then
  echo "ROS Noetic gazebo_plugins is required." >&2
  exit 1
fi
if [[ -z "$DISPLAY" ]]; then
  echo "Gazebo RGB-D needs an X display. Start from a desktop or use xvfb-run -a." >&2
  exit 1
fi
mkdir -p "$root/results/terrain-gazebo"
result="$(mktemp -d "$root/results/terrain-gazebo/bay.XXXXXXXX")"
echo "Gazebo results: $result"
export ROS_HOME="$result/ros"
mkdir -p "$ROS_HOME"
bash "$lidar/setup.bash" "${offline[@]}"
source /opt/ros/noetic/setup.bash
source "$lidar/ros_ws/install/setup.bash" --extend
export PYTHONPATH="$root/src${PYTHONPATH:+:$PYTHONPATH}"
python="${FIRECLAW_PYTHON:-python3}"
probe='import sys; assert sys.version_info >= (3, 10); import fireclaw_core, numpy, PIL, rospy, tf2_ros, message_filters, gazebo_msgs.msg, fireclaw_lidar_terrain.msg'
if ! "$python" -c "$probe" 2>/dev/null && [[ -z "$FIRECLAW_PYTHON" ]] && command -v conda >/dev/null; then
  python="$(conda info --base)/envs/py310/bin/python"
fi
if ! "$python" -c "$probe"; then
  echo "Set FIRECLAW_PYTHON to Python 3.10+ with ROS and FireClaw dependencies." >&2
  exit 1
fi
if ! (cmake -S "$plugin/gazebo" -B "$plugin/build" -DCMAKE_BUILD_TYPE=Release -DPYTHON_EXECUTABLE=/usr/bin/python3 &&
      cmake --build "$plugin/build" -j1) > "$result/build.log" 2>&1; then
  tail -40 "$result/build.log" >&2
  exit 1
fi
failures=0
run_terrain_scenario() {
  local name="$1"
  shift
  echo "Running $name with isolated ROS and Gazebo"
  if ! "$python" -u "$plugin/validation/run.py" --output "$result/$name" "${gui[@]}" "$@" 2>&1 | tee "$result/$name.log"; then
    failures=$((failures+1))
  fi
}
run_terrain_scenario original
if "$all"; then
  run_terrain_scenario mirrored --mirror
  run_terrain_scenario gap --gap
  run_terrain_scenario cancel --cancel-after 0.65
fi
"$python" "$plugin/validation/report.py" "$result"
echo "Scenarios outside acceptance criteria: $failures. Evidence: $result"
exit "$failures"
