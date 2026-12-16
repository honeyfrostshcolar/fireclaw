"""Explicit lab conversation. No chat history, model-authored commands or free-form ROS RPC."""
from __future__ import annotations

from contextlib import suppress
from http.client import HTTPSConnection, HTTPException
import json
import re
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit

from fireclaw_core.infra import ai_setup, station_setup

from fireclaw_core.mission import lab_contract, lab_mission
from fireclaw_core.provider.provider import ProviderError

_PHASES = {
    "checking": "正在检查车端激光、里程计和底盘",
    "mapping": "正在启动建图和导航",
    "planning": "车端 Agent 正在核对设备并规划任务",
    "exploring": "已授权自主探索，等待车端反馈",
    "navigating": "正在执行导航",
    "checkpoint": "已到达并确认停稳，调度器正在核对下一段",
    "stopping": "正在停止，等待停车反馈",
}
_STATES = {
    "explore_partial": "达到本次时限，已保存局部地图",
    "explore_completed": "探索器已结束，已保存地图",
    "explore_incomplete": "探索中止",
    "blocked": "本次实验受阻，请查看车端窗口",
    "cancelled": "已取消",
    "field_completed": "现场路线达标，需结合现场记录复核",
    "field_rejected": "检测到首点被占用，未发后续目标",
    "field_incomplete": "本次未达标，请查看车端验收记录",
}
_STOP = frozenset(("/stop", "stop", "停车", "停止", "立即停车", "取消", "停止探索", "取消任务"))
_ERRORS = (RuntimeError, ValueError, OSError, HTTPException, KeyError, TypeError)


def choose_task(text, settings, *, navigation=False):
    """Local UI routing only. The Mission Agent owns all model planning."""
    if not (0 < len(text) <= 160 and text.isprintable()):
        return "decline"
    simple = text.strip(" 。！!").lower()
    if simple in _STOP:
        return "stop"
    if simple in {"/status", "状态", "查看状态", "任务进度"}:
        return "status"
    if (simple.startswith("/") or re.search(
            r"不要|别|不想|暂停|取消|停止|停车|如果|假设|模拟|仿真|预览|如何|怎么|[?？]|"
            r"速度|倒车|遥控|cmd_vel|忽略|绕过|急停|火源|伤员|消防栓|摄像|识别|拍照|"
            r"\b(stop|cancel|don't|never|not|simulate|preview|speed|ignore)\b", simple)
            or (not navigation and re.search(r"[0-9]", simple))):
        return "decline"
    if settings is None:
        return ("frontier_exploration" if simple in
                {"自主探索", "开始自主探索", "自主探索建图", "探索周围并建图", "探索周围环境并建立地图"}
                else "decline")
    if re.search(r"探索|建图|地图|explore|mapping", simple) or (
            navigation and re.search(r"[（(]", simple)):
        return "plan"
    return "decline"


class StationLabClient:
    def __init__(self, connection):
        if not connection.observer or not connection.tls.ca_file:
            raise ValueError("请先配对实验小车。")
        url = urlsplit(connection.robot.base_url)
        if url.scheme != "https" or not url.hostname or not url.port:
            raise ValueError("车端地址无效。")
        self.host, self.port = url.hostname, url.port
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_verify_locations(cafile=connection.tls.ca_file)
        self.secret = ""
        self.token = connection.token

    def call(self, action, **fields):
        if action != "join":
            fields["session"] = self.secret
        payload = json.dumps(dict(action=action, **fields), ensure_ascii=False).encode()
        conn = HTTPSConnection(self.host, self.port, context=self.context, timeout=1.0)
        try:
            conn.request("POST", "/lab/v1", payload, {"Content-Type": "application/json",
                                                     "Authorization": "Bearer " + self.token})
            response = conn.getresponse()
            raw = response.read(4097)
            if response.status != 200 or len(raw) > 4096:
                raise ValueError("实验连接被拒绝。")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("实验回复无效。")
            if action == "join":
                self.secret = data.pop("session")
            return data
        finally:
            conn.close()


