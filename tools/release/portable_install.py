"""Assemble an offline FireClaw bundle with a verified standalone CPython."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import unquote, urlsplit

from tools.release.distribution_check import _compute_file_sha256, inspect_wheel


_LAUNCHER = """#!/bin/sh
set -eu
fireclaw_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
export PATH="$fireclaw_dir:$PATH"
if [ "${1:-}" = formation-check ]; then
    exec "$fireclaw_dir/python/bin/python3" -I -B "$fireclaw_dir/extensions/formation-abc-swarm/tools/check_portable.py"
fi
if [ "$#" -eq 0 ]; then
    set -- onboard --resume
fi
exec "$fireclaw_dir/python/bin/python3" -I -B -m fireclaw_core "$@"
"""

_SHORTCUTS = {
    "开始使用.sh": "onboard --resume",
    "上位机主界面.sh": "tui",
    "设置向导.sh": "onboard",
    "AI助手.sh": "ai",
    "车端自动接入.sh": "setup --vehicle-link",
    "上位机配对.sh": "setup --mode station",
    "设备管理.sh": "devices",
    "系统诊断.sh": "diagnose",
    "编队自检.sh": "formation-check",
}

_ROLE_LAUNCHER = """#!/bin/sh
set -eu
cd -- "$(dirname -- "$0")"
if [ -t 0 ] && [ -t 1 ]; then
    if [ "${1:-}" = "--desktop" ]; then
        result=0
        ./fireclaw ROLE_ARGS || result=$?
        printf '按回车关闭窗口。'
        read -r answer || true
        exit "$result"
    fi
    exec ./fireclaw ROLE_ARGS
fi
if [ "${1:-}" != "--desktop" ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    script="$PWD/$(basename -- "$0")"
    for terminal in x-terminal-emulator mate-terminal konsole xfce4-terminal gnome-terminal; do
        command -v "$terminal" >/dev/null 2>&1 || continue
        case "$terminal" in
            gnome-terminal|mate-terminal) exec "$terminal" -- "$script" --desktop ;;
            xfce4-terminal) exec "$terminal" -x "$script" --desktop ;;
            *) exec "$terminal" -e "$script" --desktop ;;
        esac
    done
fi
echo "请在解压目录打开终端，运行 ./fireclaw ROLE_ARGS。" >&2
exit 2
"""

_QUICK_START = """FireClaw · 上位机对话版

请完整解压到新目录。Python 和应用依赖已在包内。先运行「开始使用.sh」。
若双击只显示文字，请在解压目录打开终端，输入 ./fireclaw 并回车。

上位机先到也能用
  首次选 3。第一步选择设置 AI 或跳过。只配对小车无需 API Key。
  设置 AI 时选择服务商、填写模型 ID、隐藏输入 API Key，确认后测试。
  请求可能计费。仅在个人账号上选择保存，密钥保存在本机，未加密。
  第二步小车还没装就选 2，直接进入主界面。选 0 退出也会记住上位机身份。
  以后再运行 ./fireclaw，直接回到上位机。也可用「上位机主界面.sh」。

上位机主界面
  直接输入问题，回车发送。最近的对话会发送给所选服务，请勿输入隐私或现场信息。
  /help 查看用法，/model 设置或更换模型，/devices 连接小车，/status 查看状态。
  /plan 去地图坐标 (2, 1) 搜索受困人员   只预览虚拟任务，可能多次请求模型。
  /new 新建对话，/history 列出对话，/resume 1 继续列表中第一个对话。
  /quit 退出。保存过的模型会恢复本机对话，临时模型退出后不保留对话。

小车准备好以后
  两端接入同一可信局域网。让小车保持静止。车端首次选 2，等待硬件检查。
  保持车端窗口打开，核对车辆名称和地址，在上位机选车辆序号、输入配对码。
  6 位码输入时不显示，5 分钟内有效，最多尝试 5 次。车端输入 R 并回车换码。
  上位机按回车重搜，也可在车辆列表输入车端 IP。输入 Q 取消搜索。
  看到「车端在线」说明连接成功。读取传感器另需车端 ROS 1 与已启动的驱动。
  上位机输入 /quit 退出，车端输入 Q 并回车停止通信，保留配对。
  下次先在车端再在上位机运行 ./fireclaw，自动重连。

