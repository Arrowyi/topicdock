#!/usr/bin/env python3
"""TopicDock 跨客户端安装脚本（registry 驱动）。

`adapters.ADAPTER_REGISTRY` 是客户端元数据的单一事实源；本文件负责：
解析 `--client`（单值 / 逗号列表 / `auto` / `all`）、构建安装上下文、
编排安装/升级/卸载、维护 `<state_dir>/managed-hooks.json`、执行白名单水位 GC、
建立 `td` 软链，并在无 `--dest` 时初始化全局库。

客户端契约（路径定义见 `adapters/`；共 7 个客户端）：
- claude   → ~/.claude/skills/topicdock   + ~/.claude/commands/topicdock.md + <cwd>/CLAUDE.md
- opencode → ~/.config/opencode/skills/topicdock + 命令模板 + <cwd>/AGENTS.md（agents_md 组）
- cursor   → ~/.cursor/skills/topicdock   + 用户全局 ~/.cursor/rules/topicdock.mdc（`alwaysApply: true`；
             遗留 cursor 自有 <cwd>/AGENTS.md 块自动迁移；遗留命令清理）
- codex    → <cwd>/.agents/skills/topicdock + <cwd>/AGENTS.md（agents_md 组，现仅 opencode + codex）
- trae     → ~/.trae/skills/topicdock     + 命令模板 + <cwd>/.trae/rules/topicdock.md（trae_rules 组）
             + ~/.trae/hooks.json（SessionStart + UserPromptSubmit）
- trae-cn  → 同 trae，根为 ~/.trae-cn
- grok     → ~/.grok/skills/topicdock     + ~/.grok/rules/topicdock.md（cursor 规则存在且 Grok CLI
             `[compat.cursor] rules` 确认启用时跳过/去重）

- `--dest <dir>` 完整重定向：技能 `<dir>/topicdock`、命令 `<dir>/<client>/commands/`、
  钩子 `<dir>/<client>/hooks.json`（指向 `<dir>/topicdock/scripts/topicdock_hook.py`）、
  清单 `<dir>/managed-hooks.json`；真实 HOME 不被触碰、跳过全局库初始化。
  全局规则落 `<dir>/<client>/rules/`（`cursor/rules/topicdock.mdc`、`grok/rules/topicdock.md`，
  grok 配置读取 `<dir>/grok/config.toml`），共享项目规则落 `<dir>/rules/`。
- 技能目录同时复制 `topicdock.py` 与独立钩子 `topicdock_hook.py`（引擎保留 0o755）。
- 钩子接线同意：显式 `--client` 安装默认接线，`--no-hooks` 关闭；`--upgrade-only`
  保留既有钩子状态（绝不静默新增，并提示 `--with-hooks`）。
- 清单维护与 GC 均 fail-open：OSError 降级为一行提示，退出码不变。
- `--verify` 除 doctor --json 外还检查已装客户端的全局规则文件（cursor/grok）。
- 退出码 0 成功 / 1 目标不可写 / 2 参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from adapters import ADAPTER_REGISTRY, CLIENT_NAMES  # noqa: E402
from adapters.base import (  # noqa: E402
    SENTINEL_BEGIN,
    SENTINEL_END,
    InstallContext,
)

_CLIENT_NAMES = CLIENT_NAMES
# 兼容旧属性名（外部脚本可能读取）；值由注册表派生，不再硬编码。
CLIENTS = tuple(_CLIENT_NAMES)

_SKILL_MD = _REPO_ROOT / "SKILL.md"
_REFERENCES_DIR = _REPO_ROOT / "references"
_ENGINE = _REPO_ROOT / "scripts" / "topicdock.py"
_HOOK_SCRIPT = _REPO_ROOT / "scripts" / "topicdock_hook.py"
_BUILD = _REPO_ROOT / "scripts" / "build.py"
_TEMPLATE = _REPO_ROOT / "scripts" / "templates" / "topicdock-command.md"

EXIT_OK = 0
EXIT_UNWRITABLE = 1
EXIT_USAGE = 2

_EXIT_CODE_LINE = (
    "td exit codes: 0=OK / 1=ERROR / 2=USAGE_ERROR / 3=UNINITIALIZED_STORE / "
    "4=STALE_BASE / 5=NOT_FOUND / 6=SCHEMA_VERSION / 7=INVALID_INPUT(incl. UNDO_BLOCKED)"
)

_WATERMARK_FILE_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json$")
_WATERMARK_LOCK_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json\.lock$")
_WATERMARK_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
_WATERMARK_MAX_FILES = 200
_METRICS_FILE_NAME = "recorder-metrics.json"
_MANAGED_HOOKS_FILE_NAME = "managed-hooks.json"


class Unwritable(Exception):
    """目标不可写 → 退出码 1。"""


class UsageError(Exception):
    """参数/选择错误 → 退出码 2。"""


# ---------- 状态根 / 水位目录 / GC（与引擎、独立钩子同口径） ----------


def resolve_state_dir() -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/topicdock`（固定根，不受水位目录覆盖影响）。"""
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "topicdock"


