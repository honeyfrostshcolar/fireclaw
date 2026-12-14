# ABC Swarm 编队插件

**从[三车仿真配置](USAGE.md#让-agent-自主选队)开始。** v0.8.0 支持 Agent 从候选池选队，并在三车任务中通过 PPO 提议和多车确认更换领航。仅在 ROS 1 Gazebo 专用场地验证。原有双车示例可以继续使用。

普通编队无需模型。要启用换领，请在协调节点准备可信的 `leader_switch` 源码和模型，按[启动步骤](USAGE.md#三车-ppo-领航建议)操作。仓库不附带模型和训练工程。升级后需要重新构建 ROS 工作区并重启所有参与节点和 Gateway。

## 集中决策与分布式执行（ARM 部署分离）

插件按上位机/协调节点（`mission_agent`）与车端执行节点（`robot_agent`）拆分为两层能力边界（示例配置见 `config/coordinator.example.json`）：

- **Mission-Agent 集中式协调工具（仅对 `mission_agent` 开放）**：
  - `summarize_formation_team` 汇总三车位姿、朝向、编队几何与同步时延（`odom_stamp_skew_s`、`observation_sync_skew_s`、`observation_delivery_age_s`、`state_heartbeat_age_max_s`）。
  - `plan_formation_routes`：在上位机或指定协调节点统一规划三车候选接管路线（仅执行几何与运动学候选规划，不加载模型权重或执行推理）。
  - `infer_formation_leader`：完成栅格特征提取（`grid_feature_s`）与 ~62k 参数 CPU PPO 模型推理（`inference_s`、`model_parameters`、`torch_threads`、`torch_device`），输出分阶段耗时统计。
  - `assign_formation_leader`：校验候选路线、队形与目标状态一致性后向 `/formation/<group>/handover` 下发 `LeaderHandover`。
  - `inspect_formation_deployment`：检测当前节点的 CPU/ARM 架构、内存、`torch`/`numpy`/`leader_switch` 可用性以及同步与推理耗时基线，用于决定协调器部署在上位机还是指定车端节点（`coordinator.placement`: `mission_agent` | `designated_node`；`coordinator.leader_switch_authority`: `advisory_relay` | `coordinator_only`）。
- **车端分布式执行**　参与节点运行 ABC 控制、激光 APF 避障、保护停车和换领确认。普通车端无需安装 PyTorch 或 `leader_switch`。ROS 的 TF 等依赖仍可能使用 NumPy。

## v0.8.0 统一领航交接机制

在三车仿真（`config/gazebo_fleet.json` 默认启用 `"leader_handover": true`）配合 `ppo_observer.py` 运行时，支持不改变车辆身份与独立授权的三车角色领航交接：

- **两阶段确认提交**：当前领航检查 PPO 建议与全队状态后在 `/formation/<group>/handover` 发布 `LeaderHandover`（含目标代次、提案摘要、新领航、`role_order` 与候选路线），三车分别校验路线与状态后在 `ParticipantState` 进入 `confirming` 并暂停移动；全队确认一致后统一提交进入 `reforming`，任何单边未达或冲突在 `2.0 s` 内触发全队保护停车并各自确认停稳。
- **交接重排与锁定**：提交时同步更新当前领航、按新 `role_order` 重分配相对槽位、重置领航跟踪历史并安装新领航路线；全队在 `reforming` 期间锁定新换领（`handover_locked=true`），在新领航对齐路线初始朝向且全队满足 `formation_geometry_ok` 稳定 `0.2 s` 后共同解锁恢复行进与 PPO 决策；若通信中断、状态过期或 `25.0 s`（或无进展 `20.0 s`）交接超时，全队保护停车并确认停稳。

## v0.7.0 车型运动参数

配置中的 `vehicle_profile` 统一决定控制限幅、车体尺寸、就位容差，以及 PPO 观察节点生成的 `limits`、车体栅格和候选路线时长。三车仿真 `config/gazebo_fleet.json` 默认使用 `mission_ppo_v5`，即 v5 训练所用的实际车辆运动学：前进 0.40 m/s、倒车 0.20 m/s、角速度 1.0 rad/s，车体 0.30×0.20 m，航点容差 0.08 m、队形容差 0.18 m、航向容差 15°。原双车示例保留 `abc_swarm`（领航 0.08 m/s、0.12 rad/s、禁止倒车）。v5 权重不重新训练。换车时把 `vehicle_profile` 写成实测参数对象，重训后用 `checkpoint`/`checkpoint_sha256` 指定新权重，均无需改代码，见 [换车或重新训练后的接口](USAGE.md#换车或重新训练后的接口)。反馈超时、激光断流停车等保护未放宽。详见 [车型运动参数](USAGE.md#车型运动参数)。

## v0.6.0 历史功能 · 三车 PPO 领航建议

插件用三车实测状态、最多五帧历史、地图和任务进度，分别规划每辆车领航时的路线与槽位，再用 `mission-ppo-final-v5/best.pt` 给出建议。通过 `get_formation_status` 查看建议和当前实际领航。v0.8.0 已增加交接执行。

默认关闭，仅支持专用 ROS1 仿真和三辆入选车。需要本机可信的 `leader_switch` 源码及 v5 权重。升级后请重新构建插件 ROS 工作区并重启旧参与节点和 Gateway。

## v0.5.0 历史功能 · 按任务自主组队

给 Mission Agent 一项任务，例如“留一辆车在原地待命，其余合适的车编队前往 map 坐标 (0.2, -0.5)，朝向 0”。也可以把人数和车辆选择都交给 Agent。

Agent 结合任务、在线状态、可用任务位、传感器和车辆位置，从已配置的候选池选出至少两辆车。计划中的 `robot_ids` 只列入选车辆，第一辆领航，后车依次跟随前车。各车分别获得授权，全部入队后才接管速度输出。未入选车辆保留自己的运动资源。

**[启用三车候选池和验证自主组队](USAGE.md#让-agent-自主选队)**。现有双车示例保留原来的顺序。多车模式限于专用 ROS1 仿真，支持任务开始前选队，行驶期间成员和领航保持不变。三车已在开阔 Gazebo 场景验证，更大队伍仍需逐个场景验收。

## 双车版本的历史验证

v0.4.0 已落实相对队形评价：终点间距0.6±0.1m、侧向≤0.15m、跟随在后方并保持
1秒；跟随者朝向和先静止不再作为队形门槛。过程另统计时间加权误差、达标比例
和持续超限，目标抵达与停车分别报告。停车未确认仍保留资源冻结。插件自有
Action 消息已扩展、构建安装；旧参与节点/Gateway需重启。完整口径见
[完成、取消和失联](USAGE.md#完成取消和失联)。

新判据已通过268项回归和真实隔离 Gazebo 绕障/取消验收。完整任务结束时两车
间距约0.545m、侧向误差约3.8cm、朝向差约128°，仍按相对队形判定为合格；
过程约98.5%有效时长达标，双方确认停稳。旋转保持队形、错误前后/并排位置、
短时与持续超限、目标未抵达、队形/目标已达标但停车未确认等合成用例已覆盖。
证据为 `results/formation-abc-swarm/evaluation-20261104/`。核心/SDK256文件及公开
Tool合同仍一致；这些是新工程评价口径的验证，不是控制算法优于旧算法的证据。

插件 `fireclaw.formation.abc-swarm` 提供 Formation Skill 和[规划、执行及状态工具](USAGE.md#工具和任务参数)。Agent 选择成员和目标，独立 ROS1 运行时负责跟随控制、本机 LaserScan 人工势场避障和近障停车。实机模式不注册这些工具。

默认算法固定来源是 `tianbot/abc_swarm@e0ec81ed65e03ac9bb285488124a7948cf46a330`。独立验证使用新版 tracker；默认后端复用逐字未改的 `leader_follower_control.py`、`point_control.py` 和 `feedback.py`，附 BSD 许可证与来源摘要。源码位于 `ros_ws/src/abc_formation_runtime/src/abc_formation_runtime/vendor/`，不使用旧版 `leader_follower.py`。

**启用配置、启动步骤、参数与故障恢复见 [使用说明](USAGE.md)。** 插件注册不会启动参与节点。只有全队实际停止后才确认完成或取消，无法确认则返回 `lost` 并保留资源。

避障方法、固定参数、激光数据要求和复现命令见 [局部避障说明](OBSTACLE_AVOIDANCE.md)。原始上游源码保持不变；新增逻辑位于插件自己的运行时中。

v0.3.0 将共同规划和成员约束移回插件：`propose_joint_formation` 是插件通过公开 `ToolSpec` 注册的 Tool，直接准备两条普通任务。FireClaw 不再生成该 Tool、不保留 `joint_operation` 或共同成员展开规则，也不隐藏其他任务的规划入口。成员规则由插件自己的 `PlanValidatorSpec` 校验器提供，宿主保留通用安全和授权链。插件内新增可信 `module:factory` 控制器接口，默认 ABC 与独立 slot pursuit 基线共用相同 Tool 请求与停止协议；替换算法只涉及插件/配置。接口、配置和复现步骤见 [稳定接口与算法替换](USAGE.md#稳定接口与算法替换)。slot pursuit 用于验证替换边界，不声称新的研究算法。

v0.3.0 验收记录为 `results/formation-abc-swarm/decoupling-20261104/checks.json`：**546 项回归通过**，切换前后 **256 个核心/SDK Python 源文件及公开 Tool 合同一致**。ABC 标准绕障、四类故障/取消链路，以及 slot pursuit 绕障/取消分别通过；当前配置模型两次只读预览均调用插件 Tool 并生成完整双车并行计划，无无效提案。各场景分属不同隔离批次，记录明确标注来源；不把含夹具错误的整批运行算作通过。另修复了插件把终态 status 先到误判为 action result 丢失的时序问题，真正缺失结果仍保持 lost 和资源锁。

FireClaw 通用恢复规则现支持完整仿真重启：冻结之后新启动的本机 Gazebo 实例就绪、
所有停止见证通过后，Robot Gateway 自动恢复旧异常冻结；主动急停仍需人工恢复。
仅重启 Gateway 不足以恢复。此调整位于宿主运行管理与 ROS 适配器，编队算法、公开
Tool 参数和 SDK 保持原合同，无需重编译 ROS 工作区。见
[完整仿真重启后的自动恢复](../../docs/deployment/operator-readiness-recovery.md#完整仿真重启后的自动恢复)。

v0.3.1 补齐仿真停止证据服务，配套导航插件 v0.1.1 在专用场地未启动
`move_base` 时，通过 ROS 图和连续新鲜里程计核对停车。只使用现有 SDK
接口，256 个核心/SDK 源文件及 Tool 合同保持不变。隔离验收已通过重启
保留冻结、暂停仿真拒绝恢复、双机精确确认后恢复，以及恢复后正常调用编队
并共同取消停稳。记录为 `results/formation-abc-swarm/recovery-20261104/isolated-restart/summary.json`。
本次只需重启加载 Python 插件，无需 ROS 重编译；具体流程见
[恢复命令返回 BLOCKED](USAGE.md#恢复命令返回-blocked)。

v0.3.2 修正专用 Gazebo 模型在特定轮胎角度下的零指令漂移：原摩擦方向会随
车轮转动而退化，导致领航车无法保持静止、初始成形失败，随后也无法提供共享
停车证据。插件拥有的模型覆盖将方向固定在轮轴上，不改机器人公共模型或
核心/SDK，不修改编队算法和停车判据。场景标识升级为 `formation_apf_arena_v3`，
旧世界须重启才能载入实体模型修复。现场轮胎角度的修复前失败/修复后零速、
完整抵达与取消对照位于 `results/formation-abc-swarm/lost-20261104-user/`。

本轮 258 项回归通过。相同现场轮胎角度下，零指令最大角速由约
`0.051 rad/s` 降到 `0.00034 rad/s`；无障碍完整抵达误差约 2.6 cm，最终 v3
绕障抵达误差约 2.9 cm、车轴槽位误差约 1.0 cm、保守障碍净距约 15.2 cm，
均确认共享停车。v3 的零速、恢复、绕障、激光断流/无效、取消和节点崩溃七类
场景分别验证，来源跨三个批次。长批中另有激光健康准入拒绝及通用 Mission
日志 JSON 错误，保留整批失败状态，不将其算成整批通过，也未为此改核心或
放宽门禁。完整来源和仍存限制见该目录的 `checks.json`。

追加偏置初态试验曾测得相对航向误差 `0.18468 rad`，超过 `0.12 rad` 验收阈值；一次标准场景也因激光短暂过期安全停车。这些失败证据保留，不能将接口解耦或标准场景通过解释为任意初态精度、场景适用性或执行成功率保证。用户现有服务未自动重启，旧任务急停与准入未自动恢复。

## 历史验证记录

以下记录对应各历史版本；v0.2.4 的宿主共同节点方案已被 v0.3.0 移除。

v0.2 避障验收通过：带圆柱绕行、激光断流、无效激光、单方取消、参与节点崩溃五场景，以及单独的无障碍成功场景。绕行的最小保守障碍净距 `0.15090 m`、终点跟随槽位误差 `0.00946 m`；两种激光故障均双车停稳并正确上报 Mission failed。最终记录为 `results/formation-abc-swarm/apf-20261103-7/summary.json`、`apf-20261103-clear/summary.json`；当时相关回归 428 项通过，构建/安装与回归汇总在 `apf-build/checks.json`。这组执行测试无模型调用、无真实硬件。

v0.2.1 补齐自然语言规划与封存计划对插件参考目标的支持，并保留具体语义错误供模型修正。实际配置模型已经通过带历史上下文、实时双机状态的只读规划验证，生成正确的双机并行编队预览；相关扩展回归 **604 项通过**，见 `results/formation-abc-swarm/llm-planning-20261103/`。更新后需重启 FireClaw 的三个 Gateway，继续测试步骤见使用说明。

v0.2.3 优先保留当前评估结果，避免旧历史占用上下文后重复评估；已完成的评估在本次预览中不再重复提供。任务参数复用执行工具的完整 schema，并声明共同参与成员，预览前拒绝参数拼错、缺少成员、串行参与及双方参数不一致。相关回归 **822 项通过**，见 `results/formation-abc-swarm/assessment-loop-20261104/pytest-final.log`。本次修复保持原规划/调用上限，未修改 ROS 控制器；更新后重启三个 FireClaw Gateway 即可，空闲的 Gazebo 可继续使用。

当前配置模型 `openrouter/free` 的最终三次只读复验均生成正确双车并行预览，每次评估一次，耗时约 115.3 / 56.6 / 80.2 秒。模型的参数/成员错误在预览前被拒绝并修正，无确认或运动下发。最终证据为 `results/formation-abc-swarm/assessment-loop-20261104/validated/live-checks.json`，汇总为同目录上一级的 `checks.json`；此前 `run-*` 和 `final/` 批次保留失败证据，不作为最终通过结果。这是当前任务的重复验证，未评测所有模型和措辞的成功率。

v0.2.3 后续仍被操作员复现：模型修正 intent、缺成员和两侧不同参数时耗尽四回合。v0.2.4 改用宿主生成的有类型规划入口 `propose_joint_formation`，共享参数只提交一次；编译器将一个显式共同操作展开为精确绑定成员的并行任务，并维护前后依赖。旧逐机图保持原语义，模型有共同入口时隐藏旧 `propose_plan`。当前配置模型连续五次首次提案即有效，耗时 23.3 / 25.5 / 23.6 / 36.0 / 25.1 秒，均无参数/成员修正；**826 项回归通过**。证据为 `results/formation-abc-swarm/joint-planning-20261104/checks.json`。这些仍是只读预览，无运动下发；不将有限重复验证表述为所有模型的成功率保证。

v0.2.5 修复运行时 TF 时间戳浮点往返丢失纳秒，以及偏位/偏航后初始成形长期无法收敛的问题。初始成形复用已有车轴/朝向控制，并增加 20 秒误差无改善停车；行进跟随和 APF 安全阈值保留。记录中的偏位姿态经隔离仿真完成五场景回归，**836 项测试通过**，见 `results/formation-abc-swarm/tf-precision-20261104/checks.json`。该版本涉及运行时，当前工作区已构建/安装；旧任务若为 lost，应先停止旧仿真并按 [恢复步骤](USAGE.md#授权后等待成形或出现-lost) 核对并恢复新任务准入。终态真值/TF差异和精度边界见局部避障说明。

v0.2.6 修复 v0.2.5 插件评估把 ROS Time 与浮点秒混用、异常被吞掉后误报反馈过期的回归。精确 TF 查询和数值年龄计算现在使用独立变量，失败成员返回 error_type/feedback_error。当前 ROS 只读评估通过，插件/SDK 相关109项测试通过；没有再次修改FireClaw核心或控制器。用户当前两车仍因上一任务停止未确认保持急停及准入关闭，因此不能把评估通过等同于完整集成可执行。证据及边界审查见 `results/formation-abc-swarm/boundary-audit-20261104/`。

未加入避障的接入基线验收为 `results/formation-abc-swarm/fireclaw-20261103-7/summary.json`：正常抵达、单方取消、强制杀死一个参与节点三条链路均通过。正常目标误差 `0.02064 m`；取消时 Mission 和两侧 Task 均为 cancelled；崩溃时两侧实际停稳但保持 lost 与资源锁。测试无模型调用、无真实硬件。

上述接入基线的插件、SDK、任务合同、规划与 Gateway 统一回归为 383 项通过，汇总见 `results/formation-abc-swarm/integration-build/checks.json`；避障版本另行保存验收证据。

## 独立算法验证的复现

需要 ROS Noetic、系统 Python3、catkin、nose、NumPy、SciPy、TF、Gazebo 和本仓库已构建的 TurtleBot3 模型工作区。以下命令从 FireClaw 仓库根目录运行；`/tmp/abc_swarm_check` 使用新的空目录。

```bash
mkdir -p /tmp/abc_swarm_check/ros_ws/src /tmp/abc_swarm_check/ros-home
curl --fail --location https://codeload.github.com/tianbot/abc_swarm/tar.gz/e0ec81ed65e03ac9bb285488124a7948cf46a330 --output /tmp/abc_swarm_check/source.tar.gz
tar -xzf /tmp/abc_swarm_check/source.tar.gz -C /tmp/abc_swarm_check
ln -s /tmp/abc_swarm_check/abc_swarm-e0ec81ed65e03ac9bb285488124a7948cf46a330 /tmp/abc_swarm_check/ros_ws/src/abc_swarm
export ROS_HOME=/tmp/abc_swarm_check/ros-home
export SETUPTOOLS_USE_DISTUTILS=stdlib
source /opt/ros/noetic/setup.bash
catkin_make -C /tmp/abc_swarm_check/ros_ws --only-pkg-with-deps abc_swarm -DPYTHON_EXECUTABLE=/usr/bin/python3
catkin_make -C /tmp/abc_swarm_check/ros_ws install
source /tmp/abc_swarm_check/ros_ws/install/setup.bash
python3 -m unittest discover -s /tmp/abc_swarm_check/ros_ws/src/abc_swarm/tests -p test_leader_follower.py -v
python3 -m unittest discover -s /tmp/abc_swarm_check/ros_ws/src/abc_swarm/tests -p test_feedback.py -v
```

只运行选定控制器及其反馈校验相关的回归；压缩包不带 Git 历史，不能声称已完成依赖旧 Git 基线的全仓兼容检查。

## 双 TurtleBot3 仿真

```bash
source /opt/ros/noetic/setup.bash
source robots/turtlebot3_burger/ros_ws/devel/setup.bash
env PATH="/usr/bin:/bin:$PATH" /usr/bin/python3 extensions/formation-abc-swarm/validation/verify_gazebo.py \
  --abc-workspace /tmp/abc_swarm_check/ros_ws \
  --output-dir results/formation-abc-swarm/new-run \
  --run-motion
```

输出目录必须不存在。省略 `--run-motion` 时仅检查空闲启动。脚本校验已安装算法与固定源码的摘要，并自行配置 ABC Swarm Python/ROS 查找路径，避免另一个 catkin 工作区覆盖路径。

完成后可用系统 Matplotlib 从测量数据生成 PNG/SVG：

```bash
/usr/bin/python3 extensions/formation-abc-swarm/validation/plot_results.py results/formation-abc-swarm/new-run
```

验证使用独立 loopback ROS/Gazebo master、无 GUI 空世界和两台 Burger 模型。没有 `move_base`、动捕客户端或底盘驱动。领航车速度是测试输入，跟随车由上游节点独占发布。TF 使用仿真里程计的实测位姿；误差、车间距与停止检查另用 Gazebo `model_states` 真值，不能用发出的速度请求充当实际运动证据。

预设：车轴相对偏移 `(-0.6, 0.0) m`，前置控制点 `0.1 m`，增益 `0.5`，速度上限 `0.15 m/s`、`0.6 rad/s`，TF/里程计超时均 `0.5 s`。左右转弯输入为 `0.07 m/s`、`±0.12 rad/s`。

验收包括空闲零输出、初始成形、直线、左右转弯、直线恢复、领航停车后的稳定、运行中禁用、领航里程计中断、相对 TF 中断、反馈恢复和节点正常退出。运动阶段排除起始 3 秒后，车轴误差 P95 须小于 `0.12 m`，控制点误差 P95 小于 `0.08 m`。全程车中心距离至少 `0.35 m`。失联/禁用/正常退出后须在 `0.9 s` 仿真时间内观察到新零指令，`1.3 s` 后持续观察到实际低速停车；清理阶段的补发零指令不参与判定。

`summary.json` 保存判定和参数，`samples.jsonl` 保存测量，进程日志分别保留。脚本只清理自己创建的进程。

## 2026-11-03 独立验收结果

固定版本构建、安装成功，相关上游回归 `8/8` 通过；双车 `11/11` 项验收通过。最终证据目录为 `results/formation-abc-swarm/gazebo-20261103-4/`，共 1217 个测量样本，使用 Gazebo 仿真时钟。早期工作区路径和验收计时源问题已修正，早期运行不能代替最终验收。

| 测量项 | 结果 |
| --- | ---: |
| 直线车轴位置误差 P95 | 0.00592 m |
| 左转车轴位置误差 P95 | 0.08403 m |
| 右转车轴位置误差 P95 | 0.10285 m |
| 左/右转前置点位置误差 P95 | 0.00359 / 0.03096 m |
| 停稳后车轴位置误差 | 0.00759 m |
| 全程最小车中心距离 | 0.57058 m |
| 运行中禁用→首次观察到零指令 | 0.036 s |
| 领航里程计中断→首次观察到零指令 | 0.506 s |
| 相对 TF 中断→首次观察到零指令 | 0.486 s |
| 节点 SIGINT→首次观察到零指令 | 0.001 s |

上述停机用例均在触发后 `1.3 s` 起持续满足实测线速度 `<0.008 m/s`、角速度绝对值 `<0.03 rad/s`。零指令延迟与实际停稳是不同证据，不把它们混为一谈。正常 SIGINT 后上游 `Rate.sleep()` 抛出未捕获的 `ROSInterruptException`，进程返回 `1`；本次单独确认了新零指令和实测停车，后续进程管理应区分主动停止与意外崩溃，不能仅依据退出码推断停车。

## 原始控制器的验证边界

上面独立控制器试验约束跟随车前置点的位置，车轴偏移和航向在转弯时有差异。裸 follower 不含目标导航、地图避障、参与者授权或任务接口；本插件在独立运行时中补充了目标控制、参与协议和 ROS Action。插件崩溃处理的证据见使用说明；实机、定位漂移、狭窄通道、任意初始队形和任意速度仍未验证。

原始 tracker 禁用时仍发布零速度，不能直接与导航输出并挂替代本插件的输出持有/释放机制。本工作提供工程验证基线，不声称新的编队算法贡献。