单独设置
  ./fireclaw setup       重新打开设置向导，原有模型可保留
  ./fireclaw setup --wizard-real      6 步引导生成实车配置（标准目录 ~/fireclaw/）
  ./fireclaw tui         直接进入主界面，显示异常可用 ./fireclaw tui --plain
  ./fireclaw station     单独打开已配对的车端网页，Ctrl+C 关闭网页服务
  ./fireclaw ai          配置 AI、问答或虚拟车规划预览
  ./fireclaw devices     设备管理、换车或忘记本机当前配对
  ./fireclaw diagnose    系统诊断
  ./fireclaw setup --hardware-only    仅检查车端硬件
  ./fireclaw setup --generate-real    按在线 ROS 1 自动生成实机配置草稿（默认 dry_run）
  ./fireclaw formation-check    离线检查双车、三车规划和领航切换工具

实机核心文件统一目录（~/fireclaw/，与隐藏配置 ~/.fireclaw/ 分开）
  ~/fireclaw/launch/robot_base.launch   小车纯硬件底层启动文件（向导第 2 步可自动生成）
  ~/fireclaw/maps/<场地名>.yaml + .pgm  场地地图（已有地图、自主探索保存的地图统一放这里；暂无可先跳过）
仿真电脑选 1，Gazebo 环境和标准仿真资源包需另备。
编队仿真请先运行「编队自检.sh」。用法见 extensions/formation-abc-swarm/USAGE.md。
ROS 1、Gazebo 和可选的 PPO 训练工程及模型权重需另备。
AI 不读取车端状态，不控制车辆。配对只开放只读查看，未授权实车动作。
请勿分享配对码、密钥或 ~/.fireclaw 数据目录。
"""


def _install_simulation_sources(bundle: Path) -> dict[str, str]:
    """Export only the selected committed files, never a developer's ROS workspace."""
    root = Path(__file__).resolve().parents[2]
    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, text=True,
    ).strip()
    catalog = "src/fireclaw_core/resources/simulation_bundles/turtlebot3-burger-v1.json"
    resources = json.loads(subprocess.check_output(["git", "show", f"{revision}:{catalog}"], cwd=root))
    plugin = "extensions/formation-abc-swarm"
    paths = [
        *resources["include_paths"], plugin,
        "extensions/ros1-hardware-safety",
        "extensions/exploration-explore-lite",
        "fireclaw.sim.example.toml", "fireclaw.sim.robot3.example.toml",
        "fireclaw.real.example.toml",
        "examples/robot_profiles/gazebo_turtlebot3*.toml",
        "examples/ros1_configs/gazebo_turtlebot3*_move_base.yaml",
        "examples/ros1_configs/fireclaw_robot.yaml",
        "tools/simulation/prepare_two_robot_config.py", "tools/simulation/curriculum_fixtures.py",
    ]
    # The build host may have private TOML files, logs, model weights or Catkin
    # products next to the examples. Read the exact Git tree, not a recursive glob.
    export = bundle.parent / "simulation-sources.tar"
    subprocess.run(["git", "archive", "--format=tar", "-o", str(export), revision, "--", *paths],
                   check=True, cwd=root)
    with tarfile.open(export) as archive:
        for member in archive:
            path = Path(member.name)
            if member.isdir() or "tests" in path.parts:
                continue
            if (not member.isfile() or path.is_absolute() or ".." in path.parts
                    or path.suffix in {".pt", ".pth", ".pyc", ".log", ".bag"}
                    or {"build", "devel", "install", "logs", "results"}.intersection(path.parts)):
                raise ValueError(f"Unexpected portable source: {member.name}")
            target = bundle / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
    manifest = json.loads((bundle / plugin / "fireclaw.plugin.json").read_text(encoding="utf-8"))
    return {"source_commit": revision, "formation_plugin_version": manifest["version"]}