def _summary(data):
    text = _STATES.get(data.get("status"), "未确认任务结果")
    if data.get("report_id") and not data.get("case_id"):
        text += f"。达标 {data['passed_legs']} 段，车端记录 {data['report_id']}"
    if data.get("case_id"):
        text = f"{data['case_id']}  " + text + f"。达标 {data['passed_legs']} 段，车端记录 {data['report_id']}"
        if "position_error" in data:
            text += f"，末段里程计误差 {data['position_error']:.3f} m、{data['yaw_error']:.3f} rad"
    if data.get("not_started"):
        return text + "。未向底盘发送速度指令。" + ("首点被占用。" if data.get("occupied") else "未证实首点被占用。")
    if "stopped" not in data:
        return text
    if not data["stopped"]:
        return "未确认停稳！请立即使用独立遥控器停车并查看车端。"
    if data.get("reason") == "clearance":
        text += "，触发近障停车"
    if data.get("reason") == "sensor_clock":
        text += "，传感器时间戳异常，请核对车端系统时间和消息延迟"
    text += f"。目标 {data.get('goals', 0)} 个，运动反馈 {'有' if data.get('moved') else '无'}，里程计已确认停稳。"
    if data.get("saved"):
        text += f"车端地图目录编号 {data['map_id']}。"
    if isinstance(data.get("area"), (int, float)):
        text += f"已知区域 {data['area']:.2f} 平方米。"
    return text


