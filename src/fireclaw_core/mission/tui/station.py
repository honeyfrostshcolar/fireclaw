"""Conversational operator station. Chat, virtual planning and observation stay separate."""
from __future__ import annotations

from getpass import GetPassWarning
from threading import Event, Thread
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import StyleAndTextTuples

from fireclaw_core.infra import ai_setup, station_setup
from fireclaw_core.infra.log_redaction import redact_secrets
from fireclaw_core.infra.observer_console import sensor_summary
from fireclaw_core.infra.vehicle_adaptation import _LABELS
from fireclaw_core.mission.station_chat import StationChat
from fireclaw_core.mission.tui.app import FireClawTui, TuiStartupError, supports_tui
from fireclaw_core.mission.tui.chat_log import ChatEntry, cell_width, clip_cells
from fireclaw_core.provider.provider import ProviderError

if TYPE_CHECKING:
    from fireclaw_core.infra.onboarding import Onboarding

_HELP = (
    "直接输入问题可连续对话。文字与最近几轮回答会发给所选模型，可能计费。",
    "/model    设置 AI、更换模型或忘记密钥",
    "/devices  配对、重连或换车     /status  查看只读状态",
    "/lab      进入已配对小车的临时实车实验，支持自主探索和停车",
    "/cases    查看 FC 验收目录    /case FC-29 用当前 AI 运行只读决策验收",
    "/plan 去地图坐标 (2, 1) 搜索受困人员    仅虚拟预览，可能多次请求模型",
    "/new      新建对话            /history  查看本机对话列表",
    "/resume 序号  继续对话         /memory   查看当前对话记录",
    "/quit     退出                ./fireclaw setup 可重新打开向导",
)
_IO_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


class StationObserver:
    """Refresh only previously paired, read-only vehicles, independent of AI requests."""

    def __init__(self, guide: Onboarding) -> None:
        self.guide = guide
        self.connection: station_setup.StationConnection | None = None
        self.snapshot = ("尚未配对", ["输入 /devices 可在小车准备好后配对。"])
        self.enabled = False
        if guide.connection.is_file():
            try:
                if station_setup.station_record(guide.root).get("observer") is True:
                    self.enabled = True
                    self.snapshot = ("正在重连", ["正在核验车端身份，请稍后再看 /status。"])
                else:
                    self.snapshot = ("已部署网关", ["请单独运行 ./fireclaw station 打开已部署的任务网关。"])
            except _IO_ERRORS:
                self.snapshot = ("连接未核验", ["请运行 ./fireclaw diagnose 检查本机配置，可先使用 AI。"])

    def refresh(self) -> None:
        if not self.enabled:
            return
        try:
            if self.connection is None:
                self.connection = station_setup.load_station_connection(
                    self.guide.root, observer_only=True, local_only=self.guide.local,
                )
            elif station_setup.station_record(self.guide.root)["profile_sha256"] != self.connection.profile_sha256:
                raise ValueError("Pairing changed")
            connection = self.connection
            state = connection.verify()
            when, hint, rows = sensor_summary(state["sensor_status"])
            lines = [f"{connection.robot.robot_id}  ·  最近采样 {when}"]
            if hint:
                lines.append(hint)
            lines.extend(f"{_LABELS[key]}  {'已接入' if ok else '待确认'}  {detail}"
                         for key, detail, ok in rows)
            self.snapshot = ("车端在线 · 只读", lines)
        except _IO_ERRORS:
            self.connection = None
            self.snapshot = ("连接中断", ["未收到有效状态。请检查车端和网络，可继续使用 AI。"])

    def poll(self, stop: Event, tui: StationTui) -> None:
        while not stop.is_set():
            self.refresh()
            tui.invalidate()
            if stop.wait(10):
                break


