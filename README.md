# FireClaw 0.1.0 · 局域网配对预览版

**首次连接不需要输入配置文件路径。** 请在小车和上位机两端都更新至本版。将带 `pairing` 的便携包分别完整解压到新目录。看到「上位机配对.sh」就表示选对了安装包。

| 设备 | 直接下载 |
| --- | --- |
| 64 位 ARM（aarch64，含 ARM64 麒麟上位机） | [ARM64 Linux 便携包，约 57 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-pairing-preview.20261213/fireclaw-0.1.0-pairing-linux-aarch64.tar.gz) |
| 64 位 Intel、AMD（x86_64） | [x86_64 Linux 便携包，约 66 MiB](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-pairing-preview.20261213/fireclaw-0.1.0-pairing-linux-x86_64.tar.gz) |

便携包包含 Python 和应用依赖，同一架构的两台设备可用同一个包。GitHub 的 Source code 供开发者查看源码。

## 第一次配对

1. 两台设备接入同一局域网。**在小车上**运行「车端自动接入.sh」，或在解压目录的终端运行 `./fireclaw setup` 选 **2**。先检查硬件，随后显示车辆名称、地址和 6 位配对码。请保持此窗口打开。
2. **在上位机上**运行「上位机配对.sh」，或运行 `./fireclaw setup` 选 **3**。核对小车窗口显示的名称，输入列表中的车辆序号并回车，再输入车端显示的配对码并回车。输入配对码时屏幕不会显示数字。
3. 配对成功后自动保存连接，在浏览器查看车辆和传感器状态。如果浏览器没有自动打开，请使用上位机终端显示的本地链接。**下次先在小车、再在上位机运行 `./fireclaw`**，即可自动重连。

车端窗口输入 Q 并回车可停止只读通信。上位机按 Ctrl+C 关闭状态页服务。

## 常见问题

- **仍在询问部署人员交付的文件路径**　这表示开的是旧版。请按回车取消，从新解压目录运行 `./fireclaw setup`。
- **没有发现车辆**　确认车端窗口仍打开，按回车重新搜索。也可以在输入序号处填小车显示的 IP 地址，再选择车辆。两端需要允许局域网 IPv4 互访，使用 UDP 37655 和 TCP 37656。请核对两台设备的系统时间。
- **配对码过期或更换上位机**　在车端按 R 并回车，再在上位机重新搜索。配对码 5 分钟内有效，最多发起 5 次交换，成功一次即失效。同一辆车只保留一个配对，换配成功会替换原上位机。请勿公开配对码或复制用户数据目录。
- **已连接但没有传感器数据**　没有 ROS 也能测试配对。要读传感器，车端需要先启动 ROS 1 和对应设备驱动。车端每轮检查后等待 15 秒重新采样，上位机每 10 秒刷新。

## 使用范围

此预览版仅在可信局域网内提供只读车辆状态，不能控制底盘或执行任务。已单独部署任务网关的场地仍可通过 `./fireclaw setup --mode station --profile /path/to/station.toml` 连接。

已在 x86_64 原生环境和 ARM64 QEMU 中测试终端配对及重连，并在 x86_64 上用 ROS 1 Noetic 合成消息核对传感器状态。尚未在实际麒麟桌面和实车局域网上验证。

[下载 SHA-256 校验文件](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-pairing-preview.20261213/SHA256SUMS)
