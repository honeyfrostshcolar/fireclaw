# 编队工具的启用与使用

插件注册、Gateway 启动和只读查询都不会启动编队参与进程。每个入选机器人分别授权 `execute_formation`，按需启动或复用健康节点。节点只驱动本车，空闲时不发布速度。每个任务持续持有本车的 `robot_motion` 和 `local_navigation`，直到确认全队安全停车。

## 从便携包开始

完整解压后双击 **编队自检.sh**，或在解压目录执行 `./fireclaw formation-check`。看到双车和三车计划通过，说明安装包已能加载编队插件和换领工具。自检不连接车辆，也不需要 ROS、模型或网络。

**需要实际运行编队仿真时**，请在准备好 ROS 1 Noetic、Gazebo、Catkin 和编译依赖的仿真电脑上操作。以下命令中的仓库根目录也可用解压目录。使用能导入 `rospy` 的独立 Python 3.10 环境，安装包内的同版本应用 wheel。安装依赖可能需要网络，不要替换系统 Python。

```bash
source /opt/ros/noetic/setup.bash
python -c 'import rospy'
python -m pip install ros-support/fireclaw-*.whl
export SETUPTOOLS_USE_DISTUTILS=stdlib
catkin_make -C robots/turtlebot3_burger/ros_ws -DPYTHON_EXECUTABLE=/usr/bin/python3
cp -n fireclaw.sim.example.toml fireclaw.sim.toml
```

