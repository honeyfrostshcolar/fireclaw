# 多线激光雷达建图与地形分析

这套插件供 ROS 1 Noetic 仿真和回放使用。启动一次后，建图、地形观测和路径预览共用一份配准结果。默认关闭，实机模式不会注册这三个工具。插件没有底盘速度接口。

## 在这台机器上检查

从 FireClaw 根目录执行。已下载源码时可断网运行。

```bash
bash extensions/lidar-terrain/setup.bash --offline --check
```

脚本单线程编译，生成本地 `ros_ws/install`，检查 FireClaw 部署配置，再启动两个隔离的回环 ROS Master，逐个完成测试后退出。测试专用的操作员确认仅用于这两个回环环境。不会改写系统目录、实车配置、个人启动脚本或正在使用的 ROS Master。可在输出末尾找到 `results/lidar-terrain/run.*/`。

| 报告或文件 | 可以核对的内容 |
| --- | --- |
| `ramp/summary.json` | 合成斜坡和障碍场景、前方缺失地面、规划节点离线、点云中断、具身记忆证据 |
| `upstream/summary.json` | small_gicp 的两帧 PLY 样例、上游参考平移与实测偏差。重复发布两帧供接口保持在线，独立样本仅有一对 |
| `*/maps/*.bt` | 通过 OctoMap 回读的三维占据地图。每次保存生成新文件 |
| `*/embodied.jsonl` | 网关自动记录的操作及证据，包含地图哈希、观测、路径或拒绝原因 |

`no_supported_path` 是前方没有足够地面点时预期的拒绝。最终检查两份摘要的 `passed`。地图回读要求分辨率、节点数、文件哈希均一致，并且存在已占用和空闲叶节点。合成位移误差阈值为 3 cm，上游单对样例为 10 cm。这里只检验软件接口和样例配准。

## 在另一台设备上安装

需要 Linux、ROS Noetic、catkin、CMake 3.16 以上、C++17、OpenMP、Eigen、PCL、`patch` 和 Python。ROS 依赖包括 `pcl_ros`、`pcl_conversions`、`tf`、`tf2_sensor_msgs`、`message_filters`、`nodelet`、`laser_geometry` 与消息生成工具。网关自检另需 Python 3.10 以上，安装本项目 Python 依赖并能导入 `rospy`。脚本优先使用当前 Python，也能识别本机已有的 Conda 环境 `py310`。如有多个环境，可设置 `FIRECLAW_PYTHON` 为解释器路径。

- 使用离线源码包时，解压后进入包含 `extensions` 的目录，运行上面的命令。包内含本次 FireClaw 核心、插件和四份上游归档。ROS、编译器、Python 解释器及第三方 Python 库由目标机器提供。
- 从仓库新检出时，首次联网执行 `bash extensions/lidar-terrain/setup.bash --check`。脚本按 [sources.json](sources.json) 下载并核对 SHA-256，把原始归档放在 `ros_ws/vendor`。只编译可省略 `--check`。
- 从一台机器复制到另一台时只需携带源码和四份归档。安装目录包含本机路径，请在目标设备重新编译。部署描述允许 x86_64 和 aarch64，已在 Ubuntu 20.04 x86_64 验证。ARM64、麒麟和实车尚待单独验证。

## 接入自己的回放点云

1. 使用隔离的仿真 ROS Master，确认输入来自已知雷达。输入为小端 `sensor_msgs/PointCloud2`，`x/y/z` 各为一个 FLOAT32，单位为米。示例假定雷达水平安装、向前为 x、向左为 y、高度约 0.6 m，水平偏移为零。安装姿态不符时由上游完成标定和坐标变换。
2. 复制 [回放配置](config/replay.toml) 并保持相对路径有效。在 `deployment.bindings.lidar` 填入点云话题、雷达帧名和投影高度范围。保留 `deployment.mode = "simulation"`。如使用命名空间，设 `robot.sensor_discovery.topic_namespace = "/r1"`、`lidar.namespace = "/r1/fireclaw_lidar"`，同时将 `point_cloud_topic` 改为 `/r1/fireclaw_lidar/registered`，并将原始话题改到对应机器人下。
3. FireClaw 用 [运行时描述](fireclaw.runtime.json) 解析编译后的包和参数。单独查看 ROS 输出时可运行以下命令，按回放数据替换两个输入参数。启动前确认当前 ROS Master 与现场设备隔离。不要同时启动两套相同名字的节点。

