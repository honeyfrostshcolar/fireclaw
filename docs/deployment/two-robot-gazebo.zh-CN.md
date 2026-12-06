# Gazebo 双机器人独立任务规划与并行执行

本配置总共两台 TurtleBot3 Burger。Mission Agent 统一接收指令并分配任务；每台机器人有独立的 Robot Gateway、Robot Agent、导航运行时、相机、定位和任务存储。第一台保留原身份和历史数据。

| 配置项 | 第一台 | 第二台 |
| --- | --- | --- |
| Robot ID | `gazebo_turtlebot3` | `gazebo_turtlebot3_2` |
| Gazebo model | `turtlebot3_burger` | `turtlebot3_burger_2` |
| Robot Gateway | `http://127.0.0.1:8765` | `http://127.0.0.1:8767` |
| 私有配置 | `fireclaw.sim.toml` | `fireclaw.sim.robot2.toml` |
| ROS namespace | `/` | `/robot2` |
| Navigation action | `/move_base` | `/robot2/move_base` |
| 相机 | `/camera/image_raw` | `/robot2/camera/image_raw` |
| 激光 | `/scan` | `/robot2/scan` |
| TF base | `base_footprint` | `robot2/base_footprint` |
| TF odom | `odom` | `robot2/odom` |
| 存储目录 | `data/robots/gazebo_turtlebot3/` | `data/robots/gazebo_turtlebot3_2/` |
| 默认初始位置 | `(-2.0, -0.5)` | `(-2.0, 0.8)` |

两台共用同一张 `map` 坐标系。Mission Gateway 仍使用 `http://127.0.0.1:8766`。第二台定位缺失时报告未知，不会借用第一台的全局 TF；第二台传感器发现通过 `robot.sensor_discovery.topic_namespace = "/robot2"` 限定归属。

## 状态读取与启动等待

Robot Gateway 在 ROS Runtime 启动后持续订阅已映射的传感器，后台每秒刷新话题图。
`/state` 读取内存中的观测，按接收时间和 ROS 消息时间重新检查新鲜度；不再在每次
查询时运行 `rostopic echo`、等待下一帧或等待 TF 到来。缺少首帧、消息过期、仿真
暂停、话题图过期时返回未知或降级状态，任务准入和执行授权仍需要新鲜证据。
两台 Gateway 的就绪探查并行执行，确认执行时也会重新读取状态。

这部分是通用 ROS Adapter 和多机器人状态读取的优化，编队 Plugin 的工具参数和算法
替换接口保持不变。显式传感器诊断命令仍可使用 CLI 发现。`message_timeout_seconds`
在常驻订阅模式下限制后台图查询的网络超时（至多 1 秒）；传感器新鲜度仍按健康
策略判断，默认 2 秒，不会通过调大网络超时延长有效期。

2026-11-05 的隔离双机 Gazebo 实测，每台 21 次 `/state` 查询（包含跨过旧 5 秒缓存
有效期的一次查询）：优化前 P95 约 3.5–3.6 秒，优化后约 11–14 毫秒；双机检查
约 13–15 毫秒，完整 Mission 就绪检查约 11 毫秒。纯传感器快照平均约 0.18 毫秒。
这是本机观测，在线模型推理、首次 ROS/TF 初始化和物理运动另行计时。

记录及复现入口：`results/formation-abc-swarm/performance-20261105/` 和
`extensions/formation-abc-swarm/validation/verify_fireclaw.py --cases state_latency`。
该验收脚本始终创建私有 ROS master、仿真和数据目录。更新后重启两台 Robot Gateway
及 Mission Gateway 即可加载代码；Gazebo 可继续运行。

## 确认与共同授权的计时

控制台把本地计时写入历史文件旁的 `data/mission/console-timing.jsonl`，分别记录预览
结果到达、开始确认提示、收到确认输入、发送确认请求和收到响应。记录不包含命令
全文、Provider 凭据或一次性计划令牌。诊断写入失败不会改变任务授权结果。

确认响应中的 `confirmation_timing` 记录服务端开始处理的时间，以及令牌绑定、Profile、
现场就绪复查、任务图校验、计划消费和入队各阶段耗时。`consumed_at` 表示复查完成后
计划被接收的时间，不能视为操作者按下确认或服务端收到请求的时间，也不能据此
扣除“人工确认耗时”。各进程内部用 monotonic 计时；跨主机拼接 UTC 时间需要时钟同步。

