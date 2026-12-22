#!/usr/bin/env python3
"""TopicDock / KnowledgeDock 双产品跨客户端安装脚本（registry + ProductSpec 驱动）。

`adapters.ADAPTER_REGISTRY` 是 7 个客户端元数据的单一事实源，`adapters.product.PRODUCT_SPECS`
是两个产品（topicdock / knowledgedock）元数据的单一事实源；本文件负责：
- `--tool topicdock|knowledgedock|all`（默认 `all`；all 先装 knowledgedock，kd 失败即中止，
  绝不触碰 topicdock）；`--uninstall --tool X`；
- 解析 `--client`（单值 / 逗号列表 / `auto` / `all`）、构建安装上下文（绑定单一产品 spec）、
  编排安装/升级/卸载、维护 `<state_dir>/managed-hooks.json`（仅 topicdock 接线钩子）、
  执行白名单水位 GC、建立产品软链（`td` / `kd`）、在无 `--dest` 时初始化全局库；
- 每个产品技能目录写入 `.managed-manifest.json`（路径 + SHA-256），升级按 manifest/SHA 或
  首次升级的精确退役路径 + 哨兵/内容哈希淘汰旧受管文件，绝不删除外来或用户已改文件；
- 产品独立哨兵块（`<!-- topicdock:begin/end -->` / `<!-- knowledgedock:begin/end -->`），
  安装/卸载一个产品时另一产品的哨兵块、技能目录、钩子与软链保持字节不变；
- `--tool topicdock` 单独运行且存在 `~/.topicdock/knowledge/` 但未安装 kd 时输出醒目警告
  （非致命），指向 `--tool all` / `kd migrate-topicdock`。

退出码 0 成功 / 1 目标不可写 / 2 参数错误。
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

from adapters import (  # noqa: E402
    ADAPTER_REGISTRY,
    CLIENT_NAMES,
    INSTALL_TOOL_ORDER,
    PRODUCT_NAMES,
    PRODUCT_SPECS,
)
from adapters.base import InstallContext  # noqa: E402

_CLIENT_NAMES = CLIENT_NAMES
# 兼容旧属性名（外部脚本可能读取）；值由注册表/spec 派生，不再硬编码。
CLIENTS = tuple(_CLIENT_NAMES)

_TD_SPEC = PRODUCT_SPECS["topicdock"]
_KD_SPEC = PRODUCT_SPECS["knowledgedock"]
_SKILL_MD = _TD_SPEC.skill_md
_REFERENCES_DIR = _TD_SPEC.references_dir
_ENGINE = _TD_SPEC.engine_path
_HOOK_SCRIPT = _TD_SPEC.hook_script_source
_TEMPLATE = _TD_SPEC.template_path
_BUILD = _REPO_ROOT / "scripts" / "build.py"

EXIT_OK = 0
EXIT_UNWRITABLE = 1
EXIT_USAGE = 2

_EXIT_CODE_LINE = _TD_SPEC.exit_code_line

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


def _effective_paths(spec) -> dict:
    """产品资产路径；topicdock 绑定模块属性（保留既有 monkeypatch 契约）。"""
    if spec.tool == _TD_SPEC.tool:
        return {
            "skill_md": _SKILL_MD,
            "references_dir": _REFERENCES_DIR,
            "engine_path": _ENGINE,
            "hook_script_source": _HOOK_SCRIPT,
            "template_path": _TEMPLATE,
        }
    return {
        "skill_md": spec.skill_md,
        "references_dir": spec.references_dir,
        "engine_path": spec.engine_path,
        "hook_script_source": spec.hook_script_source,
        "template_path": spec.template_path,
    }


def _resolve_tools(tool_arg: str) -> list:
    if tool_arg == "all":
        return list(INSTALL_TOOL_ORDER)
    if tool_arg not in PRODUCT_SPECS:
        raise UsageError(
            f"非法 --tool 值: {tool_arg}（可选 topicdock | knowledgedock | all）"
        )
    return [tool_arg]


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


def _wakeup_rules(spec=None) -> list:
    """Extract the 3 resident wakeup rules from the product's SKILL.md."""
    spec = spec or _TD_SPEC
    skill_md = _effective_paths(spec)["skill_md"]
    try:
        text = Path(skill_md).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(
            f"Cannot read {skill_md}: {exc}; cannot extract the 3 resident wakeup rules."
        ) from exc
    prefixes = spec.wakeup_anchors
    rules = []
    for line in text.splitlines():
        if line.startswith(prefixes):
            rules.append(line)
    if len(rules) != 3:
        raise SystemExit(
            f"Failed to extract exactly 3 resident wakeup rules from {skill_md} "
            f"(found {len(rules)}); check the anchor prefixes."
        )
    return rules


