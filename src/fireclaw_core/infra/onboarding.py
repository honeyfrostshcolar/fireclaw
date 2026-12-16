"""Role-first onboarding and re-entry for the portable FireClaw launcher."""
from __future__ import annotations

import argparse
from getpass import GetPassWarning
from ipaddress import IPv4Address
import json
from pathlib import Path
import platform
import re
import sys

from fireclaw_core.infra import ai_setup
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.infra.station_setup import forget_observer, station_record
from fireclaw_core.infra.user_setup import (
    _atomic_replace_json, _private_child_directory, _safe_child,
)


def choose(prompt: str, options: str, default: str = "") -> str:
    while True:
        answer = input(prompt).strip().lower() or default
        if answer == "q":
            return "0"
        if len(answer) == 1 and answer in options:
            return answer
        print("请输入上面列出的选项，或输入 0 退出。")


def _label(record: dict) -> str:
    if not record.get("observer"):
        return "已部署的任务网关"
    fingerprint = Path(record["profile_path"]).parent.name
    if re.fullmatch("[a-f0-9]{64}", fingerprint):
        return "FireClaw-" + fingerprint[:10].upper()
    return "已保存只读配对"


def remember_role(root: Path, role: str, *, local_only: bool) -> None:
    folder = _private_child_directory(root, "onboarding")
    _atomic_replace_json(_safe_child(folder, "role.json"), {
        "version": 1, "role": role, "local_only": local_only,
    })


