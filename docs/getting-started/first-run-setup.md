# FireClaw 首次设置

**拿到便携包后**，请先看[首页的下载和解压步骤](../../README.md#下载安装包)。第一次运行 `./fireclaw` 时，上位机选 **3**，车端选 **2**。AI 配置和车辆配对均可稍后完成。另见[主界面操作](station-tui.md)、[双端接入](vehicle-pairing.md)和[模型设置](ai-setup.md)。

## 新设备安装

每台设备单独运行 `uname -m`，按架构选 [x86_64](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-0.1.0-tui-linux-x86_64.tar.gz) 或 [ARM64](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-0.1.0-tui-linux-aarch64.tar.gz) 包。完整解压到新目录，包内已包含 Python 和应用依赖。Linux x86_64 经过原生测试，ARM64 使用 QEMU 验证。麒麟和实际车端的系统、ROS 及驱动仍需在设备上确认。

| 设备 | 首次使用 | 日常使用 |
| --- | --- | --- |
| 车端 | 选 **2**。等待硬件检查和配对码，保持窗口打开。 | 运行 `./fireclaw`，保持只读通信窗口打开。 |
| 上位机 | 选 **3**。设置或跳过 AI，车端已有配对码时选 **1** 搜索，未准备好时选 **2** 进入主界面。 | 运行 `./fireclaw` 继续对话。输入 `/devices` 管理配对，`/status` 查状态。 |
| 仿真电脑 | 选 **1**，使用版本匹配的仿真资源配置 Gazebo。 | 使用 `./fireclaw start` 启动仿真，再使用 `./fireclaw open` 打开控制台。 |

已通过 wheel 安装时，把 `./fireclaw` 换成 `fireclaw`。默认用户数据放在 `~/.fireclaw`，移动或替换便携包时可继续使用该目录。
车端服务已部署后应固定程序目录。迁移目录后由部署人员更新服务中的解释器路径。

## 车端硬件检查

### 普通用户

1. 给小车和传感器通电，等车载系统启动。在**小车本机**解压便携包。
2. 运行 **车端自动接入.sh**。也可以在终端运行 `./fireclaw` 并选 **2**。无需输入配置文件、话题名或上传报告。
3. 看「已接入」和「待确认」。例如「已接入　电池　电量 72%」表示本次已读到电量。「待确认　激光扫描」只会暂停对应输入，其他已确认的数据仍可查看。

保持车端终端打开，硬件状态会定期更新。配对流程见下方[上位机连接](#上位机连接)。重新选择角色请运行 `./fireclaw setup`。同一用户配置了上位机时，默认入口优先打开上位机，车端脚本仍可单独使用。

| 界面提示 | 可以怎么做 |
| --- | --- |
| 小车未连接或数据暂未更新 | 确认设备供电和接线，等车载系统启动完成后重新检查。 |
| 发现多组车辆信号 | 只连接目标小车后重新检查。若必须共用网络，请设备供应方预设本车范围。 |
| 同一项有多个来源 | 该项暂不选用。由设备供应方预设对应设备或排查重复驱动。 |
| 发现仿真或回放信号 | 退出仿真或回放，回到小车本机再检查。 |
| 提示缺少读取组件或使用 ROS 2 | 请设备供应方确认车载软件版本。本版自动接入需要 ROS 1 和已工作的硬件驱动。 |

自动接入每次读取一小段实时数据，退出后结束订阅。它不会安装驱动、启动底盘、发送运动指令或开启自主探索。它也不会修改车辆已有的控制配置。实车任务仍需完成[部署和现场验收](#实机边界)。

### 部署与诊断

`./fireclaw setup --auto-vehicle --json` 可读取同一轮结果。有可读数据时状态为 `observing`，无可读数据时为 `waiting_for_vehicle`。逐项检查 `vehicle_adaptation.bindings`、`readings` 和 `pending`。自动检查使用环境中已配置的 ROS 1 Master，默认连接本机。对于标准安装的 Noetic，会尝试直接使用系统中的 `/opt/ros/noetic/bin/rostopic`，免去用户加载终端环境的步骤。

程序按消息类型和唯一发布者选择来源，最多并行 4 路、总共 8 路，每路最多等待 3 秒。要求两条消息时间戳递增、坐标系一致，时间戳在采样时刻前 5 秒至后 1 秒之间。读取前后会核对注册信息。低频、时间未同步或无时间戳的设备可能显示待确认。看到点云只证明有点云输入。图像编码只能提示数据格式，无法证明相机已经标定。

已激活的实车配置会用于限定车辆范围、核对导航绑定、预览插件匹配结果。已有仿真配置不会用于实车。自动接入首次成功后会在 `$FIRECLAW_HOME/state/vehicle-observer.json` 写入本机私有的输入映射和检查时间，供再次启动和显示变化使用。不会保存原始消息、图像或位置，不会将上次接入结果用作本次在线证据。再次检查发现旧来源已离线时会移除对应映射。

如需进一步检查本机接口、ROS 注册及单条消息接收情况，以下命令只生成技术报告，不改变自动接入状态。

```bash
./fireclaw setup --hardware-only
```

| 看到的结果 | 含义和下一步 |
| --- | --- |
| 系统、架构、逻辑处理器和内存 | 核对是否在目标车辆上运行。64 位 ARM 设备的架构通常显示为 `aarch64`。 |
| 串口、视频设备、CAN 接口 | Linux 能看到这些接口。设备型号、驱动和接线还需核对。通过以太网连接的雷达也可能只出现在 ROS 信号中。 |
| 已收到 ROS 数据 | 本次读到一条对应消息。请确认当前 ROS 网络连接的是目标小车，多车和仿真环境都可能提供同名信号。 |
| 有发布者，待采样 / 本次采样未确认 | ROS 已有驱动注册。请核对驱动是否持续发送数据，并在加载了 ROS 环境、能使用 `rostopic` 的终端复查。 |
| 有订阅者，待实车验收 | 有节点订阅了速度指令。检查期间不会发送运动指令，底盘响应仍须现场验收。 |
| 暂时无法连接 ROS 1 | 本机接口仍可查看。请部署人员核对 ROS Master、车端驱动和当前终端的 ROS 环境，然后复查。 |

检查按 ROS 1 消息类型列出激光扫描、点云、里程计、图像、IMU 和电池状态。为控制等待时间，优先为每类传感器选一个话题，总共最多采样 8 个话题，每个话题最多等待 2 秒。报告只保留检查结果，不保存图像和传感器消息正文。

部署人员可用已审核的实机配置对照雷达、里程计和速度指令的话题名。下方命令只输出检查报告，保留当前配置和启动状态。

```bash
./fireclaw setup --hardware-only --profile /path/to/fireclaw.real.toml --json
```

报告中的 `hardware_check.configured_navigation` 展示各配置项的观测结果。`declared_capabilities` 来自配置文件。`hardware_checked` 表示检查已执行，车辆能否执行任务仍取决于运行时状态和现场验收。

### 小车该用哪套导航

先看「车端硬件检查」中的扫描和点云结果。单线雷达通常提供平面扫描。多线雷达、深度相机都能提供点云，同一台车也可能同时发布两种数据。检查程序不会从点云推断雷达型号或线数。

| 本次检查结果 | 使用建议 |
| --- | --- |
| 有平面扫描，车辆在单层平地行驶 | 核对地图、定位、里程计、速度接口和导航服务。匹配后可由 `move_base` 执行二维导航。 |
| 同时有点云和扫描 | 车端按配置核对扫描来源。若扫描来自点云投影，还会核对转换节点及两路数据。 |
| 只有点云 | 先确认点云来自雷达。可用[三维激光与地形插件](../../extensions/lidar-terrain/README.md)在仿真或回放中保存地图、检查地形并预览局部路径。二维导航仍需要经过验证的平面扫描。 |
| 有高差、坡坎或地形不明 | 将地形标为 `uneven` 或 `unknown`，保留对平面导航和探索的阻断，等待地形评估。 |
| 已有地图 | 二维地图由 `navigation.map_file` 引用，YAML 及其图像文件均需存在。缺文件时修复路径。三维点云文件不能直接替代二维地图。 |
| 无预建地图 | 导航需要有在线栅格地图和定位。当前 Explore Lite 与 RGB-VLM 只在仿真中开放，安装向导会说明限制。 |

查看具体工具的匹配结果可在小车本机运行 `./fireclaw setup --hardware-only --profile /path/to/fireclaw.real.toml`。配置中的 `plugins.paths` 要指向已部署的插件目录。更新程序时也请更新相应插件的 `fireclaw.plugin.json`。缺失的插件和未声明需求的工具会单独列出。

**部署人员配置示例**见 [实机模板](../../fireclaw.real.example.toml)。既有单层导航配置默认沿用 `[robot]` 中的 `terrain = "planar"`。若已有经过标定和现场验证的点云投影服务，可在现有的 `[deployment.bindings.navigation]` 中设置以下字段。示例话题和节点名须换成现场值。

```toml
scan_topic = "/scan"
projection_source_topic = "/roof/points"
projection_node = "/sensors/cloud_to_scan"
```

原生平面雷达省略两个 `projection_` 字段。配置投影后，转换节点必须在 ROS 图中订阅指定点云并发布指定扫描。点云或扫描失效都会阻断依赖它们的工具。FireClaw 不会启动转换服务，也无法从话题关系判断投影高度是否覆盖车身或传感器是否已标定。若另需在报告里标注已核对的三维雷达，可在 `[[robot.sensor_discovery.rules]]` 中用精确话题名、`message_type = "sensor_msgs/PointCloud2"`、`sensor = "lidar_3d"` 和 `confirmed = true` 记录人工核对结果。

**安装与运行的区别**　安装报告中的 `hardware_check.tool_matching` 只列候选方案和未满足的条件。车端 ROS 1 Gateway 会在 `/state` 返回的 `robot_state.sensor_diagnostics.tool_matching` 里更新已注册工具的实时匹配情况。Agent 在规划和每步执行前复查，当前数据过期会阻止新的调用。已在执行的任务继续由对应运行时的监控和停机流程负责。匹配结果不授予运动权限。

## 上位机连接

### 首次配对

详见[双端操作步骤与常见问题](vehicle-pairing.md)。两端接入同一可信局域网后，请保持小车静止。

1. 在小车端运行 `./fireclaw`，首次选 **2**，等到显示车辆名称和 6 位配对码。
2. 在上位机主界面输入 `/devices`，选 **1** 搜索。核对名称和地址，输入车辆序号，再输入配对码。输入的数字不会显示。首次向导中已经开始搜索时，直接核对车辆即可。
3. 在上位机主界面输入 `/status` 检查只读状态。如需单独的网页状态页，可运行 `./fireclaw station`，按 `Ctrl+C` 关闭网页服务。下次先在车端再在上位机运行 `./fireclaw` 即可重连。

配对码 5 分钟有效，最多发起 5 次交换，成功后立即失效。请只在可信局域网内使用，不要共享配对码或设备数据目录。预览版使用本地 IPv4 子网，通过 UDP 37655 发现，TCP 37656 提供 HTTPS 只读连接。单独启动的网页服务只在本机 127.0.0.1 提供状态页，默认端口 8766。仅检查传感器、无需联网配对时，可用 `./fireclaw setup --auto-vehicle`。

配对服务仅允许查看车辆状态。它不会打开真实任务网关、启动底盘或允许行驶。单机联调可在两个终端分别使用独立的 `FIRECLAW_HOME`，运行 `./fireclaw setup --local-only`，依次选择 2 和 3，在上位机连接步骤选 1。

### 已部署任务网关的高级配置

部署人员先让车端的 Robot Gateway 在现场网络提供 HTTPS，给上位机交付经过审核的 Profile 和可信 CA 证书。访问令牌通过独立渠道提供。上位机通过浏览器使用本机控制台，无需安装 ROS 或车端驱动。

向导通过 HTTPS 读取车端状态并核对机器人 ID。它保存连接配置的位置和摘要，令牌保存在当前用户专用的凭据文件中。重新打开控制台时会再次核验车端。连接成功表示当前能够读到指定车辆的状态，任务仍按控制台的就绪检查及授权流程执行。

`fireclaw station` 默认在本机端口 8766 打开控制台，按 Ctrl+C 关闭上位机控制台。如果端口已被占用，使用 `fireclaw station --port 8767`。车端服务和现场安全流程由部署人员管理。

部署人员可复制 [上位机 Profile 示例](../../examples/robot_profiles/operator_station.example.toml)，填入现场使用的机器人 ID、HTTPS 地址、能力和计划器配置。车端 CA 及可选的 mTLS 客户端文件放在配置指定位置。证书相对路径从 Profile 所在目录解析。配置移动或修改以后，重新运行向导核验。

自动化核验可先通过受控环境提供 `FIRECLAW_ROBOT_GATEWAY_TOKEN`，再运行以下命令。

```bash
fireclaw setup --mode station --profile /path/to/station.toml --no-start --json
fireclaw station --no-browser
```

## 仿真设置

便携包中的虚拟车 `/plan` 无需此步骤。要实际启动 TurtleBot3 仿真，请在配好 ROS 1 Noetic、Catkin、Gazebo 及相关编译依赖的电脑上操作，参见[仿真环境指南](../deployment/ros1-gazebo-debugging-guide.md)。

1. 下载本版的 [TurtleBot3 Burger 仿真资源包](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-sim-turtlebot3-burger-v1.tar.gz)。保留原文件名和压缩格式，放到 `fireclaw` 启动器旁。该资源包与本版应用校验目录匹配，独立于源码中的新实验场景。
2. 在解压目录运行 `./fireclaw setup`，选 **1 仿真电脑**，确认已准备好资源。也可用下方命令直接指定文件。
3. 程序会校验文件，准备工作区、生成仿真配置并启动服务。首次编译可能需要较长时间。若提示 Catkin 构建失败，请依据提示查看 `catkin_make.log`。如果日志出现 `importlib_metadata` 缺少 `EntryPoints`，请检查 ROS 所用系统 Python 的 `setuptools` 与 `importlib_metadata` 是否兼容。

```bash
./fireclaw setup --mode simulation --simulation-bundle ./fireclaw-sim-turtlebot3-burger-v1.tar.gz
```

以下高级示例使用已安装的 `fireclaw` 命令。使用便携包时请在命令前加 `./`。

默认用户文件位于 `FIRECLAW_HOME`；未设置该环境变量时使用用户目录下的 `.fireclaw`。生成内容包括：

- `simulation-bundles/turtlebot3-burger-v1/releases/<bundle-sha>/`：校验后的不可变资源；
- `simulation-workspaces/turtlebot3-burger-v1/releases/<fingerprint>/`：可续接的 Catkin install workspace 与 receipt；
- `profiles/gazebo-turtlebot3-burger-<version>-<sha-prefix>.toml`：只引用上述稳定 release，不写 Provider key；
- `state/active-profile.json`：只保存 Profile 路径、模式、模板版本和更新时间；
- `workspaces/gazebo-turtlebot3-burger/`：任务数据和 Agent workspace；
- `deployments/gazebo-turtlebot3-burger/`：内容寻址 Runtime release。

默认命令已编排 `setup → start → open`。以下命令用于后续独立运维，或配合 `setup --no-start`：

```bash
# 1. 启动后台守护进程与 Gateway
fireclaw start

# 2. 检查运行健康状态与 readiness
fireclaw status

# 3. 打开 Web Console 仪表盘（支持 --no-browser 仅打印 URL）
fireclaw open

# 4. 停止后台守护进程与其托管服务
fireclaw stop
```

`fireclaw stop` 只证明守护进程退出，不构成机器人已经物理停止的证据。没有 Robot Adapter/硬件回执时，
机器人物理状态必须保持 `UNKNOWN` 并由现场人员确认。

高级部署与故障恢复命令（如 `fireclaw deploy ...`、`fireclaw recover`）仍可按需使用。

## Web Console 运维控制台使用指南

通过 `fireclaw open` 打开的 Web 控制台（默认运行在 `http://127.0.0.1:8766/console`）是一个 MVP
运维界面。以下模块包含可验证的 UI/API 合同，也有尚未闭环的产品合同；不得把页面缺省值当作实机事实：

控制台只投影 Gateway/Adapter 提供的状态，不自行证明硬件事实。尚未收到 readiness、急停或停止证据时，页面显示 `UNKNOWN`；`ready` 表示任务准入条件满足，不代表机器人已经物理停止。

### 1. 首页概览 (Overview)
- **准入状态**：显示 Mission Gateway 当前返回的 evidence envelope；缺失或非 fresh 值统一显示 `UNKNOWN`。
- **机器人/模式/Profile**：来自 Gateway 启动时冻结的 runtime identity，包含 Profile path、SHA/revision、
  deployment mode、robot ID 和可选 deployment fingerprint。Web 不使用 legacy scalar 或注册表第一项回退。
- **机器人 readiness**：来自本次 Robot Gateway `/state` 探测或明确的 stale/unknown 证据；页面不再使用
  registry heartbeat 的 `is_online` 布尔值冒充本次实测在线。
- **推荐入口**：只根据当前 Gateway 投影切换页面，不构成动作准入或物理安全判断。

### 2. 任务下发 (Task Dispatch)
- **自然语言与搜救模板**: 支持在输入框中输入自然语言指挥指令（例如“去A区搜索被困人员”），亦可一键填入常见搜救预设。
- **意图理解与计划预览 (Intent Preview Prototype)**：点击“解析任务”后显示结构化意图卡片：
  - **解析意图 (Parsed Intent)**: 系统理解的标准化任务目标；
  - **执行机器人 (Target Robot)**: 拟指派的本体 ID；
  - **预估规划步骤 (Planned Steps)**: 步骤编号与原子 Tool 序列；
  - **当前风险等级 (Risk Level)**: 安全与环境风险评估。
- **确认下发**：Web 不再自动确认，必须显式点击按钮；但当前 preview 不是 server-owned immutable
  PlanArtifact，`/tasks` 也尚未保证执行同一计划，因此这不是完整的 preview-to-execution 安全合同。

### 3. 执行监控 (Real-time Execution)
- **SSE 事件流**：控制台订阅 Gateway 事件总线。HTTP `accepted` 只显示为请求已接受；页面不再伪造
  `RUNNING`、`move_base` 或导航进度，执行状态必须来自后续权威事件。
- **严格取消三态状态机 (Strict 3-State Cancel Machine)**: 三态按证据来源推进，不根据任务终态猜测机器人运动状态：
  1. `cancel_requested` (取消请求已发送): 网关接受任务层取消请求；不表示制动已经开始；
  2. `stopping` (机器人报告正在停止): 仅由机器人运行时的 `robot.stopping` 反馈进入；
  3. `stopped_confirmed` (已确认物理停止): 仅在 `task.stopped` / `robot.stopped_confirmed` 同时携带 `physical_stop_confirmed=true` 和 `stop_evidence` 时进入。

`task.cancelled` 与 `mission.cancelled` 不是物理停止证据。未接入权威停止反馈的 Adapter 不会显示第三态；操作员应继续按停止未确认处置，必要时执行现场急停。

### 4. 恢复中心原型 (Recovery Request Prototype)

- 页面显示 Gateway 当前阻断摘要和可用诊断快照；没有证据时明确显示 `UNKNOWN`，不会补出防跌落、雷达
  距离或急停释放状态。
- 当前按钮只提交带操作员确认的 Mission Gateway 准入投影重置请求。它没有接入 Robot Gateway 的正式
  request/confirm/TTL 两阶段恢复，不确认物理停止，也不自动恢复旧任务。实机仍须走
  `fireclaw recover` 与 hardware-safety 现场流程。

### 5. 配置助手原型 (Experimental Settings Assistant)

- 5 类模板、ROS 图发现、core Schema 表单、diff、内容快照与回滚组件已经存在，但尚未形成统一的
  Plugin-manifest 权威 Schema 或可直接启动的完整 Profile。
- Web discovery 与 backend 字段合同、typed topic/action probe、保存路径边界、全量验证、原子替换、
  SecretManager 引用和 known-good 回滚仍待完成。
- Gateway 未提供 active Profile 时，Web 会拒绝猜测保存和回滚目标。即使内容快照写入成功，也只表示
  内容与哈希已记录，不证明 Profile 可启动或满足实机安全要求。

### 6. 友好错误提示与操作员处置引导 (Friendly Error Guidance)

已接入 FriendlyError 的路径使用 4 段式提示，并可按需展开底层技术详情：
- **4 段式标准化结构**:
  1. ❶ **发生了什么**: 异常原因及受影响的传感器/主题/节点；
  2. ❷ **机器人安全证据**：当前固定为 `UNKNOWN`，直到 typed Adapter evidence 合同完成；
  3. ❸ **自动处置回执**：当前明确表示没有可验证回执，不从错误码推断已制动、下电或安全；
  4. ❹ **建议下一步**: 操作员现场处置指引与排错建议。
- **Web Console 交互体验**:
  - **CRITICAL 严重错误**：弹出 4 段式模态框、文字建议与可折叠技术详情；建议项不代表对应 handler
    已注册或动作已执行；
  - **WARNING 警告**: 弹出双行增强 Toast 提示（含安全状态小字与 `查看详情 →` 跳转链接，8 秒持续展示）；
  - **INFO 提示**: 右下角轻量提示。
- **CLI 终端调试与错误字典**:
  - CLI 执行时默认输出带状态图标与中文分段的友好框；
  - 添加 `--verbose` 参数可展开技术堆栈与诊断信息；
  - 运行 `fireclaw errors list`（支持 `--category`, `--severity`, `--json`）可检索全部 40+ 条注册错误码；
  - 运行 `fireclaw errors get <error_code>` 可查看单条错误码定义与推荐处置动作。


## 中断与重复运行

setup 是可续接且幂等的：

- 已生成的 Profile 不会被覆盖；
- bundle、Catkin workspace 与部署 release 都有独立 fingerprint/receipt；验证一致时返回 `reused=true`；
- Catkin 构建失败会保留失败 receipt 与有界日志；修复依赖后同一命令续接相同 fingerprint 目录；
- Gateway 已运行时会重新验证健康度，再续接打开控制台；
- Profile 损坏、模式不一致或路径为符号链接时保持失败，不会自动“修复”成另一套配置。

完成 bundle、workspace、Profile 与部署 release，但不启动 Gazebo、Gateway 或浏览器：

```bash
fireclaw setup --mode simulation --no-start --no-browser
```

`--no-deploy` 仍可用于更早的计划诊断；正常首次设置不需要这些参数。

## 实机边界

首次设置不会生成真实机器人 Profile，也不会自动部署或启动实机。实机只能使用已经人工审查的 Profile：

```bash
fireclaw setup --mode real --profile /path/to/fireclaw.real.toml
```

该流程将车端硬件检查结果、ROS 发现结果和配置差异写入 `$FIRECLAW_HOME/drafts/real/` 下的审查草稿（`applied=false`）。
静态安全预检（`live=false`）通过后，向导将该配置设为当前 Profile。发现结果不会自动改写配置，向导也不会调用部署、启动车辆或运动接口。
运行前须人工审查草稿并完成独立的 hardware-safety 验收。实机需要独立的配置文件。

实机需要用户确认或提供的两个核心外部文件，统一存放在可见标准目录 **`~/fireclaw/`**（与隐藏目录 `~/.fireclaw/` 的密钥和运行态隔离）：

- **纯硬件底层启动文件**：`~/fireclaw/launch/robot_base.launch`（可通过 `./fireclaw setup --wizard-real` 自动生成包装入口，屏蔽原车自带 `move_base`/`amcl`）；
- **场地地图文件**：`~/fireclaw/maps/<场地名>.yaml` 及配套 `.pgm`（自己拷贝的地图与自主探索插件生成的地图统一存放于此，暂无地图可在向导中先跳过）。

模型密钥继续通过受控环境变量提供。实机现场的安装、验收和服务启用步骤见 [运行时部署](../deployment/plugin-runtime-deployment.md) 与 [小车与上位机接入指南](vehicle-pairing.md)。