Robot 的 `authorization.approved` 事件附带 `authorization_timing`，区分收到授权 RPC、
等待任务锁、等待 Runtime 事务锁、权限与动作绑定校验和签名签发。共同授权还包含
Mission 调度器发现待授权状态、等待同组成员和下发 RPC 的时间，不能全部算成权限
计算。它仍保留同组准备屏障、最新 Robot 请求绑定和一次性授权检查。

Mission 历史日志保持原 JSONL 格式，通过有文件版本检查的索引查询当前任务。
每次读取检查文件元数据；追加时验证原始前缀并只解析新增记录，改写、截断或替换
会重建索引，损坏数据报错。初次历史加载单独计时。2026-11-05 以约 74 MiB 的真实
历史副本在隔离 Gazebo 验收，服务端确认约 39 ms，共同授权约 0.37 s，权限与签名
约 0.7–2.3 ms。模型使用确定性响应，完整编队成功。这些数值属于本地验收，下一次
在线模型任务需按新埋点复核。

加载这次优化和计时需要重启两台 Robot Gateway、Mission Gateway 与 Mission 控制台；
Gazebo 可以继续运行，无需重新生成编队参数或替换算法。

## 配置准备

本次已完成当前工作区的配置准备：原 `fireclaw.sim.toml` 注册两个 capability profiles，生成的第二台私有配置继承现有 Provider 设置，同时分离 ROS 接口和本地状态。

在其他同类部署上，先准备可用的单机器人 `fireclaw.sim.toml`，再运行：

```bash
python tools/simulation/prepare_two_robot_config.py --config fireclaw.sim.toml --output fireclaw.sim.robot2.toml
```

该工具只接受显式 `simulation` 部署，不启动服务。生成文件含继承的凭据，权限为 `0600`，已被 `.gitignore` 排除；已有输出默认拒绝覆盖，明确需要重新生成时才加 `--force`。原始配置的其他设置和注释保留。

当前部署已针对实际双机器人预览中的输出截断设置：

```toml
[planner]
type = "llm"
max_output_tokens = 8192
```

当前两份仿真配置固定使用 `particle-ai/particle-1:free`，模型目录为 `examples/model_catalogs/openrouter-particle-1-free.json`，目录中的应用输出上限也是 `8192`，实际请求取规划预算和目录上限的较小值。省略规划预算时保留原默认 `3072`；输入上下文窗口和单次输出上限是两项不同的限制。更换模型后需要重启 Mission Gateway 和两个 Robot Gateway，使规划、Robot Agent 与视觉调用加载同一个模型；Gazebo 无须重启。

## 启动

等待当前任务结束，在原终端用 `Ctrl+C` 停止旧的单机器人 Gazebo、Robot Gateway 和 Mission Gateway，再启动下面的组合。不要在同一个 ROS master 下同时启动旧世界和新世界。

终端 1 运行 Gazebo/ROS 原生工具，使用系统 Python；终端 2、3 运行 FireClaw，使用 `py310` 并加载 ROS。不要让所有终端共用 Conda 的 Python 解释器。把 `/path/to/fireclaw-master` 换成仓库路径。

终端 1：加载 ROS 并启动一个世界及两台机器人、两套导航：

```bash
cd /path/to/fireclaw-master
source /opt/ros/noetic/setup.bash
source extensions/navigation-move-base/ros_ws/devel/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
export TURTLEBOT3_MODEL=burger
env PATH="/usr/bin:/bin:$PATH" /opt/ros/noetic/bin/roslaunch "$PWD/extensions/navigation-move-base/launch/fireclaw_two_robot_world.launch" gui:=true rgb_camera:=true
```

这里的 `env PATH=...` 只影响这次 Gazebo 启动及其子进程，让 `xacro` 和 `spawn_model` 的 `#!/usr/bin/env python3` 选择 `/usr/bin/python3`。即使终端已经激活 `py310`，也不会因其中缺少 `defusedxml` 而无法展开机器人模型；它不会改变其他终端的环境。

终端 2、3：各自先初始化 FireClaw 环境：

```bash
conda activate py310
cd /path/to/fireclaw-master
source /opt/ros/noetic/setup.bash
source extensions/navigation-move-base/ros_ws/devel/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
```