class Onboarding:
    def __init__(self, args: argparse.Namespace):
        self.root = resolve_fireclaw_runtime_root(configured=args.runtime_root)
        self.local = getattr(args, "local_only", False)
        self.no_browser = getattr(args, "no_browser", False)
        self.session: ai_setup.Settings | None = None
        self.connection = self.root / "station" / "connection.json"
        self.role_path = _safe_child(_safe_child(self.root, "onboarding"), "role.json")

    def saved_role(self) -> str | None:
        role = None
        if self.role_path.is_file():
            record = json.loads(self.role_path.read_text("utf-8"))
            if (not isinstance(record, dict) or record.get("version") != 1
                    or record.get("role") not in ("vehicle", "station")
                    or type(record.get("local_only")) is not bool):
                raise ValueError("Invalid device role")
            role = record["role"]
            self.local = self.local or record["local_only"]
        return role

    def resume(self) -> int:
        try:
            role = self.saved_role()
        except ValueError:
            print("上次的使用方式无法识别，请重新选择。")
            return self.welcome()
        if role == "station" or (role is None and self.connection.is_file()):
            return self.station_home()
        if (self.root / "vehicle-link" / "identity.json").is_file():
            return self.vehicle()
        if role is None and self.saved_ai():
            return self.station_home()
        return self.welcome()

    def welcome(self) -> int:
        print("\n欢迎使用 FireClaw\n\n先选择这台电脑的用途。两台设备可以分开安装。")
        print("  1. 仿真电脑　体验 Gazebo（需要另备仿真资源）")
        print("  2. 小车车端　实车引导配置（底盘/雷达/地图/AI） → 开启只读配对")
        print("  3. 上位机　　设置 AI → 配对小车 → 进入主界面（前两步可跳过）")
        print("\n单独设置　4. AI 模型　5. 设备管理　6. 系统诊断　0. 退出")
        if self.connection.is_file():
            print("本机已有连接。日常使用直接运行 ./fireclaw 即可重连。")
        action = choose("请选择这台设备的用途  ", "123456adh0")
        if action == "0":
            return 0
        return {"1": self.simulation, "2": self.vehicle, "3": self.station,
                "4": self.ai, "5": self.devices, "6": self.diagnose,
                "a": self.ai, "d": self.devices, "h": self.diagnose}[action]()

    def command(self, *args: str) -> int:
        from fireclaw_core.mission.mission_cli import main
        argv = [*args, "--runtime-root", str(self.root)]
        if self.no_browser and args[0] in {"setup", "station"}:
            argv.append("--no-browser")
        if self.local and "--vehicle-link" in args:
            argv.append("--local-only")
        return main(argv)

    def vehicle(self) -> int:
        print("\n小车车端　引导完成实车与 AI 配置并执行预检后开启只读通信（安全默认 dry_run = true）。")
        if self.local:
            print("本机测试模式，仅允许本机配对。")
        return self.command("setup", "--vehicle-link")

    def simulation(self) -> int:
        print("\n仿真 1/2　准备 Gazebo 环境和匹配的 fireclaw-sim-*.tar.gz。")
        print("便携包不含仿真资源。也可以选择 AI，用虚拟车预览计划，无需 Gazebo。")
        action = choose("1. 已准备好，启动仿真向导　2. 先试 AI　0. 退出  ", "120")
        if action == "1":
            print("仿真 2/2　校验资源，准备并启动仿真环境。")
            return self.command("setup", "--mode", "simulation")
        return self.ai() if action == "2" else 0

    def saved_ai(self) -> ai_setup.Settings | None:
        if not (self.root / "ai-preview" / "credentials.json").is_file():
            return None
        return ai_setup.saved_settings(ai_setup.credentials(self.root))

    def ai(self) -> int:
        self.session = ai_setup.model_menu(ai_setup.credentials(self.root), self.saved_ai())
        return self.station_home() if self.session else 0

    def ai_status(self) -> str:
        saved = self.saved_ai()
        if self.session and self.session != saved:
            return "本次可用，退出后不保留新设置"
        return f"已保存 {saved.model}（未检查在线状态）" if saved else "未设置，可稍后添加"

    def station(self) -> int:
        print("\n上位机 1/3　设置 AI（可选）")
        self.session = self.saved_ai()
        if self.session:
            print(f"已有模型 {self.session.model}。保留设置不会请求模型服务。")
            prompt = "1. 保留并继续　2. 更换模型　0. 退出 [1]  "
            configure = "2"
        else:
            print("准备好模型名称和 API Key 就可以设置。仅查看车辆状态可跳过。")
            prompt = "1. 现在设置 AI　2. 稍后设置　0. 退出 [1]  "
            configure = "1"
        choice = choose(prompt, "120", "1")
        if choice == "0":
            return 0
        if choice == configure:
            self.session = ai_setup.run(ai_setup.credentials(self.root), setup_only=True) or self.session
        remember_role(self.root, "station", local_only=self.local)
        print("\n上位机 2/3　连接小车（可选）")
        if self.connection.is_file():
            print("已保存车辆连接。进入主界面后可输入 /devices 换车。")
        else:
            print("车端屏幕已显示配对码时，可以搜索小车。没有小车也能使用 AI。")
            action = choose("1. 现在搜索　2. 稍后配对，进入主界面　0. 退出 [2]  ", "120", "2")
            if action == "0":
                print("已记住上位机身份。下次运行 ./fireclaw 直接进入主界面。")
                return 0
            if action == "1":
                self.pair(open_console=False)
        print("\n上位机 3/3　进入主界面。以后运行 ./fireclaw 可继续。")
        return self.station_home()

    def station_home(self, *, plain: bool = False) -> int:
        from fireclaw_core.mission.tui.station import run_station
        return run_station(self, plain=plain)

    def pair(self, *, open_console: bool = True) -> bool:
        from fireclaw_core.infra.pairing_setup import pair_station
        from fireclaw_core.infra.observer_console import serve_observer

        if self.connection.is_file():
            existing = station_record(self.root)
            if not existing.get("observer"):
                print("当前使用已部署的任务网关，请联系部署人员保留或变更该配置。")
                return False
            print("配对成功后本机将改连新车。原车的访问授权需在原车上另行管理。")
        print("核对车辆名称和地址，再输入车辆序号、6 位配对码。Q 可取消搜索。")
        station = pair_station(self.root, input_fn=input, out=sys.stdout, local_only=self.local)
        if station is None:
            print("已取消配对，原有连接未改变。")
            return False
        remember_role(self.root, "station", local_only=self.local)
        print(f"\n已连接 {station.robot.robot_id}（只读）")
        if not open_console:
            return True
        print(f"AI　{self.ai_status()}。另开终端运行 ./fireclaw ai 即可使用。")
        print("下一次先在车端再在上位机运行 ./fireclaw。传感器待确认时请检查 ROS 1 和驱动。")
        return serve_observer(station, port=8766, browser=not self.no_browser) == 0

    def open_station(self) -> int:
        if self.local:
            record = station_record(self.root)
            if not record.get("observer"):
                print("本机测试模式不连接已部署的任务网关。")
                return 2
            profile = json.loads(Path(record["profile_path"]).read_text("utf-8"))
            if not IPv4Address(profile["address"]).is_loopback:
                print("本机测试模式不连接其他电脑。")
                return 2
        return self.command("station")

    def devices(self, *, in_tui: bool = False) -> int:
        print("\n设备管理　·　上位机")
        back = "返回主界面" if in_tui else "退出"
        if not self.connection.is_file():
            print("未保存车辆。请在车端保持配对窗口打开。")
            if choose(f"1. 搜索小车　0. {back}  ", "10") == "1":
                self.pair(open_console=not in_tui)
            return 0
        record = station_record(self.root)
        print(f"本机保存的连接　{_label(record)}（未检查在线状态）")
        if not record.get("observer"):
            print("已部署的任务网关不在此处修改。")
            return 0
        action = choose(f"1. 重新连接　2. 换车或重新配对　3. 忘记本机配对　0. {back}  ", "1230")
        if action == "1":
            return 0 if in_tui else self.open_station()
        if action == "2":
            self.pair(open_console=not in_tui)
        elif action == "3":
            print("请先关闭已打开的状态页服务。此操作仅移除本机当前连接，车端仍保留原授权。")
            if input("确认忘记请输入 YES，回车取消  ").strip() == "YES":
                forget_observer(self.root, record["profile_sha256"])
                print("已忘记本机配对。再次配对时在车端输入 R 换码。")
        return 0

    def diagnose(self) -> int:
        from fireclaw_core.infra.vehicle_link import local_interfaces
        print("\n系统诊断　·　仅检查本机，不请求模型或扫描小车")
        print(f"系统　{platform.system()} {platform.machine()}　Python {platform.python_version()}")
        try:
            print("AI　" + self.ai_status())
        except (OSError, ValueError, TypeError):
            print("AI　设置无法读取。请检查本机用户目录。")
        try:
            print("车辆　" + (_label(station_record(self.root)) + "（未检查在线状态）"
                           if self.connection.is_file() else "未配对"))
        except (OSError, ValueError):
            print("车辆　连接记录无法核验。请检查本机用户目录。")
        try:
            connected = any(not iface.ip.is_loopback for iface in local_interfaces())
            print("网络　" + ("检测到局域网地址，仍需实际配对确认互访。" if connected
                            else "未检测到局域网地址。请连接小车所在的局域网。"))
        except OSError:
            print("网络　无法检查网卡，请确认本机权限。")
        print("车端检查硬件请运行 ./fireclaw setup --hardware-only。重新设置请运行 ./fireclaw setup。")
        return 0


def handle_onboarding(args: argparse.Namespace) -> int:
    try:
        guide = Onboarding(args)
        if args.command_name == "diagnose":
            return guide.diagnose()
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("请在交互式终端运行 ./fireclaw。")
            return 2
        if args.command_name in {"tui", "devices"}:
            guide.saved_role()  # Preserve loopback-only installations on explicit entry.
        if args.command_name == "tui":
            return guide.station_home(plain=args.plain)
        if args.command_name == "devices":
            return guide.devices()
        return guide.resume() if getattr(args, "resume", False) else guide.welcome()
    except (KeyboardInterrupt, EOFError):
        print("\n已退出向导。下次可用 ./fireclaw setup 继续。")
        return 0
    except GetPassWarning:
        print("无法隐藏密钥，请在交互式终端中重试。")
        return 2
    except (ValueError, OSError, TypeError, KeyError):
        print("设置未完成。请检查本机目录、网络和两端时钟，运行 ./fireclaw diagnose 查看状态。")
        return 2
