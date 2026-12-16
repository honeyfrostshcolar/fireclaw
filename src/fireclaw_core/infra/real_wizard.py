"""Interactive 6-step guided onboarding wizard for real-robot deployment."""
from __future__ import annotations

from dataclasses import asdict
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable, Mapping, TextIO
from urllib.parse import urlsplit
import warnings
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr
import yaml

from fireclaw_core.deployment import deployer
from fireclaw_core.deployment.deployer import DeploymentError
from fireclaw_core.infra import ai_setup, tomllib_compat as tomllib
from fireclaw_core.infra.real_draft import (
    _atomic_write_text,
    _ensure_private_dir,
    _render_template,
    _sanitize_robot_id,
    generate_real_robot_draft,
    probe_real_draft_inputs,
)
from fireclaw_core.resources import load_setup_template
from fireclaw_core.infra.runtime_paths import (
    resolve_fireclaw_assets_root,
    resolve_fireclaw_runtime_root,
)
from fireclaw_core.infra.vehicle_adaptation import adapt_vehicle_inputs, write_vehicle_adaptation
from fireclaw_core.infra.vehicle_hardware import check_vehicle_hardware

_SKIP_DIRS = frozenset({
    "build", "devel", "devel_isolated", "install", "install_isolated",
    "logs", "results", "node_modules", "__pycache__",
})
_EXCLUDED_LAUNCH_TOKENS = ("gazebo", "sim", "rviz", "world", "empty")
_DEMOTED_LAUNCH_TOKENS = (
    "amcl", "move_base", "navigation", "map_server", "gmapping", "cartographer",
    "perception", "track", "detect", "calibrator", "assets_writer", "follower",
    "3d_slam", "lio-sam", "hector", "fake", "naive", "arm", "pick",
    "multi_lidar", "state_publisher", "waypoint",
)
_PREFERRED_LAUNCH_TOKENS = ("turn_on", "base", "bringup", "robot", "lidar", "laser", "wheeltec")

_CHASSIS_PRESETS: dict[str, tuple[str, float, float, float, float, float, float, float, float, bool]] = {
    "1": ("轮趣 Wheeltec 标准底盘（约 0.40 × 0.36 米，巡航 0.30 / 起步 0.10 m/s，不倒车）", 0.40, 0.36, 0.30, 0.40, 0.10, 0.20, 1.00, 3.50, False),
    "2": ("中型四驱 / 履带车（约 0.60 × 0.48 米）", 0.60, 0.48, 0.50, 1.00, 0.08, 0.15, 0.80, 2.00, True),
    "3": ("大型消防底盘（约 0.90 × 0.70 米）", 0.90, 0.70, 0.60, 0.80, 0.08, 0.15, 0.60, 1.50, True),
}


def footprint_from_dimensions(length_m: float, width_m: float) -> list[list[float]]:
    """Build a centered rectangular ROS footprint polygon from chassis length and width."""
    if not (0.1 <= length_m <= 5.0 and 0.1 <= width_m <= 5.0):
        raise ValueError("Chassis dimensions must be between 0.1 and 5.0 meters.")
    half_l = round(length_m / 2.0, 3)
    half_w = round(width_m / 2.0, 3)
    return [[-half_l, -half_w], [-half_l, half_w], [half_l, half_w], [half_l, -half_w]]


def _default_search_roots(assets_root: Path | None = None) -> tuple[Path, ...]:
    roots: list[Path] = []
    seen: set[Path] = set()

    def add(candidate: Path) -> None:
        if candidate.is_symlink() or not candidate.is_dir():
            return
        if any(part.startswith(".") for part in candidate.parts):
            return
        resolved = candidate.resolve()
        if any(part.startswith(".") for part in resolved.parts):
            return
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)

    if assets_root is not None:
        add(assets_root)
    else:
        add(Path.home() / "fireclaw")

    for entry in os.environ.get("CMAKE_PREFIX_PATH", "").split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or cleaned.startswith("/opt/ros"):
            continue
        p = Path(cleaned)
        if p.name in {"devel", "devel_isolated", "install", "install_isolated"}:
            src_dir = p.parent / "src"
            if src_dir.is_dir():
                add(src_dir)
            continue
        if any(part in {"install", "install_isolated", "devel", "devel_isolated"} for part in p.parts):
            continue
        add(p)

    home = Path.home()
    for name in ("wheeltec_robot", "catkin_ws", "ros_ws", "robot_ws"):
        ws = home / name
        add((ws / "src") if (ws / "src").is_dir() else ws)
    return tuple(roots)