每个 Robot Gateway 终端都需要在激活 Conda **之后** source ROS，避免 `ModuleNotFoundError: No module named 'rospy'`。工作区的 ROS 包和导航插件应已按现有单机器人部署完成构建。

终端 2：第一台 Robot Gateway：

```bash
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.toml"
```

终端 3：第二台 Robot Gateway：

```bash
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.robot2.toml"
```

终端 4：进入仓库并使用 `py310`，启动 Mission Gateway：

```bash
python -m fireclaw_core serve --config "$PWD/fireclaw.sim.toml"
```

终端 5：使用 `py310` 打开 Mission 控制台：

```bash
python -m fireclaw_core mission --server http://127.0.0.1:8766
```

首次检查两台 `/state` 中的 `robot_id`、`robot_state.pose` 和传感器证据是否分别对应上表。`/health` 只代表进程存活；等两台定位、激光和导航都准备好再执行任务。

## 分别规划、同时执行

先使用已经验收过的分离目标，在 Mission 控制台输入：

```text
两台机器人同时分别巡检：gazebo_turtlebot3 到当前 map 坐标 (-1.7, -0.8)，gazebo_turtlebot3_2 到当前 map 坐标 (-1.7, 1.1)。每台只负责自己的目标，任务之间没有先后依赖。请先生成计划供我确认。
```

检查预览中有两个子任务、机器人 ID 与目标绑定正确，且两个任务没有相互依赖、属于同一个 `execution_group`，再按控制台流程确认。已有 Mission Scheduler 负责并行提交，每台 Robot Agent 独立处理自己的结构化任务。确认不绕过 Robot Gateway 的精确动作授权与 SafetyGate。

操作员确认封存计划后，同组机器人先各自完成本地规划与准备；较快准备好的机器人等待同组其他任务准备完成，随后调度器并发转发各自的精确任务授权。已经终止的子任务保留其结果，其他独立任务继续使用现有失败处理策略。放行前再次检查取消请求，已经发出的请求仍按现有取消流程处理；授权过期与恢复时的当前状态、安全检查仍由 Robot Gateway 执行。该机制减少准备耗时差异造成的先后运动，实际起步仍可能受网络和执行前复核影响，不承诺严格同时起步。

随后可以分别给两台分配不同的可执行巡检任务。任务中的机器人身份应使用上表的 ID；启动阶段先避免交叉路线，便于观察独立执行和反馈。

## 本次验证与边界

2026-10-27 的隔离 Gazebo 验收使用独立 ROS/Gazebo master、两个真实 Robot Gateway 进程和确定性规划，通过实际 `move_base` 执行两个目标：

- 恰好生成两个机器人；两套激光、TF 和 `640 × 480` RGB 图像均可读，第二套 frame 带 `robot2/` 前缀。
- 两个 Robot task 和 Mission 均完成；目标位置误差分别 `0.0377 m`、`0.0395 m`。
- 实际 odometry 运动时间窗重叠 `0.873 s`。摘要：`results/two-robot-gazebo/run-20261027-3/summary.json`。
- 独立的 live `openrouter/free` 检查使用合成状态、生产规划器默认 `3072` 输出预留，正确生成两个 ID 各自对应目标、同属组 `0` 的计划，没有物理下发。摘要：`results/two-robot-planning/run-20261027-3/summary.json`。

复验运动链路时，先在 `py310` 下 source 上述 ROS 环境，并选择一个不存在的输出目录。验证脚本使用 FireClaw Python；其派生的 ROS 工具使用系统 Python：

```bash
env PATH="/usr/bin:/bin:$PATH" "$CONDA_PREFIX/bin/python" tools/simulation/verify_two_robot_gazebo.py --output-dir results/two-robot-gazebo/new-run --run-motion --rgb-camera
```

该工具自行启动并回收它拥有的仿真进程，不连接现有 ROS master。复验在线模型规划：

```bash
python tools/simulation/verify_two_robot_planning.py --config fireclaw.sim.toml --output-dir results/two-robot-planning/new-run
```

上述证据分别验证运动执行与模型规划，尚未证明完整在线模型闭环的长期稳定性。免费路由实际模型可能变化。当前是两套独立 `move_base` 的工程集成，尚无多机器人联合轨迹规划、通道预约或死锁处理；不能据此声称已经解决协同避碰，也没有实机验证。
