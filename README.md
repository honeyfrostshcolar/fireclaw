# FireClaw

FireClaw 是面向消防机器人的智能体框架。你可以先在电脑上用 AI 对话、预览虚拟车任务，等小车就绪后再配对，查看车辆和传感器状态。

**第一次用，只有一台电脑也可以开始。** [下载安装包](#下载安装包) → [先试用上位机](#先试用上位机) → [稍后连接小车](#稍后连接小车) · [日常使用](#日常使用) · [常见问题](#常见问题)

## 下载安装包

上位机是你操作的电脑，车端是小车上的电脑。**两端使用同一种程序，各自按 CPU 架构下载一份。** Linux 便携包已包含 Python 和应用依赖，解压即可运行。

| 这台设备的处理器 | 终端运行 `uname -m` 的结果 | [FireClaw 最新 Linux 便携版](https://github.com/honeyfrostshcolar/fireclaw/releases/latest) |
| --- | --- | --- |
| Intel 或 AMD 64 位电脑 | `x86_64` | [下载 Linux x86_64](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-0.1.0-tui-linux-x86_64.tar.gz) |
| 64 位 ARM 电脑或车载板 | `aarch64` 或 `arm64` | [下载 Linux ARM64](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-0.1.0-tui-linux-aarch64.tar.gz) |

麒麟系统也按上表选择。x86_64 已做原生测试，ARM64 已在 QEMU 中测试。麒麟真机、车载系统和驱动仍需现场验证。当前没有 32 位 ARM 或 Windows 便携包。

1. 下载上表中对应的 `tui-linux` 压缩包。在 GitHub 发布页手动选择时，跳过 `Source code` 和旧版 `onboard`、`pairing`、`vehicle`。
2. 右键选择“解压到此处”，打开解压出来的文件夹。看到 **开始使用.sh**、**上位机主界面.sh** 和 `python` 文件夹就对了。请保留整个文件夹。
3. 双击 **开始使用.sh**，选择“在终端中运行”。如果双击只显示文字，在文件夹空白处右键打开终端，运行下面的命令。

```bash
./fireclaw
```

<details>
<summary>也可以用终端解压和启动</summary>

在下载目录打开终端。以下命令以 x86_64 为例，ARM64 请把两处 `x86_64` 换成 `aarch64`。

```bash
tar -xzf fireclaw-0.1.0-tui-linux-x86_64.tar.gz
cd fireclaw-0.1.0-tui-linux-x86_64
./fireclaw
```

如需校验，在下载目录保存 [SHA256SUMS](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/SHA256SUMS)，运行 `sha256sum --check --ignore-missing SHA256SUMS`。确认所下载的文件显示校验成功。

</details>

## 先试用上位机

1. 在**操作电脑**首次启动时选 **3 上位机**。如果已经配置过上位机，程序会直接打开主界面。
2. **设置 AI** 时选 **1**，选择发给你 API Key 的平台，输入模型 ID 和密钥。粘贴密钥时屏幕不会显示字符。确认测试和保存时分别输入 `y`。只想查看小车状态可以选 **2** 跳过。
3. **连接小车** 时，暂时没车就选 **2 稍后配对，进入主界面**。车端已经显示配对码才选 **1 现在搜索**。
4. 顶部显示模型名后，输入“你好，请用一句话介绍自己”并回车。收到回复就说明 AI 已接通。看到“尚未配对”也能正常聊天。

想试任务规划，可以在主界面输入下面这一行。模型需要支持工具调用。看到“任务规划通过”和任务步骤，就完成了一次虚拟车预览，无需安装 Gazebo。

```text
/plan 去地图坐标 (2, 1) 搜索受困人员
```

模型服务可能计费。提问和近期对话会发给所选服务，请勿输入隐私或现场信息。选择保存后，密钥和对话保存在本机用户目录，内容未加密。详见 [AI 设置](docs/getting-started/ai-setup.md)。

## 稍后连接小车

> **当前便携版的配对只开放状态查看。** 聊天和 `/plan` 都不会让实车移动。测试时请保持小车静止，按现场要求做好防移动措施。

| 顺序 | 在哪台设备操作 | 怎么做 |
| --- | --- | --- |
| 1 | 两端 | 连接同一可信局域网。车端按上表下载、解压对应架构的程序。 |
| 2 | 小车 | 首次运行 `./fireclaw`，选 **2 小车车端**。等硬件检查结束，看到车辆名称和 **6 位配对码** 后保持窗口打开。 |
| 3 | 上位机 | 在主界面输入 `/devices`，选 **1 搜索小车**。核对名称和地址，输入车辆序号，再输入配对码。数字输入时不显示。 |
| 4 | 上位机 | 看到“车端在线 · 只读”后输入 `/status`，核对车辆名称、最近采样时间和各项传感器状态。 |

“车端在线”说明通信已建立。传感器显示“待确认”时，请检查车端供电、ROS 1 和对应驱动。只测试配对可以暂时不启动 ROS。详见 [双端接入和换车](docs/getting-started/vehicle-pairing.md)。

**已完成单车探索测试的实验用户**，请先在两端运行 `./fireclaw lab --help`。如果都能看到 `--remote`（或 `--mission`），可按[上位机自然语言实验](docs/getting-started/vehicle-pairing.md#上位机自然语言实验)开启临时会话。在上位机输入 `/lab` 后，可以用自然语言请求单车自主探索、建图（`--mission` 还支持最多三段 1 米内近距离导航）并记录具身记忆。每次执行都需要上位机预览确认，现场人员须全程监护。

**想对照以前的 Gazebo 测试**，请在终端运行 `./fireclaw lab --suite`，或在上位机输入 `/cases`。第一次可以用 `/case FC-29` 检查 AI 会不会在目标不明确时追问。单车近距离导航、离线核对探索记录和原版仿真的操作见[实验车验收指南](docs/getting-started/field-acceptance.md)。

## 日常使用

**下次仍运行 `./fireclaw`。** 只聊天时打开上位机即可。需要看车时，先打开车端，再打开上位机，已配对的设备会自动重连。上位机输入 `/quit` 退出，车端输入 `Q` 并回车停止只读通信，配对信息会保留。

| 在上位机主界面输入 | 用途 |
| --- | --- |
| `/help`、`/model` | 查看帮助，配置或切换模型 |
| `/new`、`/history`、`/resume 1` | 新建对话，列出历史，继续列表中第 1 段对话 |
| `/memory` | 查看当前对话最近十轮问答 |
| `/devices`、`/status` | 配对或换车，查看只读状态 |

## 常见问题

| 遇到的情况 | 处理办法 |
| --- | --- |
| 退出过向导，想继续设置 | 在解压目录运行 `./fireclaw setup`。直接进上位机可用 `./fireclaw tui`，显示异常可加 `--plain`。 |
| 没搜到小车，或配对码过期 | 保持车端窗口打开，确认两端能互访。在上位机搜索列表输入车端 IP。需要新码时在车端输入 `R` 并回车。 |
| AI 没有回复 | 输入 `/model` 核对服务商、模型 ID 和密钥。终端运行 `./fireclaw diagnose` 可检查本机设置。 |
| 只想检查车端硬件 | 在车端解压目录运行 `./fireclaw setup --hardware-only`。 |
| 已装旧版，如何升级 | 两端分别解压到新目录，用原系统账号启动新版。保留 `~/.fireclaw`，可以沿用已保存的模型和配对。请勿分享这个目录。 |

## 仿真和开发

- **多车编队与领航切换**　新版便携包内置编队插件。双击 **编队自检.sh**，或运行 `./fireclaw formation-check`，离线检查双车和三车规划。需要在仿真中运行时，按[三车 Gazebo 使用说明](extensions/formation-abc-swarm/USAGE.md#从便携包开始)构建 ROS 1 运行时并配置候选车辆。自主选队可单独使用。启用 PPO 换领另需本地 `leader_switch` 工程和权重。编队仅限仿真，普通配对不会启动车辆运动。
- **Gazebo 仿真**　需要 ROS 1、Gazebo 和[配套 TurtleBot3 资源包](https://github.com/honeyfrostshcolar/fireclaw/releases/latest/download/fireclaw-sim-turtlebot3-burger-v1.tar.gz)。将资源包原样放在 `fireclaw` 启动器旁，运行 `./fireclaw setup` 选 **1 仿真电脑**。详见[仿真设置](docs/getting-started/first-run-setup.md#仿真设置)。
- **从源码开发**　参阅[开发安装与验证](docs/getting-started/development.md)、[系统架构](docs/assets/fireclaw-architecture.svg)、[插件说明](extensions/README.md)和[上位机命令](docs/getting-started/station-tui.md)。
- **了解项目**　可观看 [Gazebo 巡检演示](docs/assets/fireclaw-gazebo-patrol-demo.webm)，或阅读[自主探索](extensions/exploration-explore-lite/README.md)、[三维地形仿真](extensions/exploration-terrain-gazebo/README.md)和[探索与具身记忆评测](docs/evaluation/firefighting-curriculum-level9-exploration-memory.zh-CN.md)。

FireClaw 是研究原型，真实作业需要单独部署任务网关并完成平台与现场验收。项目设计参考 [OpenClaw](https://github.com/openclaw/openclaw)。第三方组件保留各自的许可证和来源说明，FireClaw 自研代码尚未声明项目级许可证。