然后继续下一节构建编队运行时，按[自主选队步骤](#让-agent-自主选队)准备配置。标准单车仿真向导和三车编队场地分别启动。不要把仿真配置用于实车。PPO 领航切换另需可信的 `leader_switch` 工程和权重，普通选队不需要。

## 构建

从仓库根目录使用系统 Python 构建：

```bash
source /opt/ros/noetic/setup.bash
export SETUPTOOLS_USE_DISTUTILS=stdlib
catkin_make -C extensions/formation-abc-swarm/ros_ws -DPYTHON_EXECUTABLE=/usr/bin/python3
```

运行时是独立 ROS package `abc_formation_runtime`。可信候选车辆、话题、坐标系、场景和边界来自部署端绑定文件。Agent 只能选择其中的成员和队内顺序，无法改话题、控制增益或速度上限。

从 v0.2 升级到 v0.3 时，除重启三个 FireClaw Gateway，还要停止旧编队参与
进程并使用新构建的运行时。绑定摘要新增了算法配置，旧参与节点不会被自动
接管。若旧任务为 `lost`，先按下文恢复步骤核对停车和急停，再恢复任务准入。

## 让 Agent 自主选队

使用三车示例时，Agent 每次可选择其中两辆或三辆。第一辆入选车初始领航。更换成员需要重新预览、确认并授权。三辆车共同执行任务时，启用下方的 PPO 观察节点后可以在行进中交接领航，已授权成员不变。

1. 先确认旧任务已经结束、全队停稳，停止旧的参与节点、Gateway 和仿真世界。按上节构建。保留已有双车仿真配置，缺少第二份时可先运行 `python tools/simulation/prepare_two_robot_config.py`。下面在仓库根目录执行。

```bash
cp -n fireclaw.sim.robot3.example.toml fireclaw.sim.robot3.toml
python extensions/formation-abc-swarm/tools/prepare_gazebo_config.py \
  --member-config fireclaw.sim.toml \
  --member-config fireclaw.sim.robot2.toml \
  --member-config fireclaw.sim.robot3.toml
```

2. 核对预览的三个文件，给同一命令追加 `--write` 才会写入。三份配置按候选池顺序提供，示例 Gateway 端口分别为 8765、8767、8769。Mission 所用的 `fireclaw.sim.toml` 需要配置支持工具调用的模型并启用 `[planner]` 中的 `type = "llm"`。请在 `provider.catalog` 指向的模型目录中填写服务实际支持的上下文窗口。三车验收用 32K 测试窗口，默认 8K 在完整仿真状态下可能不足。遇到输入预算不足时先核对模型和目录，保留安全上下文。
3. 每个终端都按下方加载 ROS。第一条启动专用开阔场地。其余五条分别在不同终端启动三个 Robot Gateway、Mission Gateway 和操作台。

```bash
source /opt/ros/noetic/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
source extensions/formation-abc-swarm/ros_ws/devel/setup.bash --extend

env PATH="/usr/bin:/bin:$PATH" roslaunch "$PWD/extensions/formation-abc-swarm/launch/formation_simulation.launch" fleet:=true gui:=true
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.toml"
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.robot2.toml"
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.robot3.toml"
python -m fireclaw_core serve --config "$PWD/fireclaw.sim.toml"
python -m fireclaw_core mission --server http://127.0.0.1:8766
```

4. 可以说“请根据任务和车况自行选队，编队前往 map 坐标 (0.2, -0.5)，朝向 0”。也可以要求“留一辆车待命”或指定成员。确认前检查人数、领航、前后顺序、所有目标槽位和路线空间。每名入选成员应有一条并行任务，待命车应当没有编队任务。模型提案与操作者要求不符时，请拒绝并重新规划。

### 候选池与执行边界

- `config/gazebo_fleet.json` 定义候选池。名单中的第一项无需参加每次任务。旧的 `config/gazebo_two_robot.json` 使用 `fixed_order: true` 保留原顺序。扩展时可通过 `--binding-file` 指定可信绑定文件，并按绑定顺序为每台车提供一组 `--member-config` 和 `--profile`。各车须使用相同绑定、算法、场景与共享坐标系，各自拥有独立的话题和坐标帧。
- 模型先读候选车辆，再结合任务快照的权限、在线状态、任务位、急停、能力与目标选择队员。检查结果只是规划参考。所有入选车辆必须分别授权并确认同一任务、名单、顺序和目标。任何一辆失联都不会触发自动缩编继续行驶。
- 车距 0.6 米，N 辆车的首尾中心间距为 `0.6 × (N − 1)` 米。目标槽位越界会拒绝任务。局部避障不能证明整条路线可通行。插件没有写死三车上限，通用任务图最多 32 个节点，每阶段每辆车占一个节点，实际规模还受场地、通信和模型上下文限制。
- `fleet:=true` 使用专用开阔场地，双车的圆柱障碍场地仅适用于 `fleet:=false`。三车直行和停车测试使用真实 Gazebo 物理仿真与预设的模型回复，四车只验证了离线控制。更复杂环境、大规模车队和实车性能有待验证。

### 在独立仿真中复测

在已激活 Python 3.10 环境并加载上述 ROS 设置后执行，输出目录须为新目录。

```bash
env PATH="/usr/bin:/bin:$PATH" PYTHONPATH="$PWD/src:$PYTHONPATH" "$CONDA_PREFIX/bin/python" \
  extensions/formation-abc-swarm/validation/verify_fireclaw.py \
  --output-dir results/formation-abc-swarm/fleet-check --run-motion \
  --cases fleet_pair fleet_three fleet_scan_loss
```

同一候选池先派两辆，再派三辆，最后中断队尾的激光输入。最后一项预期任务失败、全队停稳。默认不调用在线模型。显式追加 `--model-config fireclaw.sim.toml` 会将仿真任务和规划上下文发送给配置的模型，额外检查自主选队预览，模型输出不直接控制仿真运动。

## 三车 PPO 领航建议

**适用范围**为专用的 `formation_fleet_arena_v1` Gazebo 场地、默认 ABC 控制器和恰好三辆入选车。观察节点默认不启动。三车示例绑定已启用 `leader_handover`，启动 PPO 后，符合条件的建议可触发三车自动换领。只需观察时，把所有参与节点和观察节点共用的绑定文件中的 `leader_handover` 设为 `false` 后重启。运动租约和速度输出始终归各车参与节点。实车模式不注册本插件。

### 启动

1. 从旧版本升级时先结束任务并确认车辆已停稳。停止旧仿真、参与节点和 Gateway。按本页「构建」重编译，所有节点使用相同版本。v0.8.0 更新了交接协议和 ROS 消息，不能与旧参与节点混用。
2. 准备可信的 `leader_switch` 工程目录，包含 `simulation/`、`leader_switching/` 和 `checkpoints/mission-ppo-final-v5/best.pt`。示例放在 FireClaw 仓库旁边。源码会在本地导入，请勿指向未知来源。模型继续使用原文件，校验 SHA-256 为 `e8531f9112874dfa57bd02437ebbdcea8bc92ec47edf5873d677940d267b3d56`。FireClaw 未附带该源码、权重或 Python 环境。
3. 使用能导入 Noetic 的 Python 3.10 环境，测试版本为 PyTorch 2.8.0、NumPy 1.26.4、SciPy 1.15.3，推理使用 CPU。按「让 Agent 自主选队」准备三份配置并加载 ROS，在仓库根目录用下面的命令替换那里的仿真启动命令。其他 Gateway 与操作台按原步骤启动。

```bash
PPO_SOURCE="$(realpath ../leader_switch)"
PPO_PYTHON="$(command -v python)"
"$PPO_PYTHON" -c 'import rospy, torch, numpy, scipy, abc_formation_runtime.msg'
env PATH="/usr/bin:/bin:$PATH" roslaunch "$PWD/extensions/formation-abc-swarm/launch/formation_simulation.launch" \
  fleet:=true gui:=true ppo:=true ppo_python:="$PPO_PYTHON" ppo_source:="$PPO_SOURCE"
```

4. 在操作台要求“三辆车按原地前后顺序组成纵队，前往 map 坐标 (0.2, -0.5)，朝向 0”。预览后照常逐车授权。行进中通过 `get_formation_status` 传入当前阶段的 `operation_id`。其中 `leader_advice.leader_id` 是实际领航车，`suggested_leader_id` 是模型建议。没有新鲜建议时不会显示预测值。需要详细数据时，在已加载 ROS 的终端执行下方命令。

```bash
rostopic echo /formation/fireclaw_fleet/leader_advice
```

### 地图与通信

一同启动时，`formation_arena_map.py` 从开阔场地的 SDF 四面墙生成静态已知地图。这项测试不涉及 SLAM。已有地图服务时，启动仿真只传 `fleet:=true`，另开终端加载相同的 ROS 和 Python 环境，单独启动下面的观察节点。不要同时启动两个观察节点。

```bash
env PATH="/usr/bin:/bin:$PATH" roslaunch "$PWD/extensions/formation-abc-swarm/launch/formation_ppo.launch" \
  python:="$(command -v python)" source:="$(realpath ../leader_switch)" map_topic:=/map
```

动态地图必须持续更新，ROS 时间和本机接收时间均不得超过 5 秒。已确认对应同一场地的静态地图可以加 `static_map:=true`。仅接收同一 `map` 坐标系、原点无旋转的二维 `nav_msgs/OccupancyGrid`。只将值为 0 的格子视为可通行，未知格、非零占据概率和工作区外均按障碍处理。动态障碍和其他车辆仍需现场激光避障。

| 接口 | 数据及用途 |
| --- | --- |
| `/formation/<group>/participant_<hash>/observation` | 当前在任领航发布 `FormationObservation`，含任务与实例标识、按授权名单排列的 TF 位姿、里程计线速度与角速度、时间戳、当前领航、`handover_epoch`、`handover_locked`、`role_order`、阶段目标与计时。队伍未就绪时没有有效运动样本。 |
| `/formation/<group>/handover` | 当前领航在发起换领时发布 `LeaderHandover`，含目标代次、提案摘要、新旧领航、新 `role_order`、候选路线 `route_poses` 及延续计时基准。 |
| `/map` 或 `/formation/fireclaw_fleet/arena_map` | 由完整地图做候选路线搜索和碰撞检查，并按原训练代码提取车体坐标系局部栅格 `[3,2,17,17]` 和沿路线栅格 `[3,2,64,17]`。 |
| `/formation/<group>/leader_advice` | `std_msgs/String` 内的 JSON。成功时 `status=advisory`，含队伍、实际和建议领航、历史帧数、阶段剩余时间、地图版本、耗时和三份候选结果。每份提供路线、距离、预计行驶时间、相对槽位、动作掩码和概率。失败时 `status=unavailable` 和 `reason_code` 说明原因。 |

### 模型输入和失效条件

- 当前车队按授权顺序逐车跟随前车。每秒取一个有效样本，最多五帧，冷启动使用训练时的历史掩码。目标变化时立即计算，之后约每两秒复评。不同任务、车辆顺序或进程实例不复用历史。连续任务只在相邻阶段且采样间隔不超过 1.5 秒时延续历史。阶段编号从 0 开始。
- 每阶段预算为已有的 180 秒，整个序列预算按阶段数乘 180 秒估算，从首段被接收起计时，包含中间等待。交接期间 `handover_locked=true` 锁定新换领，并在模型输入端屏蔽切领动作；交接完成解锁后恢复正常决策。每台车的候选路线都考虑队友、终点朝向和车体包络。复用原项目的 `PosePlanner`、`assign_formation_slots` 和 `build_mission_policy_inputs`，运动上限、车体包络和容差取自配置的 `vehicle_profile`（三车默认 `mission_ppo_v5`：0.40/0.20 m/s、1.0 rad/s、0.30×0.20 m 矩形车体），列距 0.6 m。预计时间只对应候选领航路线，不包含全队重排和避障时间。
- 单车搜索约 350 毫秒，整次规划与推理预算 1.25 秒。单车超时标为 `timeout`，无路线为 `no_route`。缺少路线的候选不能接任，保持现任的动作沿用模型语义。三条路线均不可用、车体或终点槽位被阻挡时跳过推理。槽位及领航路线无法证明全队交接轨迹无碰撞。
- TF 和里程计最多允许 0.5 秒数据年龄、0.15 秒组内时间差。地图缺失、过期、推理中地图变化、任务不符或停车时丢弃结果。状态查询只返回三车仍在同一任务行进、数据不超过 2.5 秒的建议。观察节点独立于控制循环，ABC 的激光避障、失联停车及授权检查继续生效。

复测时给上方「在独立仿真中复测」的命令加 `--ppo-source "$(realpath ../leader_switch)"`，指定新的输出目录。各场景下的 `observations.jsonl` 保存实测输入，`ppo.jsonl` 保存候选和建议。离线测试用 `FIRECLAW_LEADER_SWITCH="$(realpath ../leader_switch)" python -m pytest -q extensions/formation-abc-swarm/tests/test_ppo_inputs.py`。缺少可选依赖时请检查跳过项。

### 统一领航交接机制（`leader_handover: true`）

- **身份与授权不变**：`robot_ids`、`goal_digest`、各自 `operation_id` 与运动租约保持不变，仅更新运行时的 `leader_index`、`role_order` 与相对槽位。
- **七步流程**：
  1. PPO 观察节点根据最近最多 5 帧历史（跨换领保留）给出换领建议、候选路线 `route_poses` 和角色顺序 `role_order`。
  2. 当前领航校验建议新鲜度、全队状态与候选路线有效性后，在 `/formation/<group>/handover` 发布 `LeaderHandover`。
  3. 三车独立校验绑定摘要、目标代次、路线边界/起终点连续性及全队状态，在 `ParticipantState` 进入 `confirming`（全队零速保持）。
  4. 三车均确认同一 `proposal_digest` 后，统一提交至同一 `handover_epoch` 并进入 `reforming`（未见全队提交前保持零速）。
  5. 提交同时更新当前领航、重新分配 `role_order` 相对槽位、重置领航跟踪历史（`leader_history` 与滤波/阶段状态）并安装新路线。
  6. 新领航原地对齐新路线初始朝向，其余车移向新槽位；全队满足 `formation_geometry_ok` 且新领航朝向稳定 0.2 s 后，三车共同确认 `handover_ready`。
  7. 各车完成重排后发布 `handover_state=none`。新领航车收到所有队友的最新状态，确认它们已结束重排且轮次、领航车和队形顺序一致后，才允许下一次 PPO 换领（`handover_locked=false`）。可用 `get_formation_status` 查看 `leader_id`、`handover_epoch`、`handover_state` 和 `role_order`。
- **保护停车**：交接确认超时（2.0 s）、提案冲突、路线无效、重排超时（25.0 s 或无进展 20.0 s）、通信/心跳中断或传感器/租约异常时，全队进入 `stopping` 并各自通过 `StopWindow` 确认停稳。

### 车型运动参数

| 参数 | `mission_ppo_v5`（三车默认） | `abc_swarm`（原双车示例） |
| --- | --- | --- |
| 领航前进 / 倒车 | 0.40 / 0.20 m/s | 0.08 / 0 m/s |
| 领航角速度 | 1.0 rad/s | 0.12 rad/s |
| 跟随限幅 | 同领航 | 0.15 m/s 前后、0.6 rad/s |
| 车体 | 0.30×0.20 m 矩形 | 0.32 m 方形包络 |
| 航点 / 队形 / 航向容差 | 0.08 m / 0.18 m / 15° | 0.04 m / 0.10 m / 0.08 rad |

- 车型由 `vehicle.py` 定义并纳入绑定摘要，所有入选成员必须使用同一车型。参与节点与 PPO 观察节点共用同一份参数，避免控制与模型输入不一致。
- `mission_ppo_v5` 下领航在倒车更快时（按转向与行驶时间估算）倒车行进，跟随车按领航坐标系中的自身槽位跟踪；就位按领航参考系下的槽位、0.08 m 航点容差与 15° 航向复核。APF 扫描范围按车体外接圆和当前速度放大。
- 观测消息字段 `leader_relative_slots` 表示当前目标槽位以领航为参考（倒车或领航已到终点时），否则逐车跟随前车。
- 训练环境用位姿路线跟踪和栅格车体规划。仿真中，换领后新领航车跟踪候选路线，车端保留激光 APF 避障，重新成队的耗时可能与训练不同。先用现有 v5 权重测量，再决定是否微调或重训。更换车辆时按下方接口写入实测 `vehicle_profile`，并重新运行 `verify_fireclaw.py`。
- 复测命令可加 `--cases fleet_pair fleet_three fleet_reverse fleet_scan_loss`；`fleet_three`、`fleet_reverse` 记录 `peak_speed_m_s` 及 `timing`（首帧现任 ETA、实测领航抵达、抵达到全队停车请求）。

### 换车或重新训练后的接口

不用改代码，改配置就能切换：

1. **实测运动学**：把绑定配置（如 `config/gazebo_fleet.json`）的 `vehicle_profile` 从名称改为对象，格式见 [vehicle_profile.example.json](config/vehicle_profile.example.json)。速度均为正数（m/s、rad/s），`follower` 省略时同 `leader`，容差省略时沿用 v5 值，`name` 必须是新的小写标识。数值只做量纲合理性检查（前进 0.01–2 m/s、倒车 0–2 m/s、角速度 0.05–4 rad/s、车体 0.05–2 m），不代表对具体车辆安全。该对象进入绑定摘要，所有参与节点与 PPO 观察节点必须加载同一份配置。
2. **重训权重**：PPO 观察节点支持 `--checkpoint <path> --checkpoint-sha256 <hex>`，launch 对应 `checkpoint:=` / `checkpoint_sha256:=`（`formation_simulation.launch` 中为 `ppo_checkpoint:=` / `ppo_checkpoint_sha256:=`）。不传时仍加载冻结的 v5。加载前校验 SHA-256，要求 `architecture` 与 v5 一致，`hidden` 从权重读取。建议的 `checkpoint_sha256` 字段报告实际权重。
3. **验证脚本**：`verify_fireclaw.py --vehicle-config <json>` 使用实测车型，`--ppo-checkpoint <path> --ppo-checkpoint-sha256 <hex>` 使用重训权重。三车速度断言按所配前进上限的 87.5% / 75% 判定；`fleet_reverse` 要求车型可倒车。

> 新权重应在与 `vehicle_profile` 相同的限幅和车体尺寸下训练；观察节点无法从权重中核对训练参数，需人工保证一致。

## 启用当前双车配置

在 `py310` 环境运行：

```bash
python extensions/formation-abc-swarm/tools/prepare_gazebo_config.py \
  --leader-config fireclaw.sim.toml --follower-config fireclaw.sim.robot2.toml --write
```

省略 `--write` 只预览。准备工具只接受明确的 simulation 部署及既定两车身份；更新能力/工具名单、对应 capability profiles、Mission profiles 和插件配置，保留其他设置、Provider 凭据、注释、权限及既有工具策略。它不启动服务。配置更改后重启两台 Robot Gateway 和 Mission Gateway。

等价的插件配置为：

```toml
[plugins.config."fireclaw.formation.abc-swarm"]
enabled = true
local_robot_id = "gazebo_turtlebot3" # 第二台配置使用 gazebo_turtlebot3_2
```

同时启用 `execute_formation` 的 capability profiles，以及规划/评估/状态/取消工具的策略。准备工具会处理这些关联项。已有 v0.2 配置也应重新运行准备工具，为 Mission 的 Tool allow 策略加入 `propose_joint_formation`。

## 稳定接口与算法替换

调用链为 `LLM -> 插件 Tool -> 插件 Adapter -> 独立运行时 -> 控制算法`。
`propose_joint_formation` 只接收一份共享参数，由插件为每名入选成员生成一条普通并行任务。
成员齐全、参数一致与同组并行由插件校验器检查；FireClaw 只处理通用的候选
计划、安全校验、封存与逐车授权。普通导航规划入口保持可用。

LLM 的编队提案参数仍然只有 `operation_id`、`robot_ids`、`profile_id`、
`reference_goal`。三车连续任务由插件编译器向执行参数写入 `sequence`，包含首段 ID、阶段编号和阶段总数。算法由部署配置选择，缺省使用 ABC。以下配置切换到独立
几何槽位跟随基线，无需修改 FireClaw 核心或 SDK：

```toml
[plugins.config."fireclaw.formation.abc-swarm".algorithm]
factory = "abc_formation_runtime.controllers.slot_pursuit:create"
config = {}
```

恢复默认使用 `abc_formation_runtime.controllers.abc_swarm:create`，或删除
`algorithm` 配置。更换只在无活动任务且已确认停稳后进行，两侧及 Mission 使用
同一算法配置并重启相应进程；算法配置纳入双方 binding digest，不一致时拒绝
联合启动。配置中的 factory 必须是 ROS Python 环境已安装的 `module:callable`，
不能填写文件路径，也不能通过 LLM 参数更改。

接入其他算法时，在插件内部实现 `create(config)` 返回以下控制接口的 Adapter：

```python
pose_velocity(pose, goal, *, max_linear, max_angular,
              position_tolerance, yaw_tolerance, previous_phase=None)
# -> (linear_m_s, angular_rad_s, phase)
# phase: aligning / approaching / orienting / arrived
tracking_velocity(relative_pose, leader_velocity, offset, front_distance, k_x, k_y)
# -> (linear_m_s, angular_rad_s)
```

控制接口不接触 ROS。共有运行时负责反馈、APF、限速、租约、所有成员的参与及停车。
槽位/单位与坐标约定见 `controllers/__init__.py` 和 `protocol.py`。
不可用的 factory 或非法输出拒绝执行/停车。slot pursuit 不导入 ABC 控制律。
需要 ROS2、外部服务或不同参与协议时，替换插件自己的 Adapter/运行时并映射到
同一 Tool 合同，无需向 FireClaw 加入该算法的分支。换算法后的场景适用性、避障和停车必须重新验证。

检查算法切换时核心/SDK Python 源码与公开 Tool 合同保持一致：

```bash
python extensions/formation-abc-swarm/validation/verify_contract.py \
  --algorithm abc_swarm --output results/formation-contract-before.json
python extensions/formation-abc-swarm/validation/verify_contract.py \
  --algorithm slot_pursuit --output results/formation-contract-after.json \
  --compare results/formation-contract-before.json
```

实际切换验收使用独立 ROS/Gazebo master、两台真实测试 Gateway 和正常逐侧
授权。已加载 ROS 与两个工作区后，可运行以下命令；输出目录必须不存在：

```bash
python extensions/formation-abc-swarm/validation/verify_fireclaw.py \
  --output-dir results/formation-swap-new --run-motion \
  --algorithm slot_pursuit --obstacles --cases obstacle_success cancel
```

使用 `--algorithm abc_swarm` 验证默认实现。可添加
`--model-config fireclaw.sim.toml --preview-runs 2`，先用配置的在线模型和
复制的历史对该私有世界做只读封存预览；该阶段明确禁止确认或下发任务。
随后的运动阶段使用固定模型响应经过同一公开 Tool，验证执行而不混入模型
选择差异。配置凭据不写入输出。完整验收来源、失败批次和精度边界见
`results/formation-abc-swarm/decoupling-20261104/checks.json`。

## 启动

v0.4.0 更新了编队评价与插件自有 ROS Action 消息。首次升级需构建/安装运行时，
再停止旧参与节点并重启两个 Robot Gateway 和 Mission Gateway；当前工作区已
完成构建安装。场景仍为 v3，已使用 v3 世界时无需因判据更新重建 Gazebo 模型。

先结束旧仿真任务并停止旧世界。同一 ROS master 下不同时运行两个世界。首版使用已验证的专用场地：

```bash
source /opt/ros/noetic/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
source extensions/formation-abc-swarm/ros_ws/devel/setup.bash --extend
env PATH="/usr/bin:/bin:$PATH" roslaunch "$PWD/extensions/formation-abc-swarm/launch/formation_simulation.launch" gui:=true
```

添加 `obstacles:=true` 可启动带静态圆柱的验证场地，参考目标使用 `(0.2, -0.5, 0.0)`。参数、传感器校验和避障边界见 [局部避障说明](OBSTACLE_AVOIDANCE.md)。当前场景标识为 `formation_apf_arena_v3`；v0.3.2 修正了仿真轮胎摩擦方向，升级需重启世界和 Gateway，不需要重编译 ROS 工作区。

场地提供两车、激光、世界来源里程计及共享 map TF，**不预启动编队节点**。它不包含 `move_base` 或地图避障规划器；原导航启动入口不变，尚未验证与其全地图联合运行。其他场景须另行验证，不能仅手动设置场景标识来宣称适用。

每个 FireClaw 终端在激活 `py310` 后，先加载 ROS：

```bash
source /opt/ros/noetic/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
source extensions/formation-abc-swarm/ros_ws/devel/setup.bash --extend
```

下面四条命令分别在四个终端执行：

```bash
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.toml"
python -m fireclaw_core robot-gateway --config "$PWD/fireclaw.sim.robot2.toml"
python -m fireclaw_core serve --config "$PWD/fireclaw.sim.toml"
python -m fireclaw_core mission --server http://127.0.0.1:8766
```

可以提出“两台机器人一起前往当前 map 坐标 (0.2, -0.5)”等共同目标，由 Agent 依据能力与评估选择方法，走现有计划确认流程。在线模型能否稳定自动选择本方法尚未评测；执行链路验收使用确定性计划，无模型调用。

v0.2.1 修复了参数化编队目标在自然语言规划阶段被当作缺失导航 pose 拒绝的问题。
更新后重启两侧 Robot Gateway 与 Mission Gateway；此修复不涉及 ROS Action 或控制器重编译，空闲的 Gazebo 世界可以继续使用。重新输入任务，并在计划预览中核对两台机器人、同组并行、`formation` / `execute_formation`、共同参考目标和有序成员，再输入 `yes` 确认。

v0.2.3 修复旧历史挤掉当前评估反馈后反复调用 `assess_formation` 的问题。
当前 Tool 结果优先进入规划上下文；评估在本次冻结状态的预览中完成后，不再提供重复评估入口，新预览会重新评估。
`eligible=true` 表示可以准备计划，`runtime=not_started` 是按需启动的正常状态，不需要等待节点运行。
规划与封存校验还会拒绝参数拼错、缺少成员任务、串行参与或双方参数不同的计划，并将具体错误交给模型修正。
全局规划回合及 Tool 调用上限保持原值。这次更新同样只需重启三个 FireClaw Gateway，不需要重新构建 ROS 工作区或重启空闲的 Gazebo。

v0.3.0 的 `propose_joint_formation` 由插件注册，只提交一份共享参数，插件生成
两条普通并行任务。确认后各车仍分别授权 `execute_formation`。宿主不生成
共同任务入口，不含成员展开逻辑，也不再使用 `joint_operation` 标记。
复合任务图须包含两条成员节点和完整前后依赖，由插件校验其一致性。

v0.3.1 补齐编队插件的仿真停止证据服务；配套导航插件 v0.1.1 在确认
`move_base` 未运行时，仍检查 ROS 图、指令发布者与新鲜连续里程计，
而不因专用编队场景未启动导航就提前返回 unknown。此更新只涉及 Python
插件，不需要重编译 ROS 工作区；旧 Gateway 必须重启才能加载。

v0.3.2 修正专用 Gazebo 模型的轮胎摩擦方向。插件自己的
`urdf/formation_turtlebot3.urdf.xacro` 引用机器人已有模型，再把两侧轮胎的
`fdir1` 从随轮胎转动的局部 X 方向改为轮轴的局部 Z 方向。其他接触参数、
动力学驱动、算法、APF 和停车阈值保持原值；机器人公共模型、FireClaw 核心
与 SDK 不修改。场景和 binding 同步升级为 v3，旧 v2 世界不会被新插件评估
为可执行。**必须重新启动 Gazebo 才会生成修正后的实体模型。**

### 成形失败且领航车在零指令下转动

现场任务曾返回 `formation_initialization_blocked`：领航节点在 forming 和
stopping 中一直发布零速，但 Gazebo 真值和里程计显示模型约以
`0.13 rad/s` 转动，跟随槽位因此不断变化，队形无法收敛；领航停车样本为零，
双方共享停止证据未通过，最终为 `lost`。这类 `lost` 不表示 HTTP 通信中断。

问题由轮胎在接近四分之一圈时的摩擦方向退化引起。v0.3.2 只在插件专用仿真
模型中修正该方向，保留原始 TurtleBot3 模型。Gazebo 可能打印覆盖旧 `fdir1`
的提示，这是明确的模型覆盖；不需要手动修改上游文件。

回归增加现场轮胎角度初始化和 `zero_hold`：用 Gazebo 物理真值检查持续零速
下的实际运动，再通过公开 Tool 执行完整抵达和共享停车。复现时使用新的输出
目录，轮胎角度文件必须指定两台私有模型的左右轮角度：

```bash
env PATH="/usr/bin:/bin:$PATH" "$CONDA_PREFIX/bin/python" extensions/formation-abc-swarm/validation/verify_fireclaw.py \
  --output-dir results/formation-abc-swarm/new-contact-run --run-motion \
  --wheel-phases results/formation-abc-swarm/lost-20261104-user/wheel-phases.json \
  --cases zero_hold success cancel
```

在已激活 `py310` 且已加载 ROS 环境的终端运行；`$CONDA_PREFIX/bin/python`
选择 FireClaw 环境，ROS 子进程使用系统工具。详细正反例与
完整绕障/故障停车证据见 `results/formation-abc-swarm/lost-20261104-user/`。

已使用当前配置的在线模型、两侧 Gateway 实时状态和复制的历史记录完成一次
只读规划验证：先评估编队，再生成两台机器人的并行 `formation` 任务，目标
`(0.2, -0.5, 0)`，返回 `preview_ready`。证据位于
`results/formation-abc-swarm/llm-planning-20261103/live-preview/summary.json`。
该验证没有确认计划或下发运动；它补充规划链路证据，不代替前面的物理绕障验收，
也不是对所有模型/措辞的选择成功率评测。

v0.2.3 又用当前 `openrouter/free`、复制历史和实时双机状态连续完成三次只读预览，
每次仅评估一次，最终均为完整、参数一致的双机并行 `preview_ready`。
耗时约 115 / 57 / 80 秒，包含模型错误提案被拒绝后的修正；未确认或下发运动。
最终记录为 `results/formation-abc-swarm/assessment-loop-20261104/validated/live-checks.json`，
822 项回归与检查汇总为 `results/formation-abc-swarm/assessment-loop-20261104/checks.json`。

后续用户仍复现 v0.2.3 修正耗尽回合。v0.2.4 改用共同提案后，当前配置模型
连续五次首次提案即通过，生成正确双车并行预览，耗时约 23–36 秒；没有被拒绝
后再修正参数或成员的回合。826 项相关回归通过，记录为
`results/formation-abc-swarm/joint-planning-20261104/checks.json`。这些是只读预览，
没有确认或下发运动。更新后重启三个 FireClaw Gateway、重新连接 Mission CLI；
空闲 Gazebo 及 ROS 工作区可继续使用，不需要重编译。

v0.2.5 修复授权后卡在初始成形的问题。TF 查询保留原始纳秒时间戳，避免
浮点秒往返导致单样本 TF 缓存报外推错误。初始成形与终点恢复均使用实际车轴
槽位/朝向控制，行进阶段仍使用原跟随控制；成形误差 20 秒没有改善时请求双方
停车并报告 `formation_initialization_blocked`。不能确认共享停车时仍返回 `lost`。
偏位/偏航初始条件的隔离绕障与四个故障场景通过，836 项相关回归通过，记录为
`results/formation-abc-swarm/tf-precision-20261104/checks.json`。

### 授权后等待成形或出现 lost

`forming` 表示领航车等待跟随车进入 0.6 m 槽位，尚未开始前往共同目标。
一次启动期 TF 警告不能证明后续一直缺少 TF；应结合执行反馈中的 phase、
formation_error_m、obstacle_avoidance_active 和终态 reason 判断。

当前已超时为 `lost` 的旧任务不会自动继续。先停止两个 Robot Gateway、Mission
Gateway 和旧 Gazebo，重新启动专用场地及三个 Gateway。FireClaw 现在会识别冻结之后
新启动的 Gazebo 进程，并核验机器人就绪和新鲜停止证据；通过后自动恢复两侧运动准入，
正常情况下直接进入 Mission CLI 创建新任务，无需逐台运行 `recover`。

仅重启 Gateway 不会把旧世界视为新仿真实例。主动急停、实机、未满足新实例条件或
停止证据始终不合格时仍保持冻结；需要人工恢复时，在终端分别执行：

```bash
python -m fireclaw_core recover --profile examples/robot_profiles/gazebo_turtlebot3_formation.toml --gateway http://127.0.0.1:8765
python -m fireclaw_core recover --profile examples/robot_profiles/gazebo_turtlebot3_2_formation.toml --gateway http://127.0.0.1:8767
```

按命令提示核对停止证据并确认恢复。恢复只开放未来任务的资源，不重跑旧任务。
重新连接 Mission CLI，以新的 operation ID 发起任务并核对预览后确认。当前工作区
已完成 v0.2.5 的构建和安装；旧进程需要退出后才能载入修复。

### 恢复命令返回 BLOCKED

`BLOCKED` 且阻塞项包含 `runtime_stop_not_confirmed`，表示停止证据未通过，
运动资源继续冻结。若摘要说明已取得停止证据、仍需提交专属确认短语，
这是等待操作员确认的阶段；按提示完整输入确认短语后才会尝试恢复。
此前编队场地没有 `move_base`，而只注册了导航的停止证据服务，导致无法恢复。
v0.3.1 使用现有 SDK 服务接口补齐编队侧见证，FireClaw 核心和 SDK 未改动。
停止证据检查只发送零速度，不启动编队参与节点，也不解除冻结。

处理旧 lost 任务时，可使用现有五个终端：先退出 Mission CLI，停止两个
Robot Gateway、Mission Gateway 和 Gazebo；按本页启动命令重启 Gazebo、
两个 Robot Gateway、Mission Gateway。新仿真实例已就绪并停稳时，启动检查会自动
恢复异常冻结；第五个终端直接运行
`python -m fireclaw_core mission --server http://127.0.0.1:8766`，创建新任务预览。

启动检查最多等待 60 秒；`GET /state` 的 `simulation_startup_recovery` 提供状态和原因。
若为主动急停或不满足自动恢复条件，第五个终端留在 `py310` shell，核对现场后使用
人工恢复（交互命令逐条执行，等待第一条结束再执行第二条）：

```bash
python -m fireclaw_core recover --profile examples/robot_profiles/gazebo_turtlebot3_formation.toml --gateway http://127.0.0.1:8765 --timeout 20
python -m fireclaw_core recover --profile examples/robot_profiles/gazebo_turtlebot3_2_formation.toml --gateway http://127.0.0.1:8767 --timeout 20
```

先填写现场核对原因，再按提示输入完整确认短语。两条命令最终都显示
`READY` 且摘要确认运动资源准入已恢复，才表示本次人工恢复成功。随后运行
`python -m fireclaw_core mission --server http://127.0.0.1:8766`，重新提交任务。
若仍为 `BLOCKED`，保留输出，检查传感器/仿真是否暂停、是否仍有运动或其他
指令发布者；不要删除状态库或跳过证据检查。

如果本进程刚执行过急停，通用 ROS 适配器还可能保留进程内停止标记。
已确认恢复为 `READY` 后仍显示机器人 offline 时，重启两侧 Robot Gateway
再创建新预览。本插件未修改核心适配器，也不通过插件改写其内部标记。

隔离验收 `validation/verify_fireclaw.py --cases recovery cancel` 验证了重启
仍保留冻结、仿真暂停时拒绝恢复、双机精确确认后恢复，以及随后通过正常工具
调用运动并共同取消停稳。记录为
`results/formation-abc-swarm/recovery-20261104/isolated-restart/summary.json`。

上述旧验收针对人工急停恢复。当前完整仿真重启的自动恢复属于 FireClaw 通用运行管理，
没有更改本插件控制器、Tool 参数或 SDK；详细条件见
[完整仿真重启后的自动恢复](../../docs/deployment/operator-readiness-recovery.md#完整仿真重启后的自动恢复)。

v0.2.6 修复了 v0.2.5 的只读评估回归：保留 ROS Time 用于 TF 查询，另用浮点秒
计算激光年龄；缺失/过期反馈会在成员项返回 error_type/feedback_error。
此更改只在 Python 插件适配器中，不需要 ROS 重编译。评估 eligible 仅表示场景和
反馈检查通过，不能解除急停或恢复资源准入。若同时看到任务槽位可用但编译器
拒绝指定机器人，应检查 `/state` 中的 emergency_stop.active 和
`/resource-admission` 中的 admission.closed；不能只按通用“无可用机器人”信息
判断为容量耗尽，也不能通过修改计划绕过它。

## 工具和任务参数

| 工具 | 调用方式 |
| --- | --- |
| `assess_formation` | 提交 robot_ids、profile_id、reference_goal，返回场景与新鲜反馈建议；不接受 operation_id |
| `list_formation_candidates` | Mission 只读候选池、车辆位姿、激光与场景反馈，结合任务快照选择队员 |
| `propose_joint_formation` | 提交所选名单及共同目标，生成并行计划预览，不启动节点或授权运动 |
| `propose_formation_sequence` | 同一队伍按顺序经过 2 至 8 个阶段，下一阶段等待上一阶段全员成功 |
| `inspect_formation_deployment` | **仅 Mission Agent**：检测主机/ARM CPU、内存、`torch`/`numpy`/`leader_switch` 依赖与同步耗时基线，辅助决策协调节点部署位置 |
| `summarize_formation_team` | **仅 Mission Agent**：汇总三车状态、`odom_stamp_skew_s`、`observation_sync_skew_s`、`observation_delivery_s` 与心跳年龄 |
| `plan_formation_routes` | **仅 Mission Agent**：在协调节点为三车规划候选接管路线并统计 `route_planning_s`（不加载权重或执行神经网络推理） |
| `infer_formation_leader` | **仅 Mission Agent**：提取栅格特征并执行 CPU PPO 推理，返回选定领航与 `grid_feature_s`/`inference_s`/`model_parameters` 等耗时拆解 |
| `assign_formation_leader` | **仅 Mission Agent**：校验候选路线与队形后向 `/formation/<group>/handover` 下发统一领航分配指令 |
| `execute_formation` | 每台 Robot 分别提交同一组完整参数，等待共同终态（Robot 端仅执行本地控制/避障/停车，无 PyTorch 依赖） |
| `get_formation_status` | 查询本机当前/最近操作；可指定 operation_id |
| `cancel_formation` | 指定当前 operation_id 请求取消；状态查询用于确认停止 |

### 协调器部署与权限配置（`coordinator`）

先在所有节点共用的绑定文件中添加同一个 `coordinator` 对象，统一 `placement` 和 `leader_switch_authority`。例如，使用专门的协调进程时加入以下字段。

```json
{
  "coordinator": {
    "placement": "designated_node",
    "leader_switch_authority": "coordinator_only"
  }
}
```

观察节点也要加载同一份绑定。插件配置中的这两个字段必须与绑定一致。若未指定，使用 `mission_agent` 和 `advisory_relay`。协调节点本机的模型路径、线程数和地图设置参考 `config/coordinator.example.json`。插件中的相对路径以 `extensions/formation-abc-swarm/` 为基准。ROS 1 的来源标识只用于受信仿真网络内的一致性检查，不能提供发布者身份认证。

- `placement`：`mission_agent`（默认，上位机集中汇总/规划/PPO 推理/分派）或 `designated_node`（指定车端协调节点运行观测推理节点）。
- `leader_switch_authority` 为 `advisory_relay` 时，当前领航可转发经过校验的建议。选用 `coordinator_only` 时，参与节点仅接收与配置的协调器标识相符的交接消息，观察节点会直接发布交接提案。每个场地只运行一个调度来源，避免两个进程同时提出不同换领方案。
- `torch_threads`：限制协调节点 CPU PyTorch 线程数（`1..32`），避免 ARM 多核争抢实时控制资源。

共同提案及执行参数示例：

```json
{
  "operation_id": "unique-shared-operation",
  "robot_ids": ["gazebo_turtlebot3", "gazebo_turtlebot3_2"],
  "profile_id": "column_0_6m",
  "reference_goal": {"frame_id": "map", "x": 0.2, "y": -0.5, "yaw": 0.0}
}
```

参考目标是领航车目标，跟随车占据相对槽位。每次新任务使用新的 operation ID。每名入选成员都需一个同组并行子任务，`capability_required`、`task_type` 均为 `formation`，本地工具链为 `execute_formation`。所有 target 都包含 `frame_id: "map"`，上述相同参数放在 `target.parameters` 中。

插件通过可信只读 `TaskTypeSpec` 声明任务类型和成功工具，核心按通用合同传递参数、校验完成证据，没有编队专用分支。单方授权、成员/目标不一致不启动共同运动；忙时拒绝覆盖，不自动重试未知操作。
`parameters_schema` 复用执行工具的参数声明，插件的计划校验器以每次操作的 `robot_ids` 为准。
宿主只把任务分配给指定成员，要求每名成员恰好一条同组并行任务及完全相同的参数，并在预览、确认、下发前校验。
参考目标放在 `target.parameters.reference_goal`，不额外设置每台机器人的 `target.pose`。

## 完成、取消和失联

成功需要实测抵达、队形收敛和全员停车。提交取消请求后仍需检查停车证据。运行时崩溃或缺少停止证据时返回 `lost`，未确认停车的节点保留资源。以新 operation ID 开始任务，旧任务不重跑。

v0.4.0 将队形评价、目标抵达和停车分开，避免把停车未确认解释成编队几何
未达标；其中队形评价同时检查过程和终点：

| 项目 | 默认判据 |
| --- | --- |
| 终点相对队形 | 每对相邻车间距 `0.6 ± 0.1 m`，前车坐标系中侧向误差 `≤ 0.15 m`，跟车位于前车后方，全队持续达标 1 秒 |
| 过程质量 | 只统计 moving 段，距离误差 `≤ 0.15 m`、侧向误差 `≤ 0.20 m` 且在后方的有效时间占比 `≥ 80%`，单次连续超限 `≤ 5 s`；报告时间加权 RMS、达标占比与最长超限时长 |
| 领航抵达 | 到参考目标的位置误差 `≤ 0.10 m`、朝向误差 `≤ 0.15 rad`，持续 1 秒 |
| 停车确认 | 保留原共享停车屏障、鲜活样本、线速/角速和资源释放条件 |

多车情形下，每帧取所有相邻车对中最大的距离误差和最大的侧向误差。报告的间距来自距离误差最大的车对。初始 forming 不纳入过程质量。领航首次进入目标容差后冻结过程统计，终点等待
不会稀释此前误差。起点已在目标且没有移动段时，过程统计样本为 0、占比和 RMS
为 null，视为无移动过程需要评价；仍须满足终点队形、目标与停车确认。
这些数值是工程默认容差，算法对比和消融必须统一使用相同评价版本和阈值。
改变验收口径带来的成功率变化不能直接当作控制算法性能提升。

Tool 结果分别返回 `formation_achieved`（队形几何）、`navigation_goal_reached`、
`formation_process_passed`、`runtime_stopped` 和误差统计，并给出分项 `message`。
例如队形/目标已达标但无法证明停车时：

```json
{
  "status": "lost",
  "formation_achieved": true,
  "navigation_goal_reached": true,
  "formation_process_passed": true,
  "runtime_stopped": false,
  "resource_release_safe": false,
  "evaluation_status": "formation_and_goal_achieved_stop_unconfirmed"
}
```

这种结果保留运动资源冻结，不能当作允许后续运动的最终成功。兼容字段
`formation_goal_reached` 仍仅在最终成功且停车已确认时为 true。运行时 binding
摘要包含评价版本/阈值与控制参数，新旧判据不能静默混用。

TF/里程计过期阈值为 0.5 s，租约与参与心跳超时为 0.75 s。TF 允许与里程计一致的 0.1 s 有界时钟偏差，将微小超前的 TF 插值到当前时刻，不使用未来位姿。停机证据要求新鲜且不同时间戳的实测速度，持续至少 0.4 s；零速度请求不等于实际停车。

激光过期阈值为 0.5 s。单方断流或无效激光将停止双方并上报失败；确认停车、资源正常释放、传感器恢复后，可用新的 operation ID 再次授权任务。局部避障无进展会停止失败，不能关闭校验强行继续。

公开 SDK 的兼容字段 `allow_real_robot` 也用于允许非 dry-run ROS 仿真，因此该标志设为 True；真实部署禁用由入口 simulation 限制及运行时仿真时钟/场景校验共同执行，不代表已支持实机。

## 任务预览和反馈显示

编队工具生成中文任务说明，包含领航/跟随关系、队形标识、共同目标与朝向；
控制台使用中文的计划校验码、参与机器人和风险等级栏目。机器人 ID、Tool 名称和
参数字段保留原标识，不影响共同参数一致性校验或控制器替换。

默认控制台按机器人、任务和动作分别合并进度：同一阶段最多每 15 秒显示一次，
阶段/原因变化和新的警告立即显示，终态照常显示。原始反馈、执行监测和日志频率
保持原值；诊断时 `mission --verbose` 显示完整接收事件。

计时摘要的阶段耗时按机器人累计；两台机器人并行各执行约 32 秒，会累计为约 64 秒，
不能当作实际经历的时间。一次实际成功任务的等待分布与原始时间锚点见
`results/formation-abc-swarm/ux-20261105/latency.md`。

加载这次显示更新只需重启 Mission Gateway，再重新打开 Mission CLI；现有 Gazebo
和两个 Robot Gateway 可以继续运行，无需重新编译 ROS 工作区。

## 验证与边界

```bash
env PATH="/usr/bin:/bin:$PATH" "$CONDA_PREFIX/bin/python" \
  extensions/formation-abc-swarm/validation/verify_fireclaw.py \
  --output-dir results/formation-abc-swarm/new-fireclaw-run --run-motion
python -m pytest -q extensions/formation-abc-swarm/tests tests/test_plugin_task_types.py
```

输出目录必须不存在。脚本自行创建并清理独立 ROS/Gazebo master 和两个真实 Gateway，经正常逐机确认、安全门和资源租约执行，不连接当前机器人，不使用私有配置或模型。

无避障接入基线的证据目录 `results/formation-abc-swarm/fireclaw-20261103-7/`（v0.2 避障另见局部避障说明）：

| 场景 | Mission / 两侧 Task | 结果 |
| --- | --- | --- |
| 正常执行 | completed / completed、completed | 目标误差 0.02064 m，双车停稳，资源释放 |
| 单方取消 | cancelled / cancelled、cancelled | 双车停稳，资源释放 |
| 强制杀死一个参与节点 | lost / lost、lost | 双车实际停稳，双方仍关闭准入并保留运动锁 |

同时验证启动惰性、只确认一侧时无运动、运动期间两任务 running 且各持两项运动锁。原始控制律的独立回归与误差曲线见 [README](README.md)。

运动中控制律约束跟随车前置点，转弯和避障时允许队形偏离；v0.2 在领航到达后复用位置控制器恢复跟随槽位/朝向，并检查最终车轴误差。实机、复杂障碍、定位漂移、狭窄通道、更多成员和任意速度未通过本验收。这是现有算法的工程接入基线，不构成新的编队算法贡献。