def resolve_watermark_dir() -> Path:
    """`${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}`。"""
    override = os.environ.get("TOPICDOCK_WATERMARK_DIR") or ""
    if override:
        return Path(override).expanduser()
    return resolve_state_dir() / "watermarks"


def _gc_watermarks(state_dir=None, watermark_dir=None, now=None) -> dict:
    """白名单 GC：仅 `^[a-z0-9-]+-[0-9a-f]{16}\\.json$` 及其 `.lock`。

    阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。绝不触碰
    `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    state_root = Path(state_dir) if state_dir is not None else resolve_state_dir()
    wm_root = Path(watermark_dir) if watermark_dir is not None else resolve_watermark_dir()
    now_ts = time.time() if now is None else float(now)
    removed = 0
    try:
        entries = list(wm_root.iterdir())
    except OSError:
        return {"removed": 0, "kept": 0}
    watermarks: list = []
    for path in entries:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        name = path.name
        if name in (_MANAGED_HOOKS_FILE_NAME, _METRICS_FILE_NAME):
            continue
        if _WATERMARK_FILE_RE.fullmatch(name) is not None:
            try:
                watermarks.append((path.stat().st_mtime, path))
            except OSError:
                continue
        elif _WATERMARK_LOCK_RE.fullmatch(name) is not None:
            try:
                if now_ts - path.stat().st_mtime > _WATERMARK_MAX_AGE_SECONDS:
                    path.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    kept: list = []
    for mtime, path in watermarks:
        if now_ts - mtime > _WATERMARK_MAX_AGE_SECONDS:
            try:
                path.unlink(missing_ok=True)
                path.with_name(path.name + ".lock").unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        else:
            kept.append((mtime, path))
    kept.sort(key=lambda item: (item[0], item[1].name))
    while len(kept) > _WATERMARK_MAX_FILES:
        _mtime, path = kept.pop(0)
        try:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".lock").unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return {"removed": removed, "kept": len(kept)}


# ---------- 守则块（保留 install.py 模块属性契约） ----------


def _wakeup_rules() -> list[str]:
    """Extract the 3 resident wakeup rules from SKILL.md (single source of truth)."""
    try:
        text = _SKILL_MD.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(
            f"Cannot read {_SKILL_MD}: {exc}; cannot extract the 3 resident wakeup rules."
        ) from exc
    prefixes = (
        "- **TopicDock Read (Mount)**:",
        "- **TopicDock Trace (Lineage)**:",
        "- **TopicDock Write (Distill)**:",
    )
    rules = []
    for line in text.splitlines():
        if line.startswith(prefixes):
            rules.append(line)
    if len(rules) != 3:
        raise SystemExit(
            f"Failed to extract exactly 3 resident wakeup rules from {_SKILL_MD} "
            f"(found {len(rules)}); check the anchor prefixes."
        )
    return rules


def _guideline_block(engine_path: Path) -> str:
    """Full guideline block: 3 wakeup rules + one td invoke line + one exit-code line."""
    rules = _wakeup_rules()
    lines = [
        SENTINEL_BEGIN,
        "## TopicDock Resident Rules (auto-injected by scripts/install.py; do not edit manually)",
        *rules,
        (
            f"- **Invoke**: `python3 {engine_path} <subcommand> …` (alias `td`); "
            "see skill `references/cli-contract.md` for the 14 top-level subcommands + 7 `td k` subcommands and JSON payload/output contracts."
        ),
        f"- **Exit codes**: {_EXIT_CODE_LINE}",
        SENTINEL_END,
    ]
    return "\n".join(lines) + "\n"


# ---------- 构建 / 全局库 / td 软链 ----------


def _ensure_engine() -> None:
    """构建产物缺失时以本文件解释器自动运行 scripts/build.py。"""
    if _ENGINE.is_file():
        return
    subprocess.run([sys.executable, str(_BUILD)], check=True)
    if not _ENGINE.is_file():
        raise SystemExit("构建产物 scripts/topicdock.py 生成失败")


def _init_global_store(engine_path: Path, notes: list[str]) -> None:
    """以本次已装引擎副本执行 `init --scope global`（幂等，失败降级为提示）。"""
    try:
        proc = subprocess.run(
            [sys.executable, str(engine_path), "init", "--scope", "global"],
            capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        notes.append(
            f"提示: 自动初始化全局库失败（{exc}）；首次使用前请手动运行 "
            f"python3 {engine_path} init --scope global"
        )
        return
    if proc.returncode == 0:
        notes.append(f"已初始化全局库：{Path.home() / '.topicdock'}")
        return
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    suffix = f"（{detail[-1]}）" if detail else ""
    notes.append(
        f"提示: 自动初始化全局库失败{suffix}；首次使用前请手动运行 "
        f"python3 {engine_path} init --scope global"
    )


def _ensure_td_symlink(engine_targets: list[Path], notes: list[str]) -> None:
    """~/.local/bin 可写时建 `td` 符号链接；否则打印 alias 指引一行。"""
    candidates = [target for target in engine_targets if target.is_file()]
    if not candidates:
        return
    target = candidates[0]
    bin_dir = Path.home() / ".local" / "bin"
    link = bin_dir / "td"
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            try:
                resolves_to_topicdock = any(
                    link.resolve() == candidate.resolve() for candidate in candidates
                )
            except OSError:
                resolves_to_topicdock = False
            if not resolves_to_topicdock:
                notes.append(
                    f"提示: {link} 已存在且不指向 TopicDock，未接管；"
                    f"请手动添加别名: alias td='python3 {target}'"
                )
                return
        elif link.exists():
            notes.append(
                f"提示: {link} 已存在（非符号链接），未接管；"
                f"请手动添加别名: alias td='python3 {target}'"
            )
            return
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(target, link)
    except OSError as exc:
        notes.append(f"提示: 无法建立 {link}（{exc}）；请手动添加别名: alias td='python3 {target}'")


def _td_symlink_points_to_topicdock() -> bool:
    link = Path.home() / ".local" / "bin" / "td"
    if not link.is_symlink():
        return False
    try:
        return "topicdock" in str(Path(os.readlink(link)))
    except OSError:
        return False


def _remove_td_symlink(notes: list[str]) -> None:
    link = Path.home() / ".local" / "bin" / "td"
    try:
        if _td_symlink_points_to_topicdock():
            link.unlink()
    except OSError as exc:
        notes.append(f"提示: 无法移除 {link}: {exc}")


# ---------- 安装清单（fail-open） ----------


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _manifest_path(ctx: InstallContext) -> Path:
    if ctx.dest is not None:
        return ctx.dest / _MANAGED_HOOKS_FILE_NAME
    return resolve_state_dir() / _MANAGED_HOOKS_FILE_NAME


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"v": 1, "hooks": []}
    if not isinstance(data, dict):
        return {"v": 1, "hooks": []}
    entries = data.get("hooks")
    if not isinstance(entries, list):
        entries = []
    return {"v": 1, "hooks": entries}


def _save_manifest(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _manifest_upsert(ctx: InstallContext, wired: list, notes: list[str]) -> None:
    path = _manifest_path(ctx)
    if not wired and not path.is_file():
        return  # 无钩子客户端不创建空清单
    try:
        data = _load_manifest(path)
        replaced = {client for client, _skill_dir in wired}
        entries = [
            entry
            for entry in data["hooks"]
            if not (isinstance(entry, dict) and entry.get("client") in replaced)
        ]
        installed_at = _utc_now()
        for client, skill_dir in wired:
            adapter = ADAPTER_REGISTRY[client]
            entries.append(
                {
                    "client": client,
                    "config_path": str(adapter.hooks_config_path(ctx)),
                    "hook_script_path": str(skill_dir / "scripts" / "topicdock_hook.py"),
                    "installed_at": installed_at,
                }
            )
        data["v"] = 1
        data["hooks"] = entries
        _save_manifest(path, data)
    except (OSError, ValueError) as exc:
        notes.append(f"提示: 无法写入安装清单 {path}（{exc}）；安装已完成，退出码不变。")


def _manifest_remove(ctx: InstallContext, clients, notes: list[str]) -> None:
    path = _manifest_path(ctx)
    try:
        if not path.is_file():
            return
        data = _load_manifest(path)
        removed = set(clients)
        before = len(data["hooks"])
        data["hooks"] = [
            entry
            for entry in data["hooks"]
            if not (isinstance(entry, dict) and entry.get("client") in removed)
        ]
        if len(data["hooks"]) == before:
            return
        _save_manifest(path, data)
    except (OSError, ValueError) as exc:
        notes.append(f"提示: 无法更新安装清单 {path}（{exc}）；退出码不变。")


def _run_watermark_gc(ctx: InstallContext, notes: list[str]) -> None:
    try:
        _gc_watermarks(state_dir=ctx.state_dir, watermark_dir=ctx.watermark_dir)
    except BaseException as exc:  # noqa: BLE001 - fail-open by contract
        notes.append(f"提示: 水位 GC 跳过（{exc}）；安装已完成，退出码不变。")


# ---------- 上下文 / 选择 ----------


def _build_context(args, notes: list[str], hook_mode: str) -> InstallContext:
    dest = Path(args.dest).expanduser().resolve() if args.dest else None
    state_dir = dest if dest is not None else resolve_state_dir()
    watermark_dir = (dest / "watermarks") if dest is not None else resolve_watermark_dir()
    ctx = InstallContext(
        dest=dest,
        repo_root=_REPO_ROOT,
        skill_md=_SKILL_MD,
        references_dir=_REFERENCES_DIR,
        engine_path=_ENGINE,
        hook_script_source=_HOOK_SCRIPT,
        template_path=_TEMPLATE,
        py_bin=os.path.abspath(sys.executable),
        hook_mode=hook_mode,
        shell=("powershell" if os.name == "nt" else "posix"),
        notes=notes,
        registry=ADAPTER_REGISTRY,
    )
    ctx.state_dir = state_dir
    ctx.watermark_dir = watermark_dir
    return ctx


def _installed_clients(ctx: InstallContext) -> list[str]:
    return [
        name
        for name in _CLIENT_NAMES
        if ADAPTER_REGISTRY[name].detect_topicdock_installed(ctx)
    ]


def _available_clients() -> list[str]:
    return [name for name in _CLIENT_NAMES if ADAPTER_REGISTRY[name].detect_host_installed()]


def _not_installed_message() -> str:
    lines = [
        "未检测到已安装的 TopicDock 客户端。请带 --client 重新安装，例如：",
        "  install.py --client auto",
    ]
    lines.extend(f"  install.py --client {name}" for name in _CLIENT_NAMES)
    return "\n".join(lines)


def _parse_client_list(spec: str) -> list[str]:
    names: list[str] = []
    for raw in str(spec).split(","):
        name = raw.strip()
        if not name:
            continue
        if name not in ADAPTER_REGISTRY:
            raise UsageError(
                f"非法 --client 值: {name}（可选 { ' | '.join(_CLIENT_NAMES) } | auto | all）"
            )
        if name not in names:
            names.append(name)
    if not names:
        raise UsageError("--client 不能为空；请给出客户端名、逗号列表、auto 或 all。")
    return names


def _resolve_selected(spec, ctx: InstallContext, upgrade_only: bool) -> list[str]:
    if spec:
        if spec == "all":
            return list(_CLIENT_NAMES)
        if spec == "auto":
            found = _available_clients()
            if not found:
                raise UsageError(
                    "未检测到任何受支持的客户端（--client auto）；"
                    "请明确指定 --client <name> 或先安装对应客户端。"
                )
            return found
        return _parse_client_list(spec)
    if not upgrade_only:
        raise UsageError("需要 --client <name|逗号列表|auto|all>。")
    installed = _installed_clients(ctx)
    if not installed:
        raise UsageError(_not_installed_message())
    return installed


# ---------- 安装 / 卸载 ----------


def install(args, notes: list[str]) -> int:
    _ensure_engine()
    if args.with_hooks:
        hook_mode = "force"
    elif args.no_hooks:
        hook_mode = "off"
    elif args.upgrade_only:
        hook_mode = "preserve"
    else:
        hook_mode = "force"
    ctx = _build_context(args, notes, hook_mode)
    block_factory = lambda target: _guideline_block(  # noqa: E731
        target / "scripts" / "topicdock.py"
    )
    ctx.block_factory = block_factory
    selected = _resolve_selected(args.client, ctx, args.upgrade_only)
    ctx.selected = tuple(selected)
    engine_targets: list[Path] = []
    wired: list = []
    for client in selected:
        adapter = ADAPTER_REGISTRY[client]
        notes.append(f"→ 安装/升级 {client}")
        try:
            skill_dir, is_wired = adapter.install(ctx, block_factory)
        except OSError as exc:
            raise Unwritable(f"无法安装 {client}: {exc}") from exc
        engine_targets.append(skill_dir / "scripts" / "topicdock.py")
        if is_wired:
            wired.append((client, skill_dir))
    _manifest_upsert(ctx, wired, notes)
    _run_watermark_gc(ctx, notes)
    if ctx.dest is None:
        _ensure_td_symlink(engine_targets, notes)
        if engine_targets:
            _init_global_store(engine_targets[0], notes)
    if args.upgrade_only and not args.with_hooks:
        hook_capable = [
            client for client in selected if ADAPTER_REGISTRY[client].supports_hooks
        ]
        if hook_capable and not wired:
            notes.append(
                "提示: 本次为保留式升级，未改动同步钩子；如需安装/更新钩子请加 --with-hooks。"
            )
    return EXIT_OK


def uninstall(args, notes: list[str]) -> int:
    ctx = _build_context(args, notes, "off")
    ctx.block_factory = lambda target: _guideline_block(  # noqa: E731
        target / "scripts" / "topicdock.py"
    )
    selected = _resolve_selected(args.client, ctx, False)
    ctx.selected = tuple(selected)
    try:
        for client in selected:
            ADAPTER_REGISTRY[client].uninstall(ctx)
    except OSError as exc:
        raise Unwritable(f"卸载失败: {exc}") from exc
    hook_clients = [client for client in selected if ADAPTER_REGISTRY[client].supports_hooks]
    if hook_clients:
        _manifest_remove(ctx, hook_clients, notes)
    if ctx.dest is None:
        _remove_td_symlink(notes)
    return EXIT_OK


def _doctor_engine(engine: Path, dest):
    """对已装引擎跑 `doctor --json`；`--dest` 模式在完全隔离的临时状态上验证。"""
    if dest is None:
        return subprocess.run(
            [sys.executable, str(engine), "doctor", "--json"],
            capture_output=True, text=True,
        )
    base = Path(tempfile.gettempdir()) / "opencode"
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="topicdock-verify-", dir=str(base)))
    try:
        # 关键：HOME / XDG_STATE_HOME / TOPICDOCK_WATERMARK_DIR 全部重定向进
        # 一次性目录，并清空会话环境——否则 doctor 的水位 GC 与 sync_hook 咨询项
        # 会读到真实用户状态（乃至删除真实水位）。
        work_home = tmp / "home"
        work_state = tmp / "state"
        work_watermarks = tmp / "watermarks"
        for path in (work_home, work_state, work_watermarks):
            path.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = str(work_home)
        env["XDG_STATE_HOME"] = str(work_state)
        env["TOPICDOCK_WATERMARK_DIR"] = str(work_watermarks)
        for key in (
            "OPENCODE_SESSION_ID",
            "TOPICDOCK_SESSION_ID",
            "TOPICDOCK_CLIENT",
        ):
            env.pop(key, None)
        init = subprocess.run(
            [sys.executable, str(engine), "init", "--scope", "local"],
            cwd=str(tmp), capture_output=True, text=True, env=env,
        )
        if init.returncode != 0:
            return init
        store = tmp / ".topicdock"
        return subprocess.run(
            [sys.executable, str(engine), "doctor", "--store-dir", str(store), "--json"],
            cwd=str(tmp), capture_output=True, text=True, env=env,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _verify(args, notes: list[str]) -> int:
    ctx = _build_context(args, notes, "off")
    installed = _installed_clients(ctx)
    if not installed:
        notes.append("未检测到已安装的 TopicDock 客户端，无需自检。")
        return EXIT_OK
    failed: list[str] = []
    for client in installed:
        engine = (
            ADAPTER_REGISTRY[client].skills_root(ctx)
            / "topicdock" / "scripts" / "topicdock.py"
        )
        if not engine.is_file():
            failed.append(f"{client}: 未找到已装引擎副本 {engine}")
        else:
            try:
                proc = _doctor_engine(engine, ctx.dest)
            except (OSError, subprocess.SubprocessError) as exc:
                failed.append(f"{client}: 自检启动失败（{exc}）")
            else:
                if proc.returncode != 0:
                    failed.append(f"{client}: doctor --json 非 0（exit {proc.returncode}）")
        # 全局规则文件自检与引擎自检互相独立：两者都报告。
        for detail in ADAPTER_REGISTRY[client].verify_rules(ctx):
            failed.append(f"{client}: {detail}")
    if failed:
        for line in failed:
            sys.stderr.write(f"install: {line}\n")
        return EXIT_UNWRITABLE
    notes.append(f"自检通过（doctor --json exit 0）: {' '.join(installed)}")
    return EXIT_OK


# ---------- CLI ----------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="install",
        description="TopicDock registry-driven multi-client installer/uninstaller",
    )
    parser.add_argument("--client", default=None, help="<name> | comma list | auto | all")
    parser.add_argument("--dest", default=None, help="redirect every installed path under <dir>")
    parser.add_argument("--uninstall", action="store_true", help="reverse cleanup")
    parser.add_argument("--with-hooks", dest="with_hooks", action="store_true",
                        help="wire sync hooks even when preserving on upgrade")
    parser.add_argument("--no-hooks", dest="no_hooks", action="store_true",
                        help="do not wire sync hooks")
    parser.add_argument("--upgrade-only", dest="upgrade_only", action="store_true",
                        help="upgrade already-installed clients, preserving hook state")
    parser.add_argument("--list-clients", action="store_true", help="list registry clients")
    parser.add_argument("--detect-installed", action="store_true", help="list installed clients")
    parser.add_argument("--detect-available", action="store_true", help="list host-available clients")
    parser.add_argument("--verify", action="store_true", help="run doctor against installed copies")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse --help 的 SystemExit(0) 必须保留为成功；参数错误 (2) 原样返回。
        return int(exc.code) if exc.code is not None else EXIT_USAGE

    if args.with_hooks and args.no_hooks:
        sys.stderr.write("install: --with-hooks 与 --no-hooks 不能同时使用\n")
        return EXIT_USAGE

    notes: list[str] = []
    if args.list_clients:
        for name in _CLIENT_NAMES:
            notes.append(name)
        _emit(notes)
        return EXIT_OK
    if args.detect_available:
        _emit(_available_clients())
        return EXIT_OK
    if args.detect_installed:
        ctx = _build_context(args, notes, "off")
        _emit(_installed_clients(ctx))
        return EXIT_OK
    if args.verify:
        code = _verify(args, notes)
        _emit(notes)
        return code

    try:
        code = uninstall(args, notes) if args.uninstall else install(args, notes)
    except UsageError as exc:
        sys.stderr.write(f"install: {exc}\n")
        return EXIT_USAGE
    except Unwritable as exc:
        sys.stderr.write(f"install: {exc}\n")
        return EXIT_UNWRITABLE
    _emit(notes)
    return code


def _emit(notes: list[str]) -> None:
    for note in notes:
        sys.stdout.write(note + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
