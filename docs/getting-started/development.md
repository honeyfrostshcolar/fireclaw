# 从源码安装与验证 FireClaw

只想使用上位机或连接小车时，直接[下载 Linux 便携包](../../README.md#下载安装包)。下面的步骤适合需要修改源码、开发插件或执行测试的开发者。

## 建立隔离环境

使用 Git 和 Python 3.10 或以上版本。以下命令在 Linux 终端运行。

```bash
git clone https://github.com/honeyfrostshcolar/fireclaw.git
cd fireclaw
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[dev,perception]"
.venv/bin/fireclaw --help
```

`dev` 安装测试依赖，`perception` 启用图像处理依赖。ROS、Gazebo 及平台驱动需按[部署指南](../deployment/ros1-deployment-guide.md)另行准备。

## 验证上位机

以下命令使用一个临时用户目录，避免与日常的模型设置、聊天记录或设备配对混用。输入 `/help` 查看主界面用法，输入 `/quit` 退出。

```bash
export FIRECLAW_HOME="$(mktemp -d)"
.venv/bin/fireclaw diagnose
.venv/bin/fireclaw tui
.venv/bin/python -m pytest -q tests/test_onboarding.py tests/test_station_tui.py tests/test_mission_tui.py
```

在这个终端继续运行程序会使用同一个临时目录。执行 `unset FIRECLAW_HOME` 恢复默认路径。临时目录也可能包含配置和对话，请勿上传。

## 集成测试

部分测试需要本机回环端口、ROS Noetic、Catkin 及相应编译依赖。将[本版配套资源](https://github.com/honeyfrostshcolar/fireclaw/releases/download/v0.1.0-tui-preview.20261213/fireclaw-sim-turtlebot3-burger-v1.tar.gz)保存到仓库根目录，保持原文件名，使用下面的命令。应用会按内置的 SHA-256 校验资源，源码中正在开发的仿真场景和配套发布包可能处于不同版本。

```bash
export FIRECLAW_SIMULATION_BUNDLE="$PWD/fireclaw-sim-turtlebot3-burger-v1.tar.gz"
.venv/bin/python -m pytest -q
```

单独配置仿真见[首次设置](first-run-setup.md#仿真设置)。使用真机前应完成[硬件安全验收](../deployment/real-robot-hardware-safety-acceptance.md)。上位机普通对话、虚拟规划预览和已部署的任务网关分别运行，配对只授予查看状态的权限。

## 继续阅读

- [系统架构图](../assets/fireclaw-architecture.svg) · [OpenClaw 设计参考](../architecture/fireclaw-openclaw-alignment.zh-CN.md) · [插件、Skill、Tool 和 Runtime](../architecture/plugin-skill-tool-terminology.md)
- [插件 SDK](../architecture/plugin-sdk.zh-CN.md) · [导航调用链](../architecture/navigation-tool-flow.zh-CN.md) · [仿真与实机配置隔离](../deployment/simulation-real-config-separation.zh-CN.md)
- [Gazebo 调试](../deployment/ros1-gazebo-debugging-guide.md) · [双机器人仿真](../deployment/two-robot-gazebo.zh-CN.md) · [具身评测](../evaluation/embodied-evaluation.md)
- [打包、分发与校验](../release/distribution-contract.md) · [安全审计](../architecture/security-audit.md)
