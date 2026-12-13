"""Model setup, questions and isolated planning previews for the operator."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from getpass import GetPassWarning, getpass
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
import warnings

from fireclaw_core.agent.robot_registry import RobotRegistryEntry
from fireclaw_core.config.secrets import SecretManager
from fireclaw_core.infra.runtime_paths import resolve_fireclaw_runtime_root
from fireclaw_core.mission.mission_planner import MissionPlannerContext
from fireclaw_core.planner.planner_builder import build_planner
from fireclaw_core.provider.provider import (
    OpenAICompatProvider, ProviderAPIError, ProviderError, ProviderTimeoutError,
)

PRESETS = {
    "1": ("DeepSeek", "https://api.deepseek.com"),
    "2": ("阿里云百炼（北京）", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "3": ("OpenAI", "https://api.openai.com/v1"),
    "4": ("OpenRouter", "https://openrouter.ai/api/v1"),
    "5": ("本机 Ollama", "http://127.0.0.1:11434/v1"),
    "6": ("自定义兼容接口", ""),
}
SECRET = "fireclaw_ai_preview"
LOCAL = {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True, repr=False)
class Settings:
    base_url: str
    model: str
    api_key: str

    def __post_init__(self) -> None:
        check_url(self.base_url)
        if not self.model or not self.model.isprintable() or len(self.model) > 256:
            raise ValueError("Invalid model ID")
        if not self.api_key or not self.api_key.isascii() or not self.api_key.isprintable():
            raise ValueError("Invalid API key")


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or not url.isascii() or not url.isprintable() or any(c in url for c in "\\ ?#")
            or parts.port == 0 or parts.path.endswith("/chat/completions")
            or not (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL))):
        raise ValueError("Invalid provider base URL")


def display(text: str, key: str) -> str:
    """Treat provider output as untrusted terminal text."""
    if len(key) > 4:
        text = text.replace(key, "[已隐藏]")
    return "".join(c for c in text if c.isprintable() or c == "\n")[:4000]


def ask_yes(prompt: str) -> bool:
    return input(prompt + " [y/N] ").strip().lower() in {"y", "yes"}


def complete(settings: Settings, question: str, *, history: list[dict[str, str]] | None = None) -> str:
    provider = OpenAICompatProvider(
        base_url=settings.base_url, api_key=settings.api_key, timeout=45,
        total_timeout_seconds=60,
    )
    answer = provider.chat_completion(
        messages=[*(history or []), {"role": "user", "content": question}],
        model=settings.model, max_tokens=1024,
    )
    if not answer.content or not answer.content.strip():
        raise ProviderError("Missing text")
    return display(answer.content, settings.api_key)


def preview_lines(settings: Settings, command: str) -> list[str]:
    """Use the released planner with a synthetic robot and no execution layer."""
    planner = build_planner(
        planner_type="llm", provider_base_url=settings.base_url,
        provider_api_key=settings.api_key, model=settings.model,
    )
    robot = RobotRegistryEntry(
        robot_id="preview-1", base_url="https://preview.invalid",
        capabilities=("navigation", "victim_search"),
    )
    result = planner.plan(command, context=MissionPlannerContext(available_robots=[robot]))
    if result.status != "planned" or not result.plan or not result.plan.subtasks:
        return ["未生成可用计划。请确认模型支持工具调用，任务有明确的地图坐标。未执行任何动作。"]
    return ["任务规划通过。以下仅为虚拟车的计划预览，未执行。", *(
        f"  {number}. {display(task.command, settings.api_key)}"
        for number, task in enumerate(result.plan.subtasks, 1)
    )]


def preview(settings: Settings, command: str) -> None:
    print(*preview_lines(settings, command), sep="\n")


def configure(store: SecretManager) -> Settings | None:
    print("\n第 1 步　选择你的模型服务。已有第三方平台的密钥请选对应平台。")
    for number, (name, _) in PRESETS.items():
        print(f"  {number}. {name}")
    choice = input("输入序号，直接回车取消  ").strip()
    if not choice or choice.lower() == "q":
        return None
    if choice not in PRESETS:
        print("请选择列表中的序号。")
        return None
    _, url = PRESETS[choice]
    if not url:
        url = input("填写服务商提供的 Base URL，不含 /chat/completions 和密钥  ").strip().rstrip("/")
    try:
        check_url(url)
    except ValueError:
        print("请检查服务地址。远程地址需使用 HTTPS，本机地址可用 HTTP。请勿附带参数或密钥。")
        return None
    print(f"第 2 步　核对接口地址  {url}")
    model = input("输入你已开通的模型 ID（从服务商控制台复制，留空取消）  ").strip()
    if not model:
        return None
    local = urlsplit(url).hostname in LOCAL
    print("第 3 步　输入 API Key。粘贴时不会显示字符，按回车确认。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        key = getpass("本机服务免密可直接回车  " if local else "输入密钥，留空取消  ").strip()
    if not key and not local:
        return None
    return test_and_save(store, Settings(url, model, key or "local"))


def test_and_save(store: SecretManager, settings: Settings) -> Settings | None:
    print("将向所选服务发送一句测试文本，可能产生费用。")
    if not ask_yes("确认测试吗？"):
        return None
    complete(settings, "请只回复 OK。")
    print("文字测试通过。任务规划需要单独测试。")
    if ask_yes("要在本机记住此配置和密钥吗？仅当前用户可读，未加密，会替换本向导原配置。"):
        store.set_secret(SECRET, json.dumps(asdict(settings), ensure_ascii=False))
        print("已保存。下次打开 FireClaw 可直接使用。")
    else:
        print("仅本次使用，未更改已保存的配置。")
    return settings


def credentials(root: Path) -> SecretManager:
    folder = root / "ai-preview"
    path = folder / "credentials.json"
    if folder.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("Unsafe model credentials path")
    return SecretManager(path)


def saved_settings(store: SecretManager) -> Settings | None:
    saved = store.get_secret(SECRET, env_fallback=False)
    return Settings(**json.loads(saved)) if saved else None


def provider_tip(exc: ProviderError) -> str:
    if isinstance(exc, ProviderTimeoutError):
        return "请求超时，请检查网络或本机模型是否已经启动。"
    if isinstance(exc, ProviderAPIError):
        tip = {
            400: "请确认模型支持 Chat Completions 和请求参数。",
            401: "密钥未通过验证。请核对账号、服务地址和 API Key。",
            402: "请检查账户余额。",
            403: "请核对服务区域及模型访问权限。",
            404: "请检查模型 ID 与服务地址。",
            429: "服务限流或额度不足，请稍后再试。",
        }.get(exc.status_code, "请检查模型 ID、服务地址和响应格式。")
        return f"请求失败（HTTP {exc.status_code}）。{tip}"
    return "未收到有效文字回复，请检查服务地址、模型和网络。"


def model_menu(store: SecretManager, active: Settings | None) -> Settings | None:
    """Run outside the full-screen editor so getpass never enters chat history."""
    if active is None:
        return run(store, setup_only=True)
    while True:
        print(f"\n当前服务  {active.base_url}　模型  {active.model}")
        print("1. 只换模型，沿用当前密钥　2. 更换服务或密钥　3. 忘记本机配置　0. 返回")
        choice = input("选择操作  ").strip().lower()
        if choice in {"0", "", "q"}:
            return active
        try:
            if choice == "1":
                model = input("输入同一平台的模型 ID，回车取消  ").strip()
                if model:
                    return test_and_save(store, replace(active, model=model)) or active
                return active
            if choice == "2":
                return run(store, setup_only=True) or active
            if choice == "3" and ask_yes("清除本机模型配置和密钥？本地对话记录及车辆配对将保留。"):
                if store.get_secret(SECRET, env_fallback=False) and not store.delete_secret(SECRET):
                    print("清除失败，请检查本机目录权限。")
                    continue
                return None
        except ProviderError as exc:
            print(provider_tip(exc))
        except ValueError:
            print("请检查模型 ID、服务地址和密钥格式。")


def run(
    store: SecretManager, *, setup_only: bool = False, active: Settings | None = None,
) -> Settings | None:
    print("FireClaw AI 接入向导　·　上位机独立测试")
    print("不连接小车，不读取现场数据。输入的文字将发送给所选服务，请勿填写隐私或现场信息。")
    if not setup_only and active is None:
        active = saved_settings(store)
    while True:
        try:
            if active is None:
                active = configure(store)
                if active is None:
                    print("已退出，未更改配置。")
                    return
                if setup_only:
                    return active
            print(f"\n当前服务  {active.base_url}　模型  {active.model}")
            print("1. 文字问答　2. 虚拟车任务规划预览　3. 重新配置　4. 忘记本机配置　Q. 退出")
            choice = input("选择操作  ").strip().lower()
            if choice in ("", "q"):
                return active
            if choice == "1":
                question = input("输入一个问题（每次独立回答，回车返回）  ").strip()
                if question:
                    print(complete(active, question))
            elif choice == "2":
                print("仅向模型发送虚拟车信息和任务，可能调用模型多次。请使用虚构坐标。")
                command = input("输入测试任务，例如「去地图坐标 (2, 1) 搜索受困人员」（回车返回）  ").strip()
                if command:
                    preview(active, command)
            elif choice == "3":
                active = configure(store) or active
            elif choice == "4" and ask_yes("确定清除本向导保存的配置和密钥吗？"):
                if store.get_secret(SECRET, env_fallback=False) and not store.delete_secret(SECRET):
                    print("清除失败，请检查本机目录权限。")
                else:
                    print("已清除本向导的配置，车辆配对不受影响。")
                return
        except ProviderError as exc:
            print(provider_tip(exc))
        except ValueError:
            print("请检查模型 ID、服务地址和密钥格式。")
        if active is None and not ask_yes("测试未通过，未保存。要重新配置吗？"):
            return


def handle_ai(runtime_root: Path | None) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("请在本机交互式终端中打开向导。")
        return 1
    try:
        run(credentials(resolve_fireclaw_runtime_root(configured=runtime_root)))
    except (KeyboardInterrupt, EOFError):
        print("\n已退出。")
    except GetPassWarning:
        print("无法隐藏密钥，请换用交互式终端。")
        return 1
    except (OSError, ValueError, TypeError):
        print("无法读取或写入配置，请检查模型 ID、密钥格式和个人目录权限。")
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", type=Path)
    raise SystemExit(handle_ai(parser.parse_args().runtime_root))
