# FireClaw 发布产物与分发契约 (Distribution Contract)

## 主分支发布流程

每次推送 `master` 都会触发 [Linux 便携包发布](../../.github/workflows/portable.yml)。两个架构分别使用同一个提交、按 SHA-256 固定的 CPython 和依赖 wheel。通过分发校验、解压启动、编队自检和只读硬件检查后，再一起发布两个安装包、配套仿真资源包和 `SHA256SUMS`。任一架构失败时保留上次成功的下载入口。旧提交延迟完成时不应覆盖最新下载入口。

发布人员应核对 GitHub Actions 已成功完成，在对应提交运行 `bash tools/release/sync_portable.sh`。脚本从该提交的 `portable-<提交前12位>` 标签取回附件，验证 SHA-256、安装包架构和完整提交号，再将两个压缩包同步至项目根目录的 `最新安装包/`。原始附件留在 `results/portable-install/`。核对 [GitHub 最新版](https://github.com/honeyfrostshcolar/fireclaw/releases/latest) 指向本次提交后才算发布完成。用户原先解压的目录和本机配置保持不变。

## 1. 架构拓扑与发布边界

FireClaw 按使用场景提供以下交付产物。

| 产物名称 | 格式 | 职责范围 | 体积预算 |
|---|---|---|---|
| **Core Wheel** (`fireclaw-*.whl`) | 标准 Python wheel | `fireclaw_core` 与 SDK Python 模块、Web Console 静态资源（HTML/CSS/JS）、Package-owned setup 模板、Simulation catalog 元数据、CLI 入口点 | ≤ 4 MiB；实际大小以当次 Release Check 输出为准 |
| **Simulation Bundle** (`fireclaw-sim-*.tar.gz`) | 确定性 gzip tarball | ROS1 导航与 TurtleBot3 仿真运行源码、Plugin manifest、Launch/Map/World 配置与 upstream provenance | ≤ 16 MiB 压缩 / ≤ 64 MiB 解压；实际大小以当次 Release Check 输出为准 |
| **Portable Bundle** (`fireclaw-<version>-tui-linux-<arch>.tar.gz`) | gzip tarball | Core Wheel、独立 Python、目标平台依赖、启动器、编队插件、仿真源码和示例。解压后运行 `./fireclaw`，编队自检用 `./fireclaw formation-check` | 随 Python 及依赖版本变化 |

---

## 2. 必需与禁入规范 (Required & Forbidden Rules)

### Core Wheel 必需项:
- `fireclaw_core/__init__.py`
- `fireclaw_core/__main__.py` (CLI 入口)
- `fireclaw_core/web_console/index.html`
- `fireclaw_core/web_console/style.css`
- `fireclaw_core/web_console/app.js`
- `fireclaw_core/resources/setup_templates/gazebo_turtlebot3.toml`
- `fireclaw_core/resources/simulation_bundles/turtlebot3-burger-v1.json`
- `console_scripts` 声明 `fireclaw = fireclaw_core.__main__:main`

### Core Wheel 禁入项:
- 任何 ROS 编译产物 (`build/`, `devel/`, `install/`)
- 运行时日志与测试输出 (`logs/`, `results/`, `*.jsonl`)
- 真实机器人运行时数据 (`data/robots/`)
- 参考与开发子目录 (`openclaw/`, `.git/`, `.codegraph/`, `.superpowers/`)
- 二进制与字节码缓存 (`*.pyc`, `*.so`, `*.o`, `*.a`)
- 凭据、私钥或 Token (`credentials`, `secret.token`)

### Simulation Bundle 完整性门禁:

- bundle ID、版本、文件名必须与 wheel 内置 catalog 一致；CLI 不接受工作树中的另一份 catalog 作为发布依据。
- archive 文件集合必须与 `manifest.json` 双向完全一致；额外文件、缺失文件、重复成员、链接、设备文件和不安全路径均失败。
- 每个文件必须同时匹配 SHA-256、字节数和规范化权限（`0o644` / `0o755`）。
- catalog 声明的 required paths、上游 commit、license 标识及 provenance/license 证据文件必须全部存在。
- 压缩、解压体积以及成员数量在读取内容前执行上限检查，避免将异常归档当作普通发布产物处理。
- 安装 smoke 必须从无 `PYTHONPATH` 的临时 venv 导入 wheel，读取 package resources，并对真实 companion
  bundle 执行完整校验/物化、可续接 workspace receipt、稳定 Profile 生成以及 simulation-only
  `start → open` 编排。Catkin、daemon 与浏览器只在 typed boundary 使用 test double，因此门禁本身不会
  启动 ROS、Gazebo 或真实机器人。
- `--skip-smoke` 只用于诊断；缺少 bundle 或 smoke 时，最终 verdict 必须失败，不能显示 `ALL PASSED`。

---

## 3. 校验与验证命令

```bash
set -euo pipefail
shopt -s nullglob

# 0. 显式选择 Python；必须为 3.10 或更新版本
PYTHON_BIN="${PYTHON_BIN:-python3}"
"$PYTHON_BIN" -c 'import sys; assert sys.version_info >= (3, 10), sys.version'

# 1. 在独立临时目录中构建 Wheel 与 Simulation Bundle
ARTIFACT_DIR="$(mktemp -d -t fireclaw-release.XXXXXX)"
"$PYTHON_BIN" -m pip wheel . --no-deps --no-build-isolation --wheel-dir "$ARTIFACT_DIR"
"$PYTHON_BIN" -m tools.release.simulation_bundle --repo-root . --output-dir "$ARTIFACT_DIR"

# 2. 运行完整 Release Check 与隔离安装 Smoke 验证
WHEEL_PATH=("$ARTIFACT_DIR"/fireclaw-*.whl)
BUNDLE_PATH=("$ARTIFACT_DIR"/fireclaw-sim-*.tar.gz)
test "${#WHEEL_PATH[@]}" -eq 1
test "${#BUNDLE_PATH[@]}" -eq 1
"$PYTHON_BIN" -m tools.release.distribution_check \
  --repo-root . \
  --wheel "${WHEEL_PATH[0]}" \
  --simulation-bundle "${BUNDLE_PATH[0]}"

# 3. 记录 Release Check 输出与 SHA-256 后，再清理这个明确的临时目录
rm -r -- "$ARTIFACT_DIR"
```

上述两个 release tool 会从 `--repo-root/src` 引导仓库源码，因此可由未安装 `fireclaw` 的干净 Python venv 运行；这不替代 wheel 的隔离安装 smoke。

## 制作离线便携包

在干净的 Git 检出目录构建。编队插件和仿真源码从当前提交导出，Core Wheel 也应由同一提交构建。准备对应架构的 [Python Build Standalone install_only 发布包](https://github.com/astral-sh/python-build-standalone/releases)及官方 SHA-256。选用 CPython 3.12，在同架构、同 Python 版本的环境中准备依赖。

```bash
python -m pip download --only-binary=:all: --no-deps --require-hashes --dest /path/to/wheelhouse -r tools/release/portable-requirements.txt
python -m tools.release.portable_install \
  --wheel /path/to/fireclaw-0.1.0-py3-none-any.whl \
  --python-archive /path/to/cpython-install_only.tar.gz \
  --python-sha256 '<官方 SHA-256>' \
  --wheelhouse /path/to/wheelhouse \
  --output-dir results/portable-install
```

构建器在临时目录中核验 Core Wheel 和 Python 发布包，从本地 wheelhouse 安装并运行入口检查。包内的 `installation.json` 记录应用、Python、依赖版本与校验值。发布前在目标设备上解压运行，由现场配置分别验证上位机连接和车端 ROS 驱动、Profile 与服务启动。仿真所需的 Simulation Bundle 按其原有方式单独交付。

在 x86_64 Linux 上制作 aarch64 包时，可为构建器加上 `--python-runner /path/to/qemu-aarch64-static`，并用 `QEMU_LD_PREFIX` 指向 aarch64 的系统库目录。wheelhouse 使用 aarch64 的依赖包。构建器运行目标 Python 来确定架构并验证安装。发行包内置 ARM64 Python，在目标设备上原生运行。
