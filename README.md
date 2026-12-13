# FireClaw 0.1.0 车端自动接入测试版

请按设备架构下载下表中的 **Linux 便携包**。同一种架构的上位机和车端可以使用同一个文件。包内含 Python 3.12 和应用依赖，完整解压即可使用。

| 设备架构 | 下载 |
| --- | --- |
| 64 位 ARM（aarch64） | [ARM64 便携包，约 52 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-vehicle-preview.20261213/fireclaw-0.1.0-linux-aarch64.tar.gz) |
| 64 位 Intel 或 AMD（x86_64） | [x86_64 便携包，约 61 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-vehicle-preview.20261213/fireclaw-0.1.0-linux-x86_64.tar.gz) |

### 车端
1. 在小车上完整解压对应的安装包。等待原有车载系统和传感器驱动启动。
2. 运行 **车端自动接入.sh**，或在解压后的文件夹里打开终端，运行 `./fireclaw` 选 **2**。
3. 查看「已接入」和「待确认」。重新打开会再次检查，无需手填话题名或上传报告。

车端自动接入需要已有 ROS 1 和设备驱动。检查只读，不启动车轮、导航、自主探索或车端网关。

### 上位机
完整解压后，在目录中运行 `./fireclaw setup` 选 **3**。连接需要已经部署且可访问的车端 HTTPS 网关，以及部署人员交付的上位机配置、可信证书和令牌。

### 验证范围
本版经过 x86_64 原生运行、ARM64 QEMU 和 ROS 1 Noetic 合成数据测试。实际麒麟系统及实车驱动仍待验证。Gazebo 仿真资源单独交付。GitHub 自动生成的 Source code 压缩包供开发者查看源码。

[下载 SHA-256 校验文件](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-vehicle-preview.20261213/SHA256SUMS)

## 源码范围

本标签包含对应便携包的 FireClaw 核心与 SDK 源码、构建元数据和上位机配置示例。独立的硬件驱动、ROS 插件和仿真资源需按现场条件部署。