def _guideline_block(engine_path: Path, spec=None) -> str:
    """Full guideline block: 3 wakeup rules + one invoke line + one exit-code line."""
    spec = spec or _TD_SPEC
    rules = _wakeup_rules(spec)
    lines = [
        spec.sentinel_begin,
        spec.rules_heading,
        *rules,
        (
            f"- **Invoke**: `python3 {engine_path} <subcommand> …` (alias `{spec.command}`); "
            f"see skill `{spec.cli_contract_reference}` for the {spec.subcommand_summary} "
            "and JSON payload/output contracts."
        ),
        f"- **Exit codes**: {spec.exit_code_line}",
        spec.sentinel_end,
    ]
    return "\n".join(lines) + "\n"


def _make_block_factory(spec):
    return lambda target: _guideline_block(
        target / "scripts" / spec.engine_script_name, spec
    )


# ---------- 构建 / 全局库 / 产品软链 ----------


def _ensure_engine(spec=None) -> None:
    """构建产物缺失时以本文件解释器自动运行 scripts/build.py。"""
    spec = spec or _TD_SPEC
    engine = _effective_paths(spec)["engine_path"]
    if engine.is_file():
        return
    subprocess.run(
        [sys.executable, str(_BUILD), "--tool", spec.tool], check=True
    )
    if not engine.is_file():
        raise SystemExit(f"构建产物 {spec.engine_output_rel} 生成失败")


def _init_global_store(engine_path: Path, notes: list, spec=None) -> None:
    """以本次已装引擎副本执行 `init --scope global`（幂等，失败降级为提示）。"""
    spec = spec or _TD_SPEC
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
        notes.append(f"已初始化全局库：{Path.home() / spec.store_dir_name}")
        return
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    suffix = f"（{detail[-1]}）" if detail else ""
    notes.append(
        f"提示: 自动初始化全局库失败{suffix}；首次使用前请手动运行 "
        f"python3 {engine_path} init --scope global"
    )


def _ensure_symlink(engine_targets: list, notes: list, spec=None) -> None:
    """~/.local/bin 可写时建产品命令符号链接；否则打印 alias 指引一行。"""
    spec = spec or _TD_SPEC
    candidates = [target for target in engine_targets if target.is_file()]
    if not candidates:
        return
    target = candidates[0]
    bin_dir = Path.home() / ".local" / "bin"
    link = bin_dir / spec.command
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            try:
                resolves_to_product = any(
                    link.resolve() == candidate.resolve() for candidate in candidates
                )
            except OSError:
                resolves_to_product = False
            if not resolves_to_product:
                notes.append(
                    f"提示: {link} 已存在且不指向 {spec.display_name}，未接管；"
                    f"请手动添加别名: alias {spec.command}='python3 {target}'"
                )
                return
        elif link.exists():
            notes.append(
                f"提示: {link} 已存在（非符号链接），未接管；"
                f"请手动添加别名: alias {spec.command}='python3 {target}'"
            )
            return
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(target, link)
    except OSError as exc:
        notes.append(
            f"提示: 无法建立 {link}（{exc}）；请手动添加别名: "
            f"alias {spec.command}='python3 {target}'"
        )


def _symlink_points_to_product(spec) -> bool:
    link = Path.home() / ".local" / "bin" / spec.command
    if not link.is_symlink():
        return False
    try:
        return spec.tool in str(Path(os.readlink(link)))
    except OSError:
        return False


def _remove_symlink(notes: list, spec=None) -> None:
    spec = spec or _TD_SPEC
    link = Path.home() / ".local" / "bin" / spec.command
    try:
        if _symlink_points_to_product(spec):
            link.unlink()
    except OSError as exc:
        notes.append(f"提示: 无法移除 {link}: {exc}")


def _ensure_td_symlink(engine_targets: list, notes: list) -> None:
    _ensure_symlink(engine_targets, notes, _TD_SPEC)


def _td_symlink_points_to_topicdock() -> bool:
    return _symlink_points_to_product(_TD_SPEC)


def _remove_td_symlink(notes: list) -> None:
    _remove_symlink(notes, _TD_SPEC)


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


