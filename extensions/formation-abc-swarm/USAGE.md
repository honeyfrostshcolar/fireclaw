# 编队工具的启用与使用

插件注册、Gateway 启动和只读查询都不会启动编队参与进程。`execute_formation` 在已获准的物理任务内启动或复用健康节点；双方参与同一操作且反馈有效后才运动。每个节点只驱动本机，空闲时不发布底盘速度。两个任务均等待实际终态，持续持有 `robot_motion`、`local_navigation` 资源。

## 构建

从仓库根目录使用系统 Python 构建：

```bash
source /opt/ros/noetic/setup.bash
export SETUPTOOLS_USE_DISTUTILS=stdlib
catkin_make -C extensions/formation-abc-swarm/ros_ws -DPYTHON_EXECUTABLE=/usr/bin/python3
```

运行时是独立 ROS package `abc_formation_runtime`，不依赖 FireClaw 或 LLM。可信成员、话题、坐标系、场景和边界来自 `config/gazebo_two_robot.json`。Agent 参数不允许改进程命令、话题、控制增益或速度上限。

从 v0.2 升级到 v0.3 时，除重启三个 FireClaw Gateway，还要停止旧编队参与
进程并使用新构建的运行时。绑定摘要新增了算法配置，旧参与节点不会被自动
接管。若旧任务为 `lost`，先按下文恢复步骤核对停车和急停，再恢复任务准入。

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
`propose_joint_formation` 只接收一份共享参数，由插件生成两个普通并行任务。
成员齐全、参数一致与同组并行由插件校验器检查；FireClaw 只处理通用的候选
计划、安全校验、封存与逐车授权。普通导航规划入口保持可用。

LLM 的执行参数仍然只有 `operation_id`、`robot_ids`、`profile_id`、
`reference_goal`。算法由两侧部署配置选择，缺省使用 ABC；以下配置切换到独立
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

控制接口不接触 ROS；共有运行时负责反馈、APF、限速、租约、双方参与及停车。
槽位/单位与坐标约定见 `controllers/__init__.py` 和 `protocol.py`。
不可用的 factory 或非法输出拒绝执行/停车。slot pursuit 不导入 ABC 控制律。
需要 ROS2、外部服务或不同参与协议时，替换插件自己的 Adapter/运行时并映射到
同一 Tool 合同；无需向 FireClaw 加入该算法的分支。此版本仍只验证双车列队
仿真；换算法后的场景适用性、避障和停车必须重新验证。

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
| `propose_joint_formation` | Mission 规划入口，提交一次完整共享参数，生成双车并行预览；不启动节点或授权运动 |
| `execute_formation` | 每台 Robot 分别提交同一组完整参数，等待共同终态 |
| `get_formation_status` | 查询本机当前/最近操作；可指定 operation_id |
| `cancel_formation` | 指定当前 operation_id 请求取消；状态查询用于确认停止 |

共同提案及执行参数示例：

```json
{
  "operation_id": "unique-shared-operation",
  "robot_ids": ["gazebo_turtlebot3", "gazebo_turtlebot3_2"],
  "profile_id": "column_0_6m",
  "reference_goal": {"frame_id": "map", "x": 0.2, "y": -0.5, "yaw": 0.0}
}
```

成员顺序为领航、跟随；参考目标是领航车目标，跟随车占据相对槽位。每次新任务使用新的 operation ID。Mission 计划需两个同组并行子任务，`capability_required`、`task_type` 均为 `formation`，本地工具链为 `execute_formation`。两份 target 都包含 `frame_id: "map"`，上述相同参数放在 `target.parameters` 中；不将两车安排为顺序执行。

插件通过可信只读 `TaskTypeSpec` 声明任务类型和成功工具，核心按通用合同传递参数、校验完成证据，没有编队专用分支。单方授权、成员/目标不一致不启动共同运动；忙时拒绝覆盖，不自动重试未知操作。
`parameters_schema` 复用执行工具的参数声明，`parallel_participants_parameter=robot_ids` 声明共同参与者。
宿主只把任务分配给指定成员，要求每名成员恰好一条同组并行任务及完全相同的参数，并在预览、确认、下发前校验。
参考目标放在 `target.parameters.reference_goal`，不额外设置每台机器人的 `target.pose`。

## 完成、取消和失联

成功依赖实测抵达、队形收敛和双方停止。取消请求不是停车证明。运行时崩溃或没有足够停止证据时返回 `lost`，两侧关闭运动准入并保留资源。完整重启仿真后由宿主核验并自动恢复异常冻结；主动急停等情况使用人工恢复。以新 operation ID 开始任务，旧任务不重跑。

v0.4.0 将队形评价、目标抵达和停车分开，避免把停车未确认解释成编队几何
未达标；其中队形评价同时检查过程和终点：

| 项目 | 默认判据 |
| --- | --- |
| 终点相对队形 | 两车间距 `0.6 ± 0.1 m`，领航坐标系中侧向误差 `≤ 0.15 m`，跟随车在领航后方，持续 1 秒；不检查跟随车朝向或是否先静止 |
| 过程质量 | 只统计 moving 段，距离误差 `≤ 0.15 m`、侧向误差 `≤ 0.20 m` 且在后方的有效时间占比 `≥ 80%`，单次连续超限 `≤ 5 s`；报告时间加权 RMS、达标占比与最长超限时长 |
| 领航抵达 | 到参考目标的位置误差 `≤ 0.10 m`、朝向误差 `≤ 0.15 rad`，持续 1 秒 |
| 停车确认 | 保留原共享停车屏障、鲜活样本、线速/角速和资源释放条件 |

初始 forming 不纳入过程质量；领航首次进入目标容差后冻结过程统计，终点等待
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