def build_portable_bundle(
    *,
    wheel: Path,
    python_archive: Path,
    python_sha256: str,
    wheelhouse: Path,
    output_dir: Path,
    python_runner: str | None = None,
) -> tuple[Path, str]:
    if sys.platform != "linux":
        raise ValueError("Build on a Linux host with the target Python or a Python runner.")
    inspection = inspect_wheel(wheel)
    if not inspection.valid:
        raise ValueError("Core wheel failed inspection: " + "; ".join(inspection.errors))
    if _compute_file_sha256(python_archive) != python_sha256.lower():
        raise ValueError("Standalone Python SHA-256 does not match the expected release digest.")
    if not wheelhouse.is_dir():
        raise ValueError("Dependency wheelhouse does not exist.")

    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".portable-build-", dir=output_dir) as tmp:
        stage = Path(tmp)
        bundle = stage / "bundle"
        bundle.mkdir()
        # This is the release archive admitted by its expected digest above.
        subprocess.run(
            [
                "tar", "-xzf", str(python_archive.resolve()), "-C", str(bundle),
                "--no-same-owner", "--no-same-permissions",
            ],
            check=True,
        )
        python = bundle / "python" / "bin" / "python3"
        python_command = [str(python), "-I", "-B"]
        if python_runner is not None:
            python_command.insert(0, python_runner)
        system, architecture, version = subprocess.check_output(
            python_command + [
                "-c",
                "import platform; print(platform.system(), platform.machine(), platform.python_version())",
            ],
            text=True,
        ).split()
        if system != "Linux" or architecture not in {"x86_64", "aarch64"}:
            raise ValueError("The target Python must run on Linux x86_64 or aarch64.")
        name = f"fireclaw-{inspection.version}-tui-linux-{architecture}"
        artifact = output_dir / f"{name}.tar.gz"
        report = stage / "pip-report.json"
        pip = python_command + [
            "-m", "pip", "--isolated",
            "--disable-pip-version-check", "--no-cache-dir",
        ]
        subprocess.run(
            pip + [
                "install", "--no-index", "--only-binary=:all:",
                "--find-links", str(wheelhouse.resolve()), "--no-compile",
                "--report", str(report), f"{wheel.resolve()}[perception]",
            ],
            check=True,
        )
        subprocess.run(pip + ["check"], check=True)
        # Noetic may require a different interpreter. Provide the same pure
        # Python wheel without exposing the launcher's native 3.12 dependencies.
        (bundle / "ros-support").mkdir()
        shutil.copyfile(wheel, bundle / "ros-support" / wheel.name)
        # The launcher uses -m so it also works after the bundle is relocated.
        (python.parent / "fireclaw").unlink()
        launcher = bundle / "fireclaw"
        launcher.write_text(_LAUNCHER, encoding="utf-8")
        launcher.chmod(0o755)
        for name_cn, args in _SHORTCUTS.items():
            role_launcher = bundle / name_cn
            role_launcher.write_text(_ROLE_LAUNCHER.replace("ROLE_ARGS", args), encoding="utf-8")
            role_launcher.chmod(0o755)
        (bundle / "开始使用.txt").write_text(_QUICK_START, encoding="utf-8")
        packages = []
        for entry in json.loads(report.read_text(encoding="utf-8"))["install"]:
            download = entry["download_info"]
            packages.append({
                "name": entry["metadata"]["name"],
                "version": entry["metadata"]["version"],
                "filename": Path(unquote(urlsplit(download["url"]).path)).name,
                "sha256": download["archive_info"]["hashes"]["sha256"],
            })
        manifest = {
            **_install_simulation_sources(bundle),
            "schema_version": 1,
            "target": f"linux-{architecture}",
            "fireclaw_version": inspection.version,
            "python_version": version,
            "python_archive_sha256": python_sha256.lower(),
            "packages": sorted(packages, key=lambda package: package["name"].lower()),
        }
        (bundle / "installation.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        # Exercise the shipped entry point from a different directory.
        if python_runner is None:
            entrypoint = [str(launcher)]
        else:
            entrypoint = python_command + ["-m", "fireclaw_core"]
        subprocess.run(entrypoint + ["help", "setup"], cwd=stage, check=True)
        check = bundle / "extensions/formation-abc-swarm/tools/check_portable.py"
        subprocess.run(python_command + [str(check)], cwd=stage, check=True)
        candidate = stage / artifact.name
        with tarfile.open(candidate, "w:gz", compresslevel=6) as archive:
            archive.add(bundle, arcname=name)
        candidate.replace(artifact)
    return artifact, _compute_file_sha256(artifact)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--python-archive", type=Path, required=True)
    parser.add_argument("--python-sha256", required=True)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--python-runner",
        help="Optional emulator executable for the target Python, for example qemu-aarch64-static.",
    )
    try:
        artifact, sha256 = build_portable_bundle(**vars(parser.parse_args()))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Portable bundle build failed: {exc}\n")
    print(f"{sha256}  {artifact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