```bash
source /opt/ros/noetic/setup.bash
source extensions/lidar-terrain/ros_ws/install/setup.bash --extend
roslaunch fireclaw_lidar_terrain observe.launch points:=/points lidar_frame:=test_lidar
```

4. 机器人网关须加载该插件和上面的仿真 Profile，使用已接入仿真 ROS 的执行模式。普通 dry-run 只验证计划，不会采集数据。自检脚本有可运行的完整网关示例。原始点云不直接授予任何规划或行驶能力。

| 操作 | FireClaw 工具及输入 | 输出 |
| --- | --- | --- |
| 保存三维地图 | `save_lidar_map`，空对象 | 当前本地八叉树、时间、帧数、雷达位置、文件路径与 SHA-256 |
| 查看周边地形 | `inspect_lidar_terrain`，空对象 | 同一时间的地面、抬高、障碍或落差、未知样本计数及投影距离 |
| 预览短路径 | `preview_terrain_path`，例如 `{"forward_m":2,"left_m":0}` | 距离范围 0.5 至 3 m，向前分量至少 0.1 m。返回车体水平坐标系中的首段候选和时间，首段通常最多 1 m |

`/fireclaw_lidar/terrain` 的 intensity 表示相对地面高度差，缺测标记为 1.5。高度差至少 0.15 m 计入障碍或落差，0.08 至 0.15 m 计入抬高，其余为地面候选。统计单位是算法采样点，不能据此数出障碍物个数。投影节点 `/fireclaw_lidar/projection` 从 `/fireclaw_lidar/filtered` 生成 `/fireclaw_lidar/scan`。如另做平地投影验证，`projection_source_topic` 应指向这个经过滤的点云。仿真示例保持 `uneven`，不会把投影接入二维运动工具。

## 运行边界

- 地图原点 `fireclaw_lidar_origin` 是第一帧有效雷达位置。分辨率 0.10 m，量程截取 0.2 至 20 m。逐帧 GICP 累积会漂移，没有 IMU 去畸变、回环、全局重定位或跨次拼图。请勿将 `.bt` 用作 `navigation.map_file` 的二维 YAML。
- 消息超过 1 秒、时间倒退、帧名不同、多个输入发布者、配准未收敛或内点不足时不采纳。连续跟踪间断超过 2 秒或八叉树超过 200 万节点时停止更新，需重新启动独立回放。工具的 ROS 等待上限为 6 秒，取消不再等待结果。外部建图进程由启动方管理。
- 路径预览采用 CMU 预计算曲线及示例车体尺寸，额外检查候选中心和两侧的地面支撑。遮挡、陡坡、碎石、坑洞、悬空障碍和车身扫掠均应另做实测。预览不表示到达、通行许可或完整三维运动规划。没有编译路径跟随器，也没有发布 `cmd_vel`、`move_base` 目标或全局 TF。

## 上游与本地改动

| 原始项目 | 版本与许可信息 | 采用部分 |
| --- | --- | --- |
| [small_gicp](https://github.com/koide3/small_gicp/releases/tag/v1.0.0) | v1.0.0，MIT | GICP 配准、下采样、参考点云 |
| [OctoMap](https://github.com/OctoMap/octomap/tree/v1.9.8) | v1.9.8，库为 New BSD | 概率占据八叉树、二进制读写 |
| [CMU Ground Based Autonomy](https://github.com/jizhang-cmu/ground_based_autonomy_basic/tree/7ae94b72206430a399ae012f49715cf51fadb0e0) | Noetic，两个包的 package.xml 声明 BSD | 地形分析与局部候选路径。[补丁](patches/cmu.patch) 改为按时间戳同步、请求编号匹配并移除通用控制输入和路径发布 |
| [pointcloud_to_laserscan](https://github.com/ros-perception/pointcloud_to_laserscan/tree/bb361b4668308d80a1db78e34bccf1171a2d9a9b) | ROS 1 lunar-devel，BSD | 高度切片和投影。[补丁](patches/scan.patch) 检查扇区上界索引 |

源码归档保留原始许可和包元数据。CMU 仓库未找到单独的根目录许可证，向外分发前应核对源码与路径数据的许可范围。此处使用固定版本，ROS 1 分支的后续维护情况需要单独评估。
