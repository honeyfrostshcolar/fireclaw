# ROS1 自主探索插件

这套插件面向单台 ROS 1 机器人的二维前沿自主探索与实时建图，支持 Gazebo Classic 仿真（TurtleBot3 Burger）与实机模式（`slam_gmapping` + `move_base` + `explore_lite`）。
`gmapping` 从激光与里程计生成 `/map`，上游 `explore_lite` 选择前沿，
`move_base` 负责路径规划和避障。仿真下 RGB-D 相机可同时向 FireClaw 的 `rgb-vlm`
插件提供观测；实机模式下需搭配 `ros1-hardware-safety` 并在完成安全验收后方可开启 `real_exploration_enabled = true` 与 `dry_run = false`。

## 启动

依赖 ROS Noetic 的 `gmapping`、`map_server`、`move_base`、`explore_lite`，
以及仓库的 TurtleBot3 Gazebo 工作空间。编译并加载机器人工作空间后，启动
本插件的在线建图场景。

```bash
source /opt/ros/noetic/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash --extend
roslaunch extensions/exploration-explore-lite/launch/fireclaw_exploration_world.launch
```

如果系统没有 `explore_lite`，可在独立 catkin 工作空间用
[m-explore 的 Noetic 源码](https://github.com/hrnr/m-explore/tree/712bdd41027b645c9c876a4c0071478f090825ea/explore)
编译 `explore` 包。本原型验证使用提交 `712bdd41027b645c9c876a4c0071478f090825ea`。
在启动 FireClaw 的 shell 中加载该工作空间的 `devel/setup.bash --extend`。

将 `fireclaw.exploration.explore-lite` 加到现有仿真配置的
`plugins.selected` 中，确保 `plugins.paths` 包含本插件或其父目录。
在该配置中启用插件，并将 ROS1 Gateway 连到上述 Gazebo master。

```toml
[plugins.config."fireclaw.exploration.explore-lite"]
enabled = true
output_dir = "~/fireclaw/maps"
```

操作员可给指定机器人发出「自主探索这个区域并保存地图，最多 180 秒」。
对应的任务类型是 `frontier_exploration`，物理 Tool 为
`explore_unknown_area(duration_seconds)`，状态 Tool 为 `get_exploration_status`。
验证目标落图时，同时启用 `rgb-vlm` 的 `depth_grounding_enabled` 和仿真
具身记忆。启动文件已经打开 RGB-D 相机。

## 地图与结束条件

每次运行生成独立目录（默认位于 `~/fireclaw/maps/<run_id>/`），包含 `explore.log` 以及可保存时的 `map.yaml` 和
`map.pgm`。结果包括已知栅格、已知面积、派发的导航目标数和停止原因。
输出目录由部署配置指定（默认统一归集到 FireClaw 标准地图目录 `~/fireclaw/maps/`，便于后续直接用于导航）。前沿规划器停止表示本次探索结束。以雷达可观测和
机器人可达的区域解释地图，封闭或遮挡后的区域可能仍是未知。

探索期间占用机器人运动与本地导航资源。操作员取消、达到时限或者传感器反馈
中断时，插件结束规划进程，并用新的 `move_base` 状态和里程计确认停稳。
目前绑定到单机器人 Gazebo 图中的 `/scan`、`/odom` 和 `/move_base`。
火焰、伤员和室内消防栓箱是仿真观察目标。

## 仿真验收

加载 ROS Noetic、机器人和 `explore_lite` 工作空间后，从仓库根目录运行下列命令。
使用能导入 FireClaw、ROS1、NumPy 和 Pillow 的 Python 3.10 或更新环境。

```bash
PYTHONPATH="src${PYTHONPATH:+:$PYTHONPATH}" python \
  extensions/exploration-explore-lite/validation/run_gazebo_smoke.py \
  --output results/fireclaw-exploration/my-run
```

脚本启动独立的 Gazebo 与 ROS master，经 Gateway 提交和确认探索任务。
测试识别器只从 Gazebo 相机的 JPEG 检测三种着色道具。坐标来自已有 RGB-D
深度与 TF 投影，写入 FireClaw 具身记忆。此试验衡量联动与定位，真实 VLM 的
识别精度需另行测量。可加 `--cancel-after 3`，在派发首个导航目标后取消并
检查停稳。每次运行使用一个新的输出目录。