class StationTui(FireClawTui):
    lab_active = False
    interrupt_notice = "已请求中断本次等待。"
    disconnect_notice = "上位机界面已断开。"

    def __init__(self, model: str, observer: StationObserver, chat: StationChat | None, **kwargs):
        self.model = model
        self.observer = observer
        self.chat = chat
        super().__init__(**kwargs)

    def _header_fragments(self) -> StyleAndTextTuples:
        width = self.app.output.get_size().columns
        brand = " FireClaw "
        title = "上位机  " if width >= 50 else ""
        state, _ = self.observer.snapshot
        if self.lab_active:
            state = "实车实验 · 停车 /stop"
        tone = "ok" if "在线" in state else "warn"
        right = clip_cells(f"  {state} ", width - cell_width(brand + title))
        space = max(0, width - cell_width(brand + title + right))
        model = clip_cells(self.model, space)
        return [
            ("class:header.brand", brand), ("class:header.sub", title),
            ("class:header.meta", model + " " * (space - cell_width(model))),
            (f"class:header.{tone}", right),
        ]

    def _placeholder_fragments(self) -> StyleAndTextTuples:
        hint = "输入问题，或输入 /help 查看用法" if self.chat else "输入 /model 设置 AI，或 /devices 连接小车"
        if self.lab_active:
            hint = "实车实验  /stop 停车   /status 状态   /back 退出"
        if self._pending is None:
            hint = "正在处理，Ctrl+C 中断等待"
        return [("class:input.placeholder", clip_cells(hint, self.app.output.get_size().columns - 5))]

    def _status_fragments(self) -> StyleAndTextTuples:
        if self.lab_active:
            return [("class:status.idle", " 实车实验   /stop 停车   /status 状态   /back 退出")]
        if self._pending is None or self._status_label or self._scroll_offset:
            return super()._status_fragments()
        width = self.app.output.get_size().columns
        line = " /help 帮助   /model 模型   /devices 设备   /lab 实验   /plan 预览   /new 新对话   /quit 退出"
        return [("class:status.idle", clip_cells(line, width))]

    def submit(self) -> None:
        # Intercept common accidental credential pastes before arrow history or echo.
        if self._pending and _sensitive(self.buffer.text, self.chat):
            self.buffer.reset()
            self.notice("疑似密钥，已取消发送。请用 /model 设置密钥。")
            return
        super().submit()

    def ctrl_c(self) -> None:
        if self.lab_active and self._pending is not None:
            self._resolve_pending(error=KeyboardInterrupt())
            return
        super().ctrl_c()


def _sensitive(text: str, chat: StationChat | None) -> bool:
    key = chat.settings.api_key if chat else ""
    return redact_secrets(text) != text or (len(key) > 4 and key != "local" and key in text)