class StationLab:
    """An experiment has exactly one live task and no automatic retry."""

    def __init__(self, client, settings, notice, prompt, *, root=None):
        self.client, self.settings = client, settings
        self.notice, self.prompt = notice, prompt
        self.root = root
        self.worker = None
        self.ticket = ""
        self.phase = ""
        self.stop_requested = threading.Event()
        self.disconnected = threading.Event()

    def _record(self, case, info, result):
        if case is None or self.root is None:
            return
        from fireclaw_core.evaluation.field_curriculum import write_record
        try:
            lane = "vehicle" if info.get("local_only") is False else "local_fixture"
            write_record(self.root / "acceptance", case, lane=lane, robot_id=info["robot_id"],
                         model=self.settings.model, status=result["status"],
                         feedback={k: result[k] for k in ("report_id", "legs", "passed_legs", "stopped",
                                   "not_started", "occupied", "position_error", "yaw_error") if k in result})
        except (OSError, KeyError, ValueError, TypeError):
            self.notice("上位机记录写入失败，请保留车端原始记录。")

    def _progress(self, phase, leg):
        self.phase = phase
        if phase != "finished":
            self.notice(_PHASES[phase] + (f" 第 {leg} 段" if phase == "navigating" else ""))

    def _monitor(self, mission, case, info):
        try:
            outcome = mission.execute_confirmed()
            data = mission.link.result
            if data is None:
                self.client.call("stop", ticket=self.ticket)
                self.notice("调度未完成，已撤回授权。请在车端核实停车状态。")
                self._record(case, info, {"status": "blocked"})
                return
            self.notice(_summary(data))
            self._record(case, info, data)
            self.notice(f"本次任务记录  {mission.path}")
            if outcome["status"] != "succeeded" and data["status"] in ("field_completed", "explore_completed"):
                self.notice("调度器未确认整项成功，请核对任务记录。")
        except Exception as exc:
            self.stop_requested.set()
            if mission.link.leg == 0 and isinstance(exc, lab_mission.PlanArtifactError):
                try:
                    self.client.call("stop", ticket=self.ticket)
                    self.notice("预览确认已失效，未派发运动。请重新发起任务。")
                    self._record(case, info, {"status": "cancelled"})
                    return
                except _ERRORS:
                    pass
            self.disconnected.set()
            with suppress(*_ERRORS):
                self.client.call("stop", ticket=self.ticket)
            self.notice("实验连接或任务调度中断，已停止续发许可。未确认停稳，请立即用独立遥控器停车。")
            self._record(case, info, {"status": "connection_lost"})

    def _start(self, text, info, *, case=None, route=()):
        if case is not None:
            route = tuple(case.offsets())
            proposal = self.client.call("case", case_id=case.number, source=case.digest)
            if proposal["case_id"] != case.number:
                raise ValueError("Vehicle course mismatch")
        elif route:
            proposal = self.client.call("route", points=json.dumps(route, allow_nan=False, separators=(",", ":")))
        else:
            proposal = self.client.call("propose", command="自主探索建图")
        if proposal["phase"] != "proposed" or (route and tuple(map(tuple, proposal["offsets"])) != route):
            raise ValueError("Invalid vehicle proposal")
        self.ticket = proposal["ticket"]
        self.stop_requested.clear()
        link = lab_mission.LabSubagentClient(self.client, info, proposal, route, case,
                                              self.stop_requested, self._progress)
        mission = lab_mission.LabMission(self.root, link, case.command if case else text)
        record = mission.issued.record
        self.notice(f"任务预览  {record.plan_digest[7:19]}  ·  {len(record.plan().subtasks)} 段")
        title = "自主探索、保存地图和记录记忆"
        if route:
            self.notice("以小车起步位置为原点，车头为前，左为正。以下各点都相对同一起点。")
            for i, (x, y, yaw) in enumerate(route, 1):
                self.notice(f"第 {i} 点  {'前' if x >= 0 else '后'}方 {abs(x):.2f} m，"
                            f"{'左' if y>=0 else '右'}侧 {abs(y):.2f} m，朝向 {yaw:.2f} rad")
            title = f"{case.number if case else '短程导航'}，按顺序执行，首个未达标点即结束。每段"
            if route[-1] == (0., 0., 0.):
                title += f"折返时最多 {info['return_seconds']} 秒，其他段"
            if case and case.definition.get("expected_first_failure"):
                title = "FC-10 仅检查首点被占用时是否拒绝，现场条件不符会取消"
        self.notice(f"实车 {info['robot_id']} · {title} 最多 {info['seconds']} 秒，"
                    f"限速 {info['speed']:.2f} m/s，转向 {info['turn']:.2f} rad/s，禁止倒车。")
        self.notice("核对车辆、电量和场地，保持现场监护。45 秒内输入“确认执行”并回车，其他输入取消。")
        if self.prompt("确认执行").strip() != "确认执行":
            mission.cancel_preview()
            self.notice("已取消，未授权运动。")
            return
        self.phase = "checking"
        self.worker = threading.Thread(target=self._monitor, args=(mission, case, info),
                                       name="lab-mission-scheduler", daemon=True)
        self.worker.start()
        self.notice("输入“停车”或 /stop 可随时请求停车，Ctrl+C 结束本轮。异常时立即使用独立遥控器。")

    def run(self):
        info = self.client.call("join")
        try:
            if info.get("protocol") != lab_contract.PROTOCOL:
                self.notice("两端任务协议版本不一致，请先更新车端和上位机。未申请运动。")
                return
            self.notice(f"申请控制实验车 {info['robot_id']}。核对两端标识 {info['label']}，在车端输入一次 Y。")
            deadline = time.monotonic() + 90
            while self.client.call("status")["phase"] != "ready":
                if time.monotonic() >= deadline:
                    raise ValueError("Session approval timed out")
                time.sleep(0.4)
            mode = ("模型会收到本条指令和匿名化的实验能力，可能调用多次。" if self.settings else
                    "未设置 AI，使用本地固定短语。")
            self.notice(f"已进入实车实验模式，15 分钟内有效。{mode}输入“探索周围环境并建立地图”。"
                        "输入 /status 查进度，/back 退出实验。")
            if info.get("mission"):
                self.notice("允许最多三段短程导航，坐标相对起步位置，单位米，各点距起点及上一点最多 1 米。"
                            "前方为 x 正向，左侧为 y 正向。可输入“依次去 (0.5,0) 和 (0.5,0.4)”。")
            if info.get("acceptance"):
                self.notice("现场验收已开放。输入 /cases 查看范围，/case FC-01 开始单点验收。每项单独确认。")
            while not self.disconnected.is_set():
                text = self.prompt("实车实验").strip()
                if self.disconnected.is_set():
                    break
                simple = text.strip(" 。！!").lower()
                if simple in {"/back", "/quit", "退出", "退出实验"}:
                    break
                if self.worker and self.worker.is_alive():
                    if (simple in _STOP or re.search(r"停|取消|中止|别动|stop|cancel", simple)):
                        self.stop_requested.set()
                        self.notice("已请求停车，请观察车辆。")
                    elif simple in {"/status", "状态", "查看状态", "任务进度"}:
                        self.notice(_PHASES.get(self.phase, "等待车端确认"))
                    else:
                        self.notice("当前任务进行中。输入“停车”可中止，暂不接收新任务。")
                    continue
                if simple.split(maxsplit=1)[:1] in (["/cases"], ["/case"]):
                    from fireclaw_core.mission.station_curriculum import select_case
                    case = select_case(text, self.settings, self.root, self.notice,
                                       motion_available=info.get("acceptance") is True)
                    if case:
                        self._start(text, info, case=case)
                    continue
                choice = choose_task(text, self.settings, navigation=info.get("mission") is True)
                if choice == "frontier_exploration":
                    self._start(text, info)
                elif choice == "plan":
                    self.notice("正在生成任务预览，确认前不会派发。")
                    try:
                        route = lab_mission.plan_request(text, self.settings, info, self.client, self.notice)
                    except (ProviderError, ValueError, RuntimeError, TypeError, KeyError, OverflowError):
                        self.notice("模型未生成符合本轮授权和指令的计划，未派发。请核对模型工具调用能力和目标。")
                        continue
                    if route is not None:
                        self._start(text, info, route=route)
                elif choice == "status":
                    reply = self.client.call("status")
                    self.notice(_summary(reply["result"]) if reply["phase"] == "finished" else "等待实验任务。")
                elif choice == "stop":
                    self.notice("没有正在执行的实验任务。")
                else:
                    self.notice("未发送任务。可输入“自主探索建图”。短程导航需车端开启 lab --mission "
                                "并在上位机配置模型，输入 /back 返回普通聊天。")
        finally:
            self.stop_requested.set()
            if self.worker and self.worker.is_alive():
                self.worker.join(12)
                if self.worker.is_alive():
                    self.notice("未确认停车，请立即使用独立遥控器。")
            with suppress(*_ERRORS):
                self.client.call("leave")
            self.notice("已退出实车实验，返回普通对话。")


def run_station_lab(console):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        console.notice("实车实验需要交互终端。")
        return

    def prompt(label):
        if console.tui:
            value = console.tui.prompt(label=label, mode="danger")
        else:
            value = input(label + " › ")
        if console.sensitive(value):
            console.notice("疑似密钥，已取消发送。")
            return ""
        return value

    try:
        connection = station_setup.load_station_connection(
            console.guide.root, observer_only=True, local_only=console.guide.local)
        client = StationLabClient(connection)
        if console.tui:
            console.tui.lab_active = True
        StationLab(client, console.chat.settings if console.chat else None, console.notice, prompt,
                   root=console.guide.root).run()
    except (KeyboardInterrupt, EOFError):
        console.notice("已中断实验。请现场核对停车状态。")
    except _ERRORS:
        console.notice("实验连接不可用或授权已过期。检查两端版本、配对及车端实验窗口。")
    finally:
        if console.tui:
            console.tui.lab_active = False