def _manifest_upsert(ctx: InstallContext, wired: list, notes: list) -> None:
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
        hook_name = ctx.spec.hook_script_name or "topicdock_hook.py"
        for client, skill_dir in wired:
            adapter = ADAPTER_REGISTRY[client]
            entries.append(
                {
                    "client": client,
                    "config_path": str(adapter.hooks_config_path(ctx)),
                    "hook_script_path": str(skill_dir / "scripts" / hook_name),
                    "installed_at": installed_at,
                }
            )
        data["v"] = 1
        data["hooks"] = entries
        _save_manifest(path, data)
    except (OSError, ValueError) as exc:
        notes.append(f"提示: 无法写入安装清单 {path}（{exc}）；安装已完成，退出码不变。")


def _manifest_remove(ctx: InstallContext, clients, notes: list) -> None:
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


def _run_watermark_gc(ctx: InstallContext, notes: list) -> None:
    try:
        _gc_watermarks(state_dir=ctx.state_dir, watermark_dir=ctx.watermark_dir)
    except BaseException as exc:  # noqa: BLE001 - fail-open by contract
        notes.append(f"提示: 水位 GC 跳过（{exc}）；安装已完成，退出码不变。")


# ---------- 上下文 / 选择 ----------


def _build_context(args, notes: list, hook_mode: str, spec=None) -> InstallContext:
    spec = spec or _TD_SPEC
    paths = _effective_paths(spec)
    dest = Path(args.dest).expanduser().resolve() if args.dest else None
    state_dir = dest if dest is not None else resolve_state_dir()
    watermark_dir = (dest / "watermarks") if dest is not None else resolve_watermark_dir()
    ctx = InstallContext(
        dest=dest,
        repo_root=_REPO_ROOT,
        skill_md=paths["skill_md"],
        references_dir=paths["references_dir"],
        engine_path=paths["engine_path"],
        hook_script_source=paths["hook_script_source"],
        template_path=paths["template_path"],
        py_bin=os.path.abspath(sys.executable),
        hook_mode=hook_mode,
        shell=("powershell" if os.name == "nt" else "posix"),
        notes=notes,
        registry=ADAPTER_REGISTRY,
        spec=spec,
    )
    ctx.state_dir = state_dir
    ctx.watermark_dir = watermark_dir
    return ctx


def _installed_clients(ctx: InstallContext) -> list:
    spec = ctx.spec
    return [
        name
        for name in _CLIENT_NAMES
        if ADAPTER_REGISTRY[name].detect_installed(ctx, spec)
    ]


def _available_clients() -> list:
    return [name for name in _CLIENT_NAMES if ADAPTER_REGISTRY[name].detect_host_installed()]


def _not_installed_message(spec=None, combined: bool = False) -> str:
    if combined:
        lines = [
            "未检测到已安装的 TopicDock 客户端（也未检测到 KnowledgeDock 客户端）。"
            "请带 --client 重新安装，例如："
        ]
    else:
        spec = spec or _TD_SPEC
        lines = [
            f"未检测到已安装的 {spec.display_name} 客户端。请带 --client 重新安装，例如："
        ]
    lines.extend(f"  install.py --client {name}" for name in _CLIENT_NAMES)
    return "\n".join(lines)


def _parse_client_list(spec: str) -> list:
    names: list = []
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


def _resolve_selected(spec, client_spec, ctx: InstallContext, upgrade_only: bool,
                      installed_override=None) -> list:
    if client_spec:
        if client_spec == "all":
            return list(_CLIENT_NAMES)
        if client_spec == "auto":
            found = _available_clients()
            if not found:
                raise UsageError(
                    "未检测到任何受支持的客户端（--client auto）；"
                    "请明确指定 --client <name> 或先安装对应客户端。"
                )
            return found
        return _parse_client_list(client_spec)
    if not upgrade_only:
        raise UsageError("需要 --client <name|逗号列表|auto|all>。")
    installed = (
        installed_override
        if installed_override is not None
        else _installed_clients(ctx)
    )
    if not installed:
        raise UsageError(_not_installed_message(spec))
    return installed


def _select_upgrade_clients(args, notes: list, specs: list) -> list:
    """`--upgrade-only` 无 `--client` 时的客户端选择。

    单工具：仅该产品已装客户端；`--tool all`：任一产品已装客户端的并集
    （让旧版仅装 td 的用户升级时先获得 kd）。
    """
    ctxs = [(spec, _build_context(args, notes, "preserve", spec)) for spec in specs]
    if len(specs) == 1:
        spec, ctx = ctxs[0]
        installed = _installed_clients(ctx)
        if not installed:
            raise UsageError(_not_installed_message(spec))
        return installed
    union: list = []
    for name in _CLIENT_NAMES:
        if any(
            ADAPTER_REGISTRY[name].detect_installed(ctx, spec)
            for spec, ctx in ctxs
        ):
            union.append(name)
    if not union:
        raise UsageError(_not_installed_message(combined=True))
    return union