class StationConsole:
    def __init__(self, guide: Onboarding, chat: StationChat | None, *, plain: bool) -> None:
        self.guide = guide
        self.chat = chat
        self.observer = StationObserver(guide)
        self.model = chat.settings.model if chat else "AI 未设置"
        self.tui = None if plain else StationTui(self.model, self.observer, chat)
        self.listed: list[str] = []

    def show(self, entry: ChatEntry) -> None:
        if self.tui:
            self.tui.add_entry(entry)
        else:
            print("你" if entry.kind == "user" else entry.title, *entry.lines, sep="\n")

    def notice(self, message: str) -> None:
        self.show(ChatEntry.make("notice", message))

    def sensitive(self, text: str) -> bool:
        return _sensitive(text, self.chat)

    def restore(self, note: str) -> None:
        if self.tui is None:
            self.observer.refresh()
            print(f"\nFireClaw 上位机  ·  {self.model}  ·  {self.observer.snapshot[0]}")
        if self.chat:
            turns = self.chat.turns()
            storage = "仅本次可用，退出不保存" if self.chat.folder is None else "对话保存在本机"
            self.show(ChatEntry.make("status", f"AI 对话  ·  {storage}", [
                "直接输入问题，回车发送。输入 /help 查看用法，/quit 退出。",
                "最近对话会发给所选模型。请勿填写密钥或现场信息。普通聊天不控制小车，输入 /lab 可进入实车实验。",
            ]))
            for question, answer in turns[-3:]:
                self.show(ChatEntry.make("user", "", [question]))
                self.show(ChatEntry.make("final", "FireClaw", [answer]))
            if turns:
                self.notice(f"已恢复最近 {min(3, len(turns))} 轮对话。输入 /new 可另开对话。")
        else:
            self.show(ChatEntry.make("status", "上位机已就绪", [
                "输入 /model 配置 AI，输入 /devices 配对小车。两项都可稍后完成。",
                "输入 /help 查看用法，/quit 退出。输入 /lab 可进入已配对小车的实车实验。",
            ]))
        if note:
            self.notice(note)

    def command(self, text: str) -> str | None:
        if not text:
            return None
        if _sensitive(text, self.chat):
            self.notice("疑似密钥，已取消发送。请用 /model 设置密钥。")
            return None
        cmd, *args = text.split(maxsplit=1)
        cmd = cmd.lower()
        if not args and cmd in {"q", "quit", "exit", "/exit", "/quit", "退出"}:
            return "quit"
        if not args and cmd in {"/help", "help", "帮助", "/"}:
            self.show(ChatEntry.make("status", "使用帮助", _HELP))
        elif not args and cmd in {"/devices", "/model", "/pair"}:
            return cmd[1:]
        elif cmd in {"/cases", "/case"}:
            from fireclaw_core.mission.station_curriculum import select_case
            select_case(text, self.chat.settings if self.chat else None, self.guide.root, self.notice)
        elif not args and cmd == "/lab":
            from fireclaw_core.mission.station_lab import run_station_lab
            run_station_lab(self)
        elif not args and cmd == "/status":
            if self.tui is None:
                self.observer.refresh()
            title, lines = self.observer.snapshot
            self.show(ChatEntry.make("status", title, [f"模型  {self.model}", *lines]))
        elif cmd.startswith("/") and cmd not in {"/new", "/resume", "/history", "/memory", "/plan"}:
            self.notice("未识别的命令，未发送。输入 /help 查看用法。")
        elif self.chat is None:
            self.notice("请先输入 /model 设置 AI。无需连接小车。")
        elif cmd == "/new" and not args:
            self.chat.new()
            return "new"
        elif cmd == "/history" and not args:
            self.listed = self.chat.session_ids()
            self.show(ChatEntry.make("status", "输入 /resume 序号 可继续对话", [
                f"{index}. {self.chat.session_label(session)}" + ("  ·  当前" if session == self.chat.current else "")
                for index, session in enumerate(self.listed, 1)
            ]))
        elif cmd == "/resume":
            if args and args[0].isascii() and args[0].isdigit() and len(args[0]) <= 8:
                number = int(args[0])
                if 1 <= number <= len(self.listed) and self.chat.resume(self.listed[number - 1]):
                    return "resume"
            self.notice("先输入 /history 查看列表，再输入 /resume 和序号。")
        elif cmd == "/memory" and not args:
            turns = self.chat.turns()
            self.show(ChatEntry.make("status", f"当前对话共 {len(turns)} 轮，显示最近 10 轮", [
                f"你  {question}\nFireClaw  {answer}" for question, answer in turns[-10:]
            ]))
        elif cmd == "/plan":
            if not args:
                self.notice("例如 /plan 去地图坐标 (2, 1) 搜索受困人员。使用虚拟车，可能多次请求模型。")
            else:
                if self.tui:
                    self.tui.set_status("虚拟车规划中")
                lines = ai_setup.preview_lines(self.chat.settings, args[0])
                self.show(ChatEntry.make("status", "虚拟车计划 · 未执行", lines))
        elif cmd.startswith("/"):
            self.notice("命令格式有误。输入 /help 查看用法。")
        else:
            if self.tui:
                self.tui.set_status("等待模型回复")
            answer = self.chat.ask(text)
            self.show(ChatEntry.make("final", "FireClaw", [answer]))
        return None

    def run(self, note: str) -> str:
        stop = Event()
        worker = None
        action = "quit"
        try:
            if self.tui:
                try:
                    self.tui.start()
                except TuiStartupError:
                    self.tui = None
                    print("全屏启动失败，已使用普通终端。")
            if self.tui and self.observer.enabled:
                worker = Thread(target=self.observer.poll, args=(stop, self.tui), daemon=True)
                worker.start()
            self.restore(note)
            while True:
                try:
                    text = self.tui.prompt(label="上位机对话") if self.tui else input("你 › ")
                except (EOFError, KeyboardInterrupt):
                    return "quit"
                try:
                    action = self.command(text.strip())
                    if action:
                        return action
                except ProviderError as exc:
                    self.notice(ai_setup.provider_tip(exc))
                except KeyboardInterrupt:
                    self.notice("已中断等待，可继续对话。")
                except _IO_ERRORS:
                    self.notice("操作未完成。请检查模型、输入和本机记录。")
                finally:
                    if self.tui:
                        self.tui.set_status(None)
        finally:
            stop.set()
            if self.tui:
                self.tui.stop()
            if worker is not None and action != "quit":
                # A reconnect can update the saved address. Finish it before switching vehicles.
                worker.join()


def run_station(guide: Onboarding, *, plain: bool = False) -> int:
    """Temporarily leave full screen for existing protected prompts and return here."""
    plain = plain or not supports_tui()
    saved = guide.saved_ai()
    guide.session = guide.session or saved
    chat = None
    note = ""
    while True:
        if guide.session is None:
            chat = None
        elif chat is None or chat.settings != guide.session:
            root = guide.root if saved == guide.session else None
            try:
                chat = StationChat(guide.session, root)
                chat.turns()
            except _IO_ERRORS:
                chat = StationChat(guide.session, None)
                note = "无法读取本机记录。已切换到临时对话，原记录未更改。"
        action = StationConsole(guide, chat, plain=plain).run(note)
        note = ""
        if action == "quit":
            print("已退出上位机。下次运行 ./fireclaw 即可继续。")
            return 0
        try:
            if action == "model":
                guide.session = ai_setup.model_menu(ai_setup.credentials(guide.root), guide.session)
                saved = guide.saved_ai()
            elif action == "devices":
                guide.devices(in_tui=True)
            elif action == "pair":
                guide.pair(open_console=False)
            elif action == "new":
                note = "已新建对话。输入 /history 可找回之前的对话。"
        except (EOFError, KeyboardInterrupt):
            note = "已取消设置。"
        except (GetPassWarning, *_IO_ERRORS):
            note = "设置未完成。请检查终端、网络或运行 ./fireclaw diagnose。"
