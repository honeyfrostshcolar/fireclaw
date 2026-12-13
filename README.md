# FireClaw 0.1.0 · 分步引导预览版

**请下载文件名带 `onboard` 的便携包。** 这个版本已内置 AI 向导、上位机配对、车端硬件检查、设备管理和系统诊断。可以先在一台电脑上使用，不必等到小车和上位机同时到位。

| 在哪台设备上安装 | 直接下载 |
| --- | --- |
| 64 位 ARM，包括 ARM64 麒麟上位机、ARM64 车端 | [ARM64 Linux 便携包，约 57 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-onboard-preview.20261213/fireclaw-0.1.0-onboard-linux-aarch64.tar.gz) |
| 64 位 Intel 或 AMD 电脑 | [x86_64 Linux 便携包，约 66 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-onboard-preview.20261213/fireclaw-0.1.0-onboard-linux-x86_64.tar.gz) |

两端都是 ARM64 时可以用同一个包。各自解压到新目录，保留旧目录和用户数据。无需单独安装 Python，不用下载 GitHub 的 `Source code`。可选下载 [SHA256SUMS](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-onboard-preview.20261213/SHA256SUMS)。

## 从这里开始

打开 **开始使用.sh**，或在解压目录的终端运行 `./fireclaw`。首次选择这台设备的用途。旧版已配对的设备会优先重连，运行 `./fireclaw setup` 可随时进入向导。

### 上位机先装，选 3

1. **配置 AI**　选 1 进入模型向导，或选 2 跳过。按实际提供密钥的平台选择服务，输入模型 ID 和 API Key，确认后测试。密钥输入时不显示，默认不保存。选择保存时请使用个人账号，本机文件未加密。调用模型可能计费。
2. **连接小车**　小车还没装就选 2 稍后配对。小车已显示配对码就选 1 搜索，核对名称，输入车辆序号，再输入 6 位配对码。
3. **查看结果**　尚未配对时可选 2 体验 AI，或输入 0 退出。之后再运行 `./fireclaw`，选 1 即可接入小车。配对成功会打开只读状态页。

### 小车就绪，选 2

1. 让小车保持静止，两端接入同一可信局域网。车端先检查硬件，再开启只读通信，无需填写模型密钥。
2. 保持车端窗口打开，在上位机完成配对。6 位码有效 5 分钟，最多尝试 5 次。车端输入 `R` 并回车可换码，切勿分享配对码。
3. 在上位机核对「车端在线」和传感器是否「已接入」。配对无需 ROS，传感器数据需要车端 ROS 1 与已运行的驱动。下次先在小车、再在上位机运行 `./fireclaw`。

### 日常使用

- **AI助手.sh** 或 `./fireclaw ai` 用于问答、虚拟车任务规划预览及更换模型。
- **设备管理.sh** 或 `./fireclaw devices` 用于重连、换车、忘记本机当前配对。
- **系统诊断.sh** 或 `./fireclaw diagnose` 查看本机环境、配置和网络条件。
- 仿真电脑选 1，需另备匹配的 Gazebo 环境和仿真资源。

**使用范围**　AI 只接收你向模型提交的测试内容和虚拟规划上下文，不读取配对车辆状态。车端连接仅允许查看，不能控制实车。安装包已在 x86_64 原生和 ARM64 QEMU 上使用本机模拟模型与回环通信测试，尚未验证现场麒麟系统、真实模型账号及实车跨设备网络。

[分步接入及故障排查](https://github.com/honeyfrostshcolar/fireclaw/blob/v0.1.0-onboard-preview.20261213/docs/getting-started/vehicle-pairing.md) · [AI 配置指南](https://github.com/honeyfrostshcolar/fireclaw/blob/v0.1.0-onboard-preview.20261213/docs/getting-started/ai-setup.md)