def _warn_legacy_knowledge(args, notes: list) -> None:
    """`--tool topicdock` 单独升级时的遗留知识库警告（非致命）。"""
    legacy = Path.home() / _TD_SPEC.store_dir_name / "knowledge"
    if not legacy.exists():
        return
    ctx = _build_context(args, notes, "off", _KD_SPEC)
    if _installed_clients(ctx):
        return
    notes.append(
        f"警告: 检测到遗留知识库目录 {legacy}，但尚未安装 KnowledgeDock（kd）。"
    )
    notes.append(
        "      请运行 install.py --tool all（先安装 kd 再升级 td），"
        "或先运行 kd migrate-topicdock 迁移知识后再单独升级 TopicDock。"
    )


# ---------- 安装 / 卸载 ----------


def _install_product(args, notes: list, spec, hook_mode: str,
                     upgrade_clients=None) -> None:
    _ensure_engine(spec)
    ctx = _build_context(args, notes, hook_mode, spec)
    block_factory = _make_block_factory(spec)
    ctx.block_factory = block_factory
    selected = _resolve_selected(
        spec, args.client, ctx, args.upgrade_only, installed_override=upgrade_clients
    )
    ctx.selected = tuple(selected)
    engine_targets: list = []
    wired: list = []
    for client in selected:
        adapter = ADAPTER_REGISTRY[client]
        notes.append(f"→ 安装/升级 {client}")
        try:
            skill_dir, is_wired = adapter.install(ctx, block_factory)
        except OSError as exc:
            raise Unwritable(f"无法安装 {client}: {exc}") from exc
        engine_targets.append(skill_dir / "scripts" / spec.engine_script_name)
        if is_wired:
            wired.append((client, skill_dir))
    if spec.installs_hooks:
        _manifest_upsert(ctx, wired, notes)
        _run_watermark_gc(ctx, notes)
    if ctx.dest is None:
        _ensure_symlink(engine_targets, notes, spec)
        if engine_targets:
            _init_global_store(engine_targets[0], notes, spec)
    if args.upgrade_only and not args.with_hooks and spec.installs_hooks:
        hook_capable = [
            client for client in selected if ADAPTER_REGISTRY[client].supports_hooks
        ]
        if hook_capable and not wired:
            notes.append(
                "提示: 本次为保留式升级，未改动同步钩子；如需安装/更新钩子请加 --with-hooks。"
            )


def install(args, notes: list) -> int:
    tools = _resolve_tools(args.tool)
    specs = [PRODUCT_SPECS[name] for name in tools]
    if args.with_hooks:
        hook_mode = "force"
    elif args.no_hooks:
        hook_mode = "off"
    elif args.upgrade_only:
        hook_mode = "preserve"
    else:
        hook_mode = "force"
    upgrade_clients = None
    if args.client is None and args.upgrade_only:
        upgrade_clients = _select_upgrade_clients(args, notes, specs)
    if tools == ["topicdock"]:
        _warn_legacy_knowledge(args, notes)
    for spec in specs:
        notes.append(f"[{spec.tool}] {spec.display_name} ({spec.command})")
        _install_product(args, notes, spec, hook_mode, upgrade_clients)
        notes.append(f"[{spec.tool}] {spec.display_name} 安装/升级完成")
    return EXIT_OK


def uninstall(args, notes: list) -> int:
    tools = _resolve_tools(args.tool)
    for tool in tools:
        spec = PRODUCT_SPECS[tool]
        ctx = _build_context(args, notes, "off", spec)
        ctx.block_factory = _make_block_factory(spec)
        selected = _resolve_selected(spec, args.client, ctx, False)
        ctx.selected = tuple(selected)
        try:
            for client in selected:
                ADAPTER_REGISTRY[client].uninstall(ctx)
        except OSError as exc:
            raise Unwritable(f"卸载失败: {exc}") from exc
        if spec.installs_hooks:
            hook_clients = [
                client for client in selected if ADAPTER_REGISTRY[client].supports_hooks
            ]
            if hook_clients:
                _manifest_remove(ctx, hook_clients, notes)
        if ctx.dest is None:
            _remove_symlink(notes, spec)
    return EXIT_OK