def _ensure_visible_dir(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink asset directory: {path}")
    path.mkdir(mode=0o755, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Expected directory: {path}")
    return path


def _atomic_write_public_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink target: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _walk_regular_files(
    search_roots: tuple[Path, ...] | None,
    *,
    suffix: str,
    max_depth: int = 4,
    skip_hidden: bool | None = None,
) -> list[Path]:
    roots = search_roots if search_roots is not None else _default_search_roots()
    found: list[Path] = []
    seen: set[Path] = set()
    enforce_no_hidden = (search_roots is None) if skip_hidden is None else skip_hidden
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        if enforce_no_hidden and any(part.startswith(".") for part in root.parts):
            continue
        base_depth = len(root.resolve().parts)
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            cur_path = Path(current)
            depth = len(cur_path.parts) - base_depth
            dirs[:] = [
                d for d in sorted(dirs)
                if not d.startswith(".") and d not in _SKIP_DIRS and not (cur_path / d).is_symlink()
                and depth < max_depth
            ]
            for filename in sorted(files):
                if not filename.endswith(suffix):
                    continue
                candidate = cur_path / filename
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def _score_launch_candidate(path: Path) -> int:
    name = path.name.lower()
    full = str(path).lower()
    score = 0
    if "turn_on" in name or "bringup" in name:
        score -= 40
    if any(tok in name for tok in ("robot_base", "base_driver", "turtlebot3_robot")) or (
        "base" in name and "serial" not in name
    ):
        score -= 20
    if "wheeltec_lidar" in name or ("lidar" in name and any(tok in full for tok in ("turn_on_", "_robot/", "bringup"))):
        score -= 15
    for tok in _PREFERRED_LAUNCH_TOKENS:
        if tok in name:
            score -= 8
    if "/src/" in full:
        score -= 10
    if any(tok in full for tok in _DEMOTED_LAUNCH_TOKENS):
        score += 40
    return score


def discover_launch_candidates(
    search_roots: tuple[Path, ...] | None = None,
    *,
    assets_root: Path | None = None,
    limit: int = 12,
) -> list[Path]:
    """Find likely hardware base/lidar ROS launch files without following symlinks."""
    roots = (
        (assets_root, *search_roots)
        if (search_roots is not None and assets_root is not None)
        else (search_roots if search_roots is not None else _default_search_roots(assets_root))
    )
    scored: list[tuple[int, str, Path]] = []
    for path in _walk_regular_files(roots, suffix=".launch", skip_hidden=(search_roots is None)):
        if any(tok in path.name.lower() for tok in _EXCLUDED_LAUNCH_TOKENS):
            continue
        scored.append((_score_launch_candidate(path), str(path), path))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def discover_map_candidates(
    search_roots: tuple[Path, ...] | None = None,
    *,
    assets_root: Path | None = None,
    limit: int = 12,
) -> list[Path]:
    """Find ROS map YAML files (containing an `image` entry), prioritizing standard maps/."""
    roots = (
        (assets_root, *search_roots)
        if (search_roots is not None and assets_root is not None)
        else (search_roots if search_roots is not None else _default_search_roots(assets_root))
    )
    standard_maps_dir = (assets_root / "maps").resolve(strict=False) if assets_root is not None else None
    scored: list[tuple[int, str, Path]] = []
    for path in _walk_regular_files(roots, suffix=".yaml", skip_hidden=(search_roots is None)):
        try:
            if path.stat().st_size > 16384:
                continue
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("image"), str):
            continue
        full = str(path).lower()
        name = path.name.lower()
        if standard_maps_dir is not None and (standard_maps_dir == path.parent or standard_maps_dir in path.parents):
            score = -20
        elif "/fireclaw/maps/" in full:
            score = -20
        elif "map" in full:
            score = 0
        else:
            score = 10
        if "/test/" in full or "testmap" in name or "tenbyten" in name:
            score += 30
        scored.append((score, str(path), path))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _ask_choice(prompt: str, valid: set[str], *, default: str, input_fn: Callable[[str], str], out: TextIO) -> str:
    while True:
        answer = input_fn(prompt).strip().lower() or default
        if answer in valid:
            return answer
        print("输入无效，请按提示编号重新输入。", file=out)


def _ask_positive_float(
    prompt: str, *, default: float, minimum: float, maximum: float,
    input_fn: Callable[[str], str], out: TextIO,
) -> float:
    while True:
        raw = input_fn(f"{prompt} [默认 {default}]  ").strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            print("请输入有效数字。", file=out)
            continue
        if not minimum <= value <= maximum:
            print(f"数值需在 {minimum} 到 {maximum} 之间。", file=out)
            continue
        return round(value, 3)


def _ask_file_choice(
    *,
    title: str,
    candidates: list[Path],
    allow_skip: bool,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> Path | None:
    print(f"\n{title}", file=out)
    for idx, path in enumerate(candidates, 1):
        print(f"  {idx}. {path}", file=out)
    if not candidates:
        print("  （未在常见工作空间自动搜到候选文件，可直接拖入或输入绝对路径）", file=out)
    hint = "输入序号或完整路径"
    if allow_skip:
        hint += "（直接回车暂留默认占位）"
    while True:
        raw = input_fn(f"{hint}  ").strip().strip('"').strip("'")
        if not raw:
            if allow_skip:
                return None
            if candidates:
                return candidates[0]
            print("该项为必填路径，请输入文件绝对路径。", file=out)
            continue
        if raw.isdecimal():
            num = int(raw)
            if 1 <= num <= len(candidates):
                return candidates[num - 1]
            print("列表序号超出范围，请重新输入。", file=out)
            continue
        candidate = Path(raw).expanduser()
        if candidate.is_symlink():
            print("不支持符号链接，请填写实际文件绝对路径。", file=out)
            continue
        if not candidate.is_file():
            print(f"找不到文件：{candidate}，请核对后重新输入。", file=out)
            continue
        return candidate.resolve()


def _prompt_chassis(input_fn: Callable[[str], str], out: TextIO) -> tuple[list[list[float]], float, float, dict[str, Any]]:
    print("\n选择小车体形尺寸与限速预设（用于碰撞边界与代价地图计算）：", file=out)
    for key, (label, length, width, v_max, w_max, *_rest) in _CHASSIS_PRESETS.items():
        print(f"  {key}. {label}  线速度 {v_max} m/s", file=out)
    print("  4. 自定义长宽与速度", file=out)
    choice = _ask_choice("请选择尺寸 [1]  ", {"1", "2", "3", "4"}, default="1", input_fn=input_fn, out=out)
    if choice in _CHASSIS_PRESETS:
        _, length, width, def_v, def_w, min_v, min_w, acc_x, acc_w, allow_rev = _CHASSIS_PRESETS[choice]
    else:
        length = _ask_positive_float("输入车长（米）", default=0.45, minimum=0.1, maximum=5.0, input_fn=input_fn, out=out)
        width = _ask_positive_float("输入车宽（米）", default=0.38, minimum=0.1, maximum=5.0, input_fn=input_fn, out=out)
        def_v, def_w = 0.30, 0.40
        min_v, min_w, acc_x, acc_w, allow_rev = 0.10, 0.20, 1.00, 3.50, False
    v_max = _ask_positive_float("最高允许线速度（m/s）", default=def_v, minimum=0.05, maximum=2.0, input_fn=input_fn, out=out)
    w_max = _ask_positive_float("最高允许角速度（rad/s）", default=def_w, minimum=0.1, maximum=4.0, input_fn=input_fn, out=out)
    return footprint_from_dimensions(length, width), v_max, w_max, {
        "min_translational_velocity": min(min_v, v_max),
        "min_angular_velocity": min(min_w, w_max),
        "max_linear_acceleration": acc_x,
        "max_angular_acceleration": acc_w,
        "allow_reverse": allow_rev,
    }


def detect_ros_package_name(launch_file: Path) -> tuple[str, Path] | None:
    """Locate the enclosing ROS package name and root via package.xml, if any."""
    current = launch_file.resolve().parent
    for _ in range(5):
        manifest = current / "package.xml"
        if manifest.is_file() and not manifest.is_symlink() and manifest.stat().st_size <= 65536:
            try:
                tree = ET.fromstring(manifest.read_text(encoding="utf-8"))
            except (OSError, ET.ParseError, UnicodeDecodeError):
                return None
            name_node = tree.find("name")
            if name_node is not None and isinstance(name_node.text, str):
                pkg = name_node.text.strip()
                if pkg:
                    return pkg, current
            return None
        if current.parent == current:
            break
        current = current.parent
    return None


def launch_declares_arg(launch_file: Path, arg_name: str = "navigation") -> bool:
    """Return True if a launch XML declares `<arg name=arg_name .../>`."""
    if launch_file.is_symlink() or not launch_file.is_file():
        return False
    try:
        if launch_file.stat().st_size > 262144:
            return False
        root = ET.fromstring(launch_file.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError, UnicodeDecodeError):
        return False
    return any(elem.tag == "arg" and elem.attrib.get("name") == arg_name for elem in root.iter("arg"))


def _format_launch_include(launch_file: Path, *, disable_navigation: bool) -> str:
    pkg_info = detect_ros_package_name(launch_file)
    if pkg_info is not None:
        pkg_name, pkg_root = pkg_info
        rel = launch_file.resolve().relative_to(pkg_root)
        file_expr = f"$(find {pkg_name})/{rel.as_posix()}"
    else:
        file_expr = str(launch_file.resolve())
    quoted_file = quoteattr(file_expr)
    if disable_navigation and launch_declares_arg(launch_file, "navigation"):
        return (
            f"  <include file={quoted_file}>\n"
            '    <arg name="navigation" value="false"/>\n'
            "  </include>"
        )
    return f"  <include file={quoted_file} />"


def render_robot_base_launch(*, base_launch: Path | None, lidar_launch: Path | None = None) -> str:
    """Render FireClaw's built-in pure hardware launch template."""
    template = load_setup_template("real_robot_base")
    if base_launch is None:
        base_block = (
            "  <!-- 请根据实际小车底盘驱动填写对应启动文件（确保关闭自带 move_base/amcl），例如：\n"
            "  <include file=\"$(find your_robot_pkg)/launch/robot_driver.launch\">\n"
            "    <arg name=\"navigation\" value=\"false\"/>\n"
            "  </include>\n"
            "  -->"
        )
        lidar_block = (
            "  <!-- 若雷达驱动单独启动，可在此追加：\n"
            "  <include file=\"$(find your_lidar_pkg)/launch/lidar.launch\" />\n"
            "  -->"
        )
    else:
        base_block = _format_launch_include(base_launch, disable_navigation=True)
        lidar_block = (
            _format_launch_include(lidar_launch, disable_navigation=False)
            if lidar_launch is not None and lidar_launch.resolve() != base_launch.resolve()
            else ""
        )
    rendered = _render_template(
        template,
        {"BASE_INCLUDE": base_block, "LIDAR_INCLUDE": lidar_block},
    )
    return "\n".join(line for line in rendered.splitlines() if line.strip() or line == "") + "\n"


def _import_map_bundle(
    yaml_path: Path,
    maps_dir: Path,
    *,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> Path:
    resolved_yaml = yaml_path.resolve()
    resolved_maps_dir = _ensure_visible_dir(maps_dir).resolve()
    if resolved_yaml.parent == resolved_maps_dir:
        return resolved_yaml
    if resolved_yaml.is_symlink() or not resolved_yaml.is_file() or resolved_yaml.stat().st_size > 65536:
        return resolved_yaml
    try:
        data = yaml.safe_load(resolved_yaml.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return resolved_yaml
    if not isinstance(data, dict) or not isinstance(data.get("image"), str) or not data["image"].strip():
        print(f"  提示：地图 {resolved_yaml.name} 缺少有效 image 字段，暂保留原路径。", file=out)
        return resolved_yaml

    raw_img = data["image"].strip()
    if Path(raw_img).is_absolute():
        print(f"  提示：地图 {resolved_yaml.name} 的 image 为绝对路径，暂保留原路径。", file=out)
        return resolved_yaml

    img_candidate = resolved_yaml.parent / raw_img
    if img_candidate.is_symlink():
        print(f"  提示：地图图片为符号链接，拒绝复制，暂保留原路径：{resolved_yaml}", file=out)
        return resolved_yaml
    img_src = img_candidate.resolve(strict=False)
    if resolved_yaml.parent != img_src.parent and resolved_yaml.parent not in img_src.parents:
        print(f"  提示：地图图片路径超出所在目录，拒绝复制，暂保留原路径：{resolved_yaml}", file=out)
        return resolved_yaml
    if not img_src.is_file() or img_src.stat().st_size == 0:
        print(f"  提示：未找到配套地图图片（{raw_img}），暂保留原路径：{resolved_yaml}", file=out)
        return resolved_yaml

    copy_answer = input_fn(
        f"是否将该地图（{resolved_yaml.name} 与 {img_src.name}）复制到标准地图目录 {resolved_maps_dir} 统一管理？ [Y/n]  "
    ).strip().lower()
    if copy_answer not in {"", "y", "yes"}:
        return resolved_yaml

    dest_img = resolved_maps_dir / img_src.name
    dest_yaml = resolved_maps_dir / resolved_yaml.name
    if dest_img.is_symlink() or dest_yaml.is_symlink():
        print("  提示：标准地图目录存在符号链接同名文件，已取消复制。", file=out)
        return resolved_yaml
    if img_src != dest_img.resolve(strict=False):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_img.name}.", dir=str(resolved_maps_dir))
        tmp_img = Path(tmp_name)
        try:
            os.close(fd)
            shutil.copyfile(img_src, tmp_img)
            os.chmod(tmp_img, 0o644)
            os.replace(tmp_img, dest_img)
        finally:
            if tmp_img.exists():
                tmp_img.unlink(missing_ok=True)
    if Path(raw_img) != Path(img_src.name):
        updated = dict(data)
        updated["image"] = img_src.name
        yaml_text = yaml.safe_dump(updated, sort_keys=False, allow_unicode=True)
    else:
        yaml_text = resolved_yaml.read_text(encoding="utf-8")
    _atomic_write_public_text(dest_yaml, yaml_text)
    print(f"  ✓ 已将地图归集至标准目录：{dest_yaml}", file=out)
    return dest_yaml.resolve()


def _prompt_robot_base_launch(
    assets_dir: Path,
    *,
    search_roots: tuple[Path, ...] | None,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> Path:
    launch_dir = _ensure_visible_dir(assets_dir / "launch")
    generated_path = launch_dir / "robot_base.launch"
    print(f"\n步骤 2/6　准备纯硬件底层启动文件（固定标准位置：{generated_path}）", file=out)
    print("  1. 使用内置模板自动筛选生成 robot_base.launch（推荐，自动屏蔽自带导航） [1]", file=out)
    print("  2. 我已有写好的纯硬件 launch，直接指定文件", file=out)
    mode = _ask_choice("请选择方式 [1]  ", {"1", "2"}, default="1", input_fn=input_fn, out=out)
    launches = discover_launch_candidates(search_roots=search_roots, assets_root=assets_dir)

    if mode == "2":
        existing = _ask_file_choice(
            title="请选择现有的纯硬件 .launch 文件：",
            candidates=launches, allow_skip=True, input_fn=input_fn, out=out,
        )
        if existing is not None:
            if existing.resolve() == generated_path.resolve():
                return existing.resolve()
            wrap_answer = input_fn(
                f"是否在标准位置 {generated_path} 创建引用包装（推荐，统一启动入口且不改动原包）？ [Y/n]  "
            ).strip().lower()
            if wrap_answer in {"", "y", "yes"}:
                content = render_robot_base_launch(base_launch=existing, lidar_launch=None)
                _atomic_write_public_text(generated_path, content)
                print(f"\n已生成标准底层启动文件：{generated_path}", file=out)
                return generated_path.resolve()
            return existing
        print("  未选择现有文件，改为生成内置模板供稍后补充。", file=out)

    base_pick = _ask_file_choice(
        title="请选择小车底盘驱动 .launch 文件（一般含 robot/base/bringup 字样）：",
        candidates=launches, allow_skip=True, input_fn=input_fn, out=out,
    )
    lidar_pick = None
    if base_pick is not None:
        lidar_candidates = [
            path for path in launches
            if path.resolve() != base_pick.resolve()
            and any(tok in path.name.lower() for tok in ("lidar", "laser", "rplidar", "lslidar", "scan"))
        ] or [path for path in launches if path.resolve() != base_pick.resolve()]
        lidar_pick = _ask_file_choice(
            title="如果雷达驱动需单独启动，请选择雷达 .launch（若底盘 launch 已含雷达，直接回车跳过）：",
            candidates=lidar_candidates, allow_skip=True, input_fn=input_fn, out=out,
        )
    content = render_robot_base_launch(base_launch=base_pick, lidar_launch=lidar_pick)
    _atomic_write_public_text(generated_path, content)
    print(f"\n已生成纯硬件启动文件：{generated_path}", file=out)
    print(content.rstrip(), file=out)
    return generated_path.resolve()


def _prompt_ai_settings(
    root: Path,
    *,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str] | None,
    out: TextIO,
) -> tuple[str, str, str, str | None]:
    print("\n步骤 5/6　配置 AI 模型与 API Key（密钥仅保存在受保护的 env/credentials 中，不写入 .toml）", file=out)
    store = None
    saved: ai_setup.Settings | None = None
    try:
        store = ai_setup.credentials(root)
        saved = ai_setup.saved_settings(store)
    except (OSError, ValueError):
        saved = None

    if saved is not None:
        print(f"  已检测到本机模型：{saved.model}（{saved.base_url}）", file=out)
        choice = _ask_choice(
            "1. 沿用当前模型与密钥 [1]  2. 重新填写  3. 暂不配置 AI  ",
            {"1", "2", "3"}, default="1", input_fn=input_fn, out=out,
        )
        if choice == "1":
            inferred_name = next(
                (label for label, url in ai_setup.PRESETS.values() if url and url == saved.base_url),
                "CustomProvider",
            )
            return inferred_name, saved.base_url, saved.model, saved.api_key
        if choice == "3":
            return "", "", "", None

    for key, (label, _) in ai_setup.PRESETS.items():
        print(f"  {key}. {label}", file=out)
    print("  0. 暂不配置 AI（只做本地控制或稍后设置）", file=out)
    pick = _ask_choice(
        "选择模型服务商 [0]  ",
        set(ai_setup.PRESETS) | {"0"}, default="0", input_fn=input_fn, out=out,
    )
    if pick == "0":
        return "", "", "", None
    provider_name, base_url = ai_setup.PRESETS[pick]
    while not base_url:
        raw_url = input_fn("请输入兼容 OpenAI 的 Base URL  ").strip().rstrip("/")
        try:
            ai_setup.check_url(raw_url)
            base_url = raw_url
        except ValueError:
            print("地址格式无效（远程需 HTTPS，本机可用 HTTP）。", file=out)
    model = ""
    while not model:
        model = input_fn("请输入已开通的模型 ID（如 deepseek-chat）  ").strip()
    is_local = urlsplit(base_url).hostname in ai_setup.LOCAL
    api_key = ""
    while not api_key:
        if secret_fn is not None:
            api_key = secret_fn("请输入 API Key（输入隐藏）  ").strip()
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                try:
                    api_key = getpass("请输入 API Key（输入隐藏）  ", stream=out).strip()
                except GetPassWarning:
                    api_key = ""
                    break
        if not api_key and is_local:
            api_key = "ollama"
        elif not api_key:
            print("API Key 不能为空。", file=out)
    if not api_key:
        return "", "", "", None
    settings = ai_setup.Settings(base_url=base_url, model=model, api_key=api_key)
    test_now = input_fn("是否现在联网验证模型连通性？ [y/N]  ").strip().lower() in {"y", "yes"}
    saved_ok = False
    if test_now and store is not None:
        saved_ok = ai_setup.test_and_save(store, settings) is not None
    if not saved_ok and store is not None:
        try:
            store.set_secret(ai_setup.SECRET, json.dumps(asdict(settings)))
        except (OSError, ValueError):
            pass
    return provider_name, base_url, model, api_key


def _run_plan_check(profile_path: Path, *, out: TextIO) -> tuple[bool, str | None]:
    try:
        plan = deployer.build_deployment_plan(profile_path)
        print(
            f"\n✓ 部署预检通过（deploy plan 就绪，已验证 {len(plan.plugins)} 个插件，指纹 {plan.fingerprint[:12]}）",
            file=out,
        )
        return True, None
    except (DeploymentError, ValueError, OSError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(f"\n! 部署预检未完全通过（[{code}] {exc}），已按安全草稿保存。", file=out)
        if code == "plugin_path_missing":
            print("  提示：旧配置中的插件目录不存在；重跑向导选 2 并按 0 可自动刷新为当前本地插件目录。", file=out)
        return False, f"{code}: {exc}"


def _wizard_state_path(root: Path) -> Path:
    return root / "state" / "real-wizard.json"


def _probe_ros1_interactive(
    robot_launch: Path | str | None,
    *,
    adaptation: Mapping[str, Any] | None,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> tuple[Any, dict[str, Any] | None]:
    print("\n步骤 3/6　检查本机硬件与 ROS 1 信号…", file=out, flush=True)
    snap = None
    adapt = dict(adaptation) if adaptation is not None else None
    while True:
        snap = check_vehicle_hardware(sample_sensors=False)
        if adapt is None:
            adapt = adapt_vehicle_inputs()
        write_vehicle_adaptation(adapt, out=out)
        probed = probe_real_draft_inputs(snapshot=snap, adaptation=adapt, probe_frames=False)
        if probed["ros1_online"] and adapt.get("bindings"):
            break
        if adaptation is not None:
            break
        if robot_launch:
            print(
                f"\n若小车已通电并确认安全静止，可另开终端运行：\n  roslaunch {robot_launch}",
                file=out,
            )
        retry = _ask_choice(
            "启动后输入 R 立即自动识别真实话题；或输入 C 先按默认参数继续配置 [C]  ",
            {"r", "c"}, default="c", input_fn=input_fn, out=out,
        )
        if retry == "c":
            break
        adapt = None
    return snap, adapt


def _prompt_map_or_exploration(
    maps_dir: Path,
    *,
    search_roots: tuple[Path, ...] | None,
    assets_dir: Path,
    input_fn: Callable[[str], str],
    out: TextIO,
) -> tuple[Path | None, bool]:
    print(
        f"\n标准地图目录：{maps_dir}\n"
        "  （手动拷入的地图、或自主建图获得的地图，统一存放在此目录；暂无地图可直接回车跳过）",
        file=out,
    )
    maps = discover_map_candidates(search_roots=search_roots, assets_root=assets_dir)
    map_file = _ask_file_choice(
        title="请选择建图后的地图 .yaml 文件：",
        candidates=maps, allow_skip=True, input_fn=input_fn, out=out,
    )
    if map_file is not None:
        return _import_map_bundle(map_file, maps_dir, input_fn=input_fn, out=out), False
    use_explore = (
        input_fn(
            "当前未指定静态地图，是否启用实机无图自主探索建图模式 (exploration-explore-lite，建图后自动存至上述 maps/)？ [y/N]  "
        ).strip().lower()
        in {"y", "yes"}
    )
    return None, use_explore


def _compact_adaptation_state(adapt: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(adapt, Mapping):
        return None
    compact: dict[str, Any] = {}
    for key in ("ros_distro", "setup_files", "bindings"):
        if key in adapt:
            compact[key] = adapt[key]
    return compact or None


def _finalize_wizard_bundle(
    *,
    root: Path,
    assets_dir: Path,
    maps_dir: Path,
    target_dir: Path,
    state_file: Path,
    robot_id: str,
    include_formation: bool,
    include_exploration: bool = False,
    robot_launch: str | Path | None,
    map_file: str | Path | None,
    footprint: list[list[float]] | None,
    v_max: float,
    w_max: float,
    dwa_extra: Mapping[str, Any] | None = None,
    provider_name: str,
    provider_base_url: str,
    provider_model: str,
    provider_api_key: str | None,
    prev_runtime_env_path: str | None = None,
    snap: Any = None,
    adapt: dict[str, Any] | None = None,
    updated_fields: list[str] | None = None,
    out: TextIO,
) -> dict[str, Any]:
    print("\n步骤 6/6　正在写入全套实机配置文件并执行部署预检…", file=out, flush=True)
    extra_kin = dict(dwa_extra or {})
    draft = generate_real_robot_draft(
        runtime_root=root,
        assets_root=assets_dir,
        output_dir=target_dir,
        robot_id=robot_id,
        include_formation=include_formation,
        formation_enabled=include_formation,
        include_exploration=include_exploration,
        robot_launch=robot_launch,
        map_file=map_file,
        footprint=footprint,
        max_linear_velocity=v_max,
        min_translational_velocity=float(extra_kin.get("min_translational_velocity", min(0.10, v_max))),
        max_angular_velocity=w_max,
        min_angular_velocity=float(extra_kin.get("min_angular_velocity", min(0.20, w_max))),
        max_linear_acceleration=float(extra_kin.get("max_linear_acceleration", 1.00)),
        max_angular_acceleration=float(extra_kin.get("max_angular_acceleration", 3.50)),
        allow_reverse=bool(extra_kin.get("allow_reverse", False)),
        provider_name=provider_name,
        provider_base_url=provider_base_url,
        provider_model=provider_model,
        provider_api_key=provider_api_key,
        snapshot=snap,
        adaptation=adapt,
        probe_frames=True,
    )
    profile_path = Path(draft["profile_path"])
    plan_ok, plan_error = _run_plan_check(profile_path, out=out)

    runtime_env_path = draft["runtime_env_path"]
    if runtime_env_path is None and prev_runtime_env_path and Path(prev_runtime_env_path).is_file():
        runtime_env_path = prev_runtime_env_path

    state_payload: dict[str, Any] = {
        "schema_version": 1,
        "robot_id": robot_id,
        "assets_root": str(assets_dir),
        "profile_path": draft["profile_path"],
        "ros1_config_path": draft["ros1_config_path"],
        "checklist_path": draft["checklist_path"],
        "runtime_env_path": runtime_env_path,
        "robot_launch": str(robot_launch) if robot_launch else None,
        "map_file": str(map_file) if map_file else None,
        "footprint": footprint,
        "max_linear_velocity": v_max,
        "max_angular_velocity": w_max,
        "dwa_extra": extra_kin,
        "include_formation": include_formation,
        "include_exploration": include_exploration,
        "provider_name": provider_name,
        "provider_base_url": provider_base_url,
        "provider_model": provider_model,
        "reused": False,
        "plan_ok": plan_ok,
        "plan_error": plan_error,
        "vehicle_adaptation": adapt,
    }
    if updated_fields is not None:
        state_payload["updated_fields"] = updated_fields

    persisted = {k: v for k, v in state_payload.items() if k != "vehicle_adaptation"}
    compact_adapt = _compact_adaptation_state(adapt)
    if compact_adapt is not None:
        persisted["saved_adaptation"] = compact_adapt
    _ensure_private_dir(root / "state")
    _atomic_write_text(state_file, json.dumps(persisted, ensure_ascii=False, indent=2))

    print(
        f"\n实车配置已完成保存：{profile_path}"
        f"\n标准底层启动文件：{robot_launch}"
        f"\n标准地图存放目录：{maps_dir}"
        f"\n安全状态：dry_run = true，profile_reviewed = false（不会未经安全验收驱动真车）。",
        file=out,
    )
    return state_payload


def _load_existing_context(
    prev: Mapping[str, Any],
    existing_profile: Path,
    *,
    assets_dir: Path,
) -> dict[str, Any]:
    toml_raw: dict[str, Any] = {}
    try:
        toml_raw = tomllib.loads(existing_profile.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, ValueError):
        toml_raw = {}
    deployment = toml_raw.get("deployment", {}) if isinstance(toml_raw, Mapping) else {}
    bindings = deployment.get("bindings", {}) if isinstance(deployment, Mapping) else {}
    nav = bindings.get("navigation", {}) if isinstance(bindings, Mapping) else {}
    launch_tbl = deployment.get("launch", {}) if isinstance(deployment, Mapping) else {}
    provider_tbl = toml_raw.get("provider", {}) if isinstance(toml_raw, Mapping) else {}
    plugins_tbl = toml_raw.get("plugins", {}) if isinstance(toml_raw, Mapping) else {}
    selected = plugins_tbl.get("selected", []) if isinstance(plugins_tbl, Mapping) else []

    robot_id = _sanitize_robot_id(str(prev.get("robot_id") or toml_raw.get("robot", {}).get("id") or "wheeltec-01"))
    robot_launch = prev.get("robot_launch") or (launch_tbl.get("robot_launch") if isinstance(launch_tbl, Mapping) else None)
    map_file = prev.get("map_file")
    if map_file is None and isinstance(nav, Mapping):
        raw_map = nav.get("map_file")
        if isinstance(raw_map, str) and raw_map.strip():
            default_placeholder = str(assets_dir / "maps" / "site.yaml")
            if raw_map not in {default_placeholder, "/opt/firebot/maps/site.yaml"} or Path(raw_map).is_file():
                map_file = raw_map

    footprint = prev.get("footprint")
    if footprint is None and isinstance(nav, Mapping) and isinstance(nav.get("footprint"), list):
        footprint = nav["footprint"]
    if footprint is None:
        footprint = [[-0.225, -0.19], [-0.225, 0.19], [0.225, 0.19], [0.225, -0.19]]

    v_max = prev.get("max_linear_velocity")
    if v_max is None and isinstance(nav, Mapping):
        v_max = nav.get("max_linear_velocity")
    w_max = prev.get("max_angular_velocity")
    if w_max is None and isinstance(nav, Mapping):
        w_max = nav.get("max_angular_velocity")

    include_formation = prev.get("include_formation")
    if include_formation is None and isinstance(selected, list):
        include_formation = "fireclaw.formation.abc-swarm" in selected

    include_exploration = prev.get("include_exploration")
    if include_exploration is None and isinstance(selected, list):
        include_exploration = "fireclaw.exploration.explore-lite" in selected
    if map_file is not None:
        include_exploration = False

    return {
        "robot_id": robot_id,
        "robot_launch": robot_launch,
        "map_file": map_file,
        "footprint": footprint,
        "max_linear_velocity": float(v_max) if isinstance(v_max, (int, float)) else 0.30,
        "max_angular_velocity": float(w_max) if isinstance(w_max, (int, float)) else 0.40,
        "dwa_extra": dict(prev.get("dwa_extra")) if isinstance(prev.get("dwa_extra"), Mapping) else {
            "min_translational_velocity": float(nav.get("min_translational_velocity", 0.10)) if isinstance(nav, Mapping) else 0.10,
            "min_angular_velocity": float(nav.get("min_angular_velocity", 0.20)) if isinstance(nav, Mapping) else 0.20,
            "max_linear_acceleration": float(nav.get("max_linear_acceleration", 1.00)) if isinstance(nav, Mapping) else 1.00,
            "max_angular_acceleration": float(nav.get("max_angular_acceleration", 3.50)) if isinstance(nav, Mapping) else 3.50,
            "allow_reverse": bool(nav.get("allow_reverse", False)) if isinstance(nav, Mapping) else False,
        },
        "include_formation": bool(include_formation),
        "include_exploration": bool(include_exploration),
        "provider_name": str(prev.get("provider_name") or (provider_tbl.get("name") if isinstance(provider_tbl, Mapping) else "") or ""),
        "provider_base_url": str(prev.get("provider_base_url") or (provider_tbl.get("base_url") if isinstance(provider_tbl, Mapping) else "") or ""),
        "provider_model": str(prev.get("provider_model") or (provider_tbl.get("model") if isinstance(provider_tbl, Mapping) else "") or ""),
        "runtime_env_path": prev.get("runtime_env_path"),
        "saved_adaptation": prev.get("saved_adaptation") if isinstance(prev.get("saved_adaptation"), dict) else None,
        "nav_bindings": dict(nav) if isinstance(nav, Mapping) else {},
    }


def _print_existing_overview(ctx: Mapping[str, Any], *, out: TextIO) -> None:
    launch_val = ctx.get("robot_launch")
    launch_note = f"{launch_val}" if launch_val else "未设置"
    if launch_val and not Path(str(launch_val)).is_file():
        launch_note += "（文件不存在）"

    map_val = ctx.get("map_file")
    if ctx.get("include_exploration"):
        map_note = "无图自主探索建图模式 (exploration-explore-lite)"
    else:
        map_note = f"{map_val}" if map_val else "未设置（默认占位）"
        if map_val and not Path(str(map_val)).is_file():
            map_note += "（文件不存在）"

    nav = ctx.get("nav_bindings", {})
    if isinstance(ctx.get("saved_adaptation"), Mapping) and ctx["saved_adaptation"].get("bindings"):
        ros_note = f"已识别 ({nav.get('scan_topic', '/scan')}, {nav.get('odom_topic', '/odom')}, {nav.get('cmd_vel_topic', '/cmd_vel')})"
    elif nav:
        ros_note = f"当前配置 ({nav.get('scan_topic', '/scan')}, {nav.get('odom_topic', '/odom')}, {nav.get('cmd_vel_topic', '/cmd_vel')})"
    else:
        ros_note = "默认占位"

    fp = ctx.get("footprint") or []
    fp_note = f"线速度 {ctx.get('max_linear_velocity')} m/s，角速度 {ctx.get('max_angular_velocity')} rad/s"
    if len(fp) >= 4:
        fp_note = f"轮廓 {len(fp)} 点，" + fp_note
    ai_note = ctx.get("provider_model") or "未设置"
    form_note = "已启用" if ctx.get("include_formation") else "未启用"

    print(
        f"\n检测到本机已配置过实车：{ctx['robot_id']}"
        f"\n  1. 底层启动文件 : {launch_note}"
        f"\n  2. ROS 1 话题   : {ros_note}"
        f"\n  3. 尺寸与限速   : {fp_note}"
        f"\n  4. 场地地图     : {map_note}"
        f"\n  5. 多车编队     : {form_note}"
        f"\n  6. AI 模型      : {ai_note}",
        file=out,
    )


def _edit_existing_wizard_config(
    *,
    prev: Mapping[str, Any],
    existing_profile: Path,
    root: Path,
    assets_dir: Path,
    maps_dir: Path,
    state_file: Path,
    search_roots: tuple[Path, ...] | None,
    adaptation: Mapping[str, Any] | None,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str] | None,
    out: TextIO,
) -> dict[str, Any]:
    ctx = _load_existing_context(prev, existing_profile, assets_dir=assets_dir)
    target_dir = existing_profile.parent
    snap = None
    adapt = dict(adaptation) if adaptation is not None else ctx.get("saved_adaptation")
    provider_api_key: str | None = None
    edited_fields: set[str] = set()

    while True:
        print(
            "\n可单独修改或补全以下项目（其余配置自动保留）："
            "\n  1. 底层启动文件 (robot_base.launch)"
            "\n  2. 重新探测 ROS 1 硬件与话题"
            "\n  3. 底盘尺寸与限速"
            "\n  4. 场地地图 / 无图自主建图模式"
            "\n  5. 多车编队插件开关"
            "\n  6. AI 模型与 API Key"
            "\n  0. 保存修改并执行部署预检（同步刷新插件目录与配置文件） [0]"
            "\n  Q. 取消本次修改直接退出",
            file=out,
        )
        pick = _ask_choice(
            "请选择要修改的编号 [0]  ",
            {"0", "1", "2", "3", "4", "5", "6", "q"},
            default="0",
            input_fn=input_fn,
            out=out,
        )
        if pick == "q":
            if edited_fields:
                confirm_discard = input_fn("检测到有尚未保存的修改，确定放弃吗？（回车返回菜单继续保存 [N]）  ").strip().lower()
                if confirm_discard not in {"y", "yes"}:
                    continue
            print("已取消修改，保留原有配置。", file=out)
            return {**prev, "status": "wizard_edit_cancelled", "reused": True}
        if pick == "0":
            return _finalize_wizard_bundle(
                root=root,
                assets_dir=assets_dir,
                maps_dir=maps_dir,
                target_dir=target_dir,
                state_file=state_file,
                robot_id=ctx["robot_id"],
                include_formation=ctx["include_formation"],
                include_exploration=ctx["include_exploration"],
                robot_launch=ctx["robot_launch"],
                map_file=ctx["map_file"],
                footprint=ctx["footprint"],
                v_max=ctx["max_linear_velocity"],
                w_max=ctx["max_angular_velocity"],
                dwa_extra=ctx.get("dwa_extra"),
                provider_name=ctx["provider_name"],
                provider_base_url=ctx["provider_base_url"],
                provider_model=ctx["provider_model"],
                provider_api_key=provider_api_key,
                prev_runtime_env_path=ctx.get("runtime_env_path"),
                snap=snap,
                adapt=adapt,
                updated_fields=sorted(edited_fields),
                out=out,
            )
        if pick == "1":
            ctx["robot_launch"] = str(
                _prompt_robot_base_launch(assets_dir, search_roots=search_roots, input_fn=input_fn, out=out)
            )
            edited_fields.add("robot_launch")
        elif pick == "2":
            snap, adapt = _probe_ros1_interactive(
                ctx.get("robot_launch"), adaptation=adaptation, input_fn=input_fn, out=out,
            )
            edited_fields.add("ros1_topics")
        elif pick == "3":
            ctx["footprint"], ctx["max_linear_velocity"], ctx["max_angular_velocity"], ctx["dwa_extra"] = _prompt_chassis(input_fn, out)
            edited_fields.add("chassis")
        elif pick == "4":
            chosen_map, use_explore = _prompt_map_or_exploration(
                maps_dir, search_roots=search_roots, assets_dir=assets_dir, input_fn=input_fn, out=out,
            )
            ctx["map_file"] = str(chosen_map) if chosen_map is not None else None
            ctx["include_exploration"] = use_explore
            edited_fields.add("map_file")
        elif pick == "5":
            ctx["include_formation"] = (
                input_fn("是否同时启用多车编队协同插件 (formation-abc-swarm)？ [y/N]  ").strip().lower() in {"y", "yes"}
            )
            edited_fields.add("include_formation")
        elif pick == "6":
            p_name, p_url, p_model, p_key = _prompt_ai_settings(
                root, input_fn=input_fn, secret_fn=secret_fn, out=out,
            )
            ctx["provider_name"] = p_name
            ctx["provider_base_url"] = p_url
            ctx["provider_model"] = p_model
            if p_key is not None:
                provider_api_key = p_key
            edited_fields.add("ai_settings")


def run_real_robot_wizard(
    *,
    runtime_root: str | Path | None = None,
    assets_root: str | Path | None = None,
    out: TextIO,
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] | None = None,
    search_roots: tuple[Path, ...] | None = None,
    adaptation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the 6-step guided setup wizard for real robots without prompting for TOML edits."""
    root = resolve_fireclaw_runtime_root(configured=runtime_root)
    assets_dir = resolve_fireclaw_assets_root(configured=assets_root, runtime_root=root)
    _ensure_visible_dir(assets_dir)
    maps_dir = _ensure_visible_dir(assets_dir / "maps")
    state_file = _wizard_state_path(root)
    if state_file.is_file() and not state_file.is_symlink():
        try:
            prev = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = None
        if isinstance(prev, Mapping) and isinstance(prev.get("profile_path"), str):
            existing_profile = Path(prev["profile_path"])
            if existing_profile.is_file():
                ctx = _load_existing_context(prev, existing_profile, assets_dir=assets_dir)
                _print_existing_overview(ctx, out=out)
                reuse_pick = _ask_choice(
                    "1. 直接沿用并执行部署检查 [1]  2. 只修改或补全其中几项  3. 全部重新走一遍配置向导  ",
                    {"1", "2", "3"}, default="1", input_fn=input_fn, out=out,
                )
                if reuse_pick == "1":
                    plan_ok, plan_error = _run_plan_check(existing_profile, out=out)
                    return {
                        **prev,
                        "status": "wizard_reused",
                        "reused": True,
                        "plan_ok": plan_ok,
                        "plan_error": plan_error,
                    }
                if reuse_pick == "2":
                    return _edit_existing_wizard_config(
                        prev=prev,
                        existing_profile=existing_profile,
                        root=root,
                        assets_dir=assets_dir,
                        maps_dir=maps_dir,
                        state_file=state_file,
                        search_roots=search_roots,
                        adaptation=adaptation,
                        input_fn=input_fn,
                        secret_fn=secret_fn,
                        out=out,
                    )

    print("\n=== FireClaw 实车安装与配置向导（白话引导，默认安全只读 dry_run = true） ===", file=out)

    # Step 1/6: Identity
    print("\n步骤 1/6　设置小车名称/编号", file=out)
    raw_id = input_fn("小车名称/编号 [默认 wheeltec-01]  ").strip() or "wheeltec-01"
    robot_id = _sanitize_robot_id(raw_id)
    target_dir = _ensure_private_dir(
        _ensure_private_dir(_ensure_private_dir(root) / "real") / robot_id
    )

    # Step 2/6: Prepare pure-hardware robot_base.launch in the standard assets/launch directory
    robot_launch = _prompt_robot_base_launch(
        assets_dir, search_roots=search_roots, input_fn=input_fn, out=out,
    )

    # Step 3/6: Hardware & ROS1 detection (with exact roslaunch tip when offline)
    snap, adapt = _probe_ros1_interactive(
        robot_launch, adaptation=adaptation, input_fn=input_fn, out=out,
    )

    # Step 4/6: Chassis size preset, speed limits, map/exploration & formation
    print("\n步骤 4/6　设置底盘尺寸、限速、地图与协同能力", file=out)
    footprint, v_max, w_max, dwa_extra = _prompt_chassis(input_fn, out)
    map_file, include_exploration = _prompt_map_or_exploration(
        maps_dir, search_roots=search_roots, assets_dir=assets_dir, input_fn=input_fn, out=out,
    )
    include_formation = input_fn("是否同时启用多车编队协同插件 (formation-abc-swarm)？ [y/N]  ").strip().lower() in {"y", "yes"}

    # Step 5/6: AI provider & API Key
    provider_name, base_url, model, api_key = _prompt_ai_settings(
        root, input_fn=input_fn, secret_fn=secret_fn, out=out,
    )

    # Step 6/6: Write full bundle & validate with build_deployment_plan
    return _finalize_wizard_bundle(
        root=root,
        assets_dir=assets_dir,
        maps_dir=maps_dir,
        target_dir=target_dir,
        state_file=state_file,
        robot_id=robot_id,
        include_formation=include_formation,
        include_exploration=include_exploration,
        robot_launch=robot_launch,
        map_file=map_file,
        footprint=footprint,
        v_max=v_max,
        w_max=w_max,
        dwa_extra=dwa_extra,
        provider_name=provider_name,
        provider_base_url=base_url,
        provider_model=model,
        provider_api_key=api_key,
        snap=snap,
        adapt=adapt,
        out=out,
    )