def _doctor_engine(engine: Path, dest, spec=None):
    """对已装引擎跑 `doctor --json`；`--dest` 模式在完全隔离的临时状态上验证。"""
    spec = spec or _TD_SPEC
    if dest is None:
        return subprocess.run(
            [sys.executable, str(engine), "doctor", "--json"],
            capture_output=True, text=True,
        )
    base = Path(tempfile.gettempdir()) / "opencode"
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f"{spec.tool}-verify-", dir=str(base)))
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
            "KNOWLEDGEDOCK_DIR",
        ):
            env.pop(key, None)
        init = subprocess.run(
            [sys.executable, str(engine), "init", "--scope", "local"],
            cwd=str(tmp), capture_output=True, text=True, env=env,
        )
        if init.returncode != 0:
            return init
        store = tmp / spec.store_dir_name
        return subprocess.run(
            [sys.executable, str(engine), "doctor", "--store-dir", str(store), "--json"],
            cwd=str(tmp), capture_output=True, text=True, env=env,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _verify(args, notes: list) -> int:
    tools = _resolve_tools(args.tool)
    specs = [PRODUCT_SPECS[name] for name in tools]
    failed: list = []
    verified: list = []
    any_installed = False
    for spec in specs:
        ctx = _build_context(args, notes, "off", spec)
        installed = _installed_clients(ctx)
        if not installed:
            continue
        any_installed = True
        for client in installed:
            engine = (
                ADAPTER_REGISTRY[client].skills_root(ctx)
                / spec.skill_dir_name / "scripts" / spec.engine_script_name
            )
            if not engine.is_file():
                failed.append(f"{client}: 未找到已装引擎副本 {engine}")
            else:
                try:
                    proc = _doctor_engine(engine, ctx.dest, spec)
                except (OSError, subprocess.SubprocessError) as exc:
                    failed.append(f"{client}: 自检启动失败（{exc}）")
                else:
                    if proc.returncode != 0:
                        failed.append(
                            f"{client}: doctor --json 非 0（exit {proc.returncode}）"
                        )
            # 全局规则文件自检与引擎自检互相独立：两者都报告。
            for detail in ADAPTER_REGISTRY[client].verify_rules(ctx):
                failed.append(f"{client}: {detail}")
        verified.append((spec, installed))
    if failed:
        for line in failed:
            sys.stderr.write(f"install: {line}\n")
        return EXIT_UNWRITABLE
    if not any_installed:
        if len(specs) == 1:
            notes.append(
                f"未检测到已安装的 {specs[0].display_name} 客户端，无需自检。"
            )
        else:
            notes.append(
                "未检测到已安装的 TopicDock / KnowledgeDock 客户端，无需自检。"
            )
        return EXIT_OK
    for spec, installed in verified:
        notes.append(
            f"自检通过（doctor --json exit 0）[{spec.tool}]: {' '.join(installed)}"
        )
    return EXIT_OK


# ---------- CLI ----------


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="install",
        description="TopicDock / KnowledgeDock registry-driven multi-client installer/uninstaller",
    )
    parser.add_argument(
        "--tool",
        choices=(*PRODUCT_NAMES, "all"),
        default="all",
        help="product to install/uninstall: topicdock | knowledgedock | all (default: all)",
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

    notes: list = []
    if args.list_clients:
        for name in _CLIENT_NAMES:
            notes.append(name)
        _emit(notes)
        return EXIT_OK
    if args.detect_available:
        _emit(_available_clients())
        return EXIT_OK
    if args.detect_installed:
        try:
            tools = _resolve_tools(args.tool)
        except UsageError as exc:
            sys.stderr.write(f"install: {exc}\n")
            return EXIT_USAGE
        specs = [PRODUCT_SPECS[name] for name in tools]
        ctxs = [(spec, _build_context(args, notes, "off", spec)) for spec in specs]
        installed = [
            name
            for name in _CLIENT_NAMES
            if any(
                ADAPTER_REGISTRY[name].detect_installed(ctx, spec)
                for spec, ctx in ctxs
            )
        ]
        _emit(installed)
        return EXIT_OK
    if args.verify:
        try:
            code = _verify(args, notes)
        except UsageError as exc:
            sys.stderr.write(f"install: {exc}\n")
            return EXIT_USAGE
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


def _emit(notes: list) -> None:
    for note in notes:
        sys.stdout.write(note + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
