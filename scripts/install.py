#!/usr/bin/env python3
"""TopicDock / KnowledgeDock / ExperienceDock 三产品跨客户端安装脚本（registry + ProductSpec 驱动）。

`adapters.ADAPTER_REGISTRY` 是 7 个客户端元数据的单一事实源，`adapters.product.PRODUCT_SPECS`
是三个产品（topicdock / knowledgedock / experiencedock）元数据的单一事实源；本文件负责：
- `--tool topicdock|knowledgedock|experiencedock|all`（默认 `all`；all 按
  INSTALL_TOOL_ORDER 先装 knowledgedock，knowledgedock 失败即中止，绝不触碰后续产品）；
  `--uninstall --tool X`；
- 解析 `--client`（单值 / 逗号列表 / `auto` / `all`）、构建安装上下文（绑定单一产品 spec）、
  编排安装/升级/卸载、维护产品状态目录的 `managed-hooks.json` 清单（仅接线钩子的产品）、
  执行白名单水位与 stop-guard GC（仅 `runs_watermark_gc` 的产品）、建立产品软链（`<command>`）与
  `legacy_commands` 遗留链接退役、注册 2B 绑定地图注册表（仅 `supports_2b_map` 的产品）、
  在无 `--dest` 时初始化全局库；
- 每个产品技能目录写入 `.managed-manifest.json`（路径 + SHA-256），升级按 manifest/SHA 或
  首次升级的精确退役路径 + 哨兵/内容哈希淘汰旧受管文件，绝不删除外来或用户已改文件；
- 产品独立哨兵块（`<!-- topicdock:begin/end -->` 等），安装/卸载一个产品时其他产品的
  哨兵块、技能目录、钩子与软链保持字节不变；
- `--tool topicdock` 单独运行且存在 `~/.topicdock/knowledge/` 但未安装 knowledgedock 时输出醒目警告
  （非致命），指向 `--tool all` / `knowledgedock migrate-topicdock`。

退出码 0 成功 / 1 目标不可写 / 2 参数错误。
"""

from __future__ import annotations

import argparse
import hashlib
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
from adapters.base import InstallContext, GlobalRuleSharingPolicy  # noqa: E402
from adapters.protocol_loader import load_host_env  # noqa: E402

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

_SESSION_ENV_SCRUB_KEYS = tuple(load_host_env().SESSION_ENV_SCRUB_KEYS)

_WATERMARK_FILE_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json$")
_WATERMARK_LOCK_RE = re.compile(r"^[a-z0-9-]+-[0-9a-f]{16}\.json\.lock$")
_WATERMARK_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
_WATERMARK_MAX_FILES = 200
_METRICS_FILE_NAME = "recorder-metrics.json"
_MANAGED_HOOKS_FILE_NAME = "managed-hooks.json"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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
            f"非法 --tool 值: {tool_arg}"
            f"（可选 {' | '.join((*PRODUCT_NAMES, 'all'))}）"
        )
    return [tool_arg]


# ---------- 状态根 / 水位目录 / GC（与引擎、独立钩子同口径） ----------


def resolve_state_dir(spec=None) -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/<spec.state_dir_name>`（固定根）。

    无 spec（或 spec 无独立状态目录）时按默认产品 topicdock 解析——保持既有
    `~/.local/share/topicdock` 契约不变。
    """
    name = getattr(spec, "state_dir_name", None) if spec is not None else None
    if not name:
        name = _TD_SPEC.state_dir_name or "topicdock"
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / name


def resolve_watermark_dir() -> Path:
    """`${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}`。"""
    override = os.environ.get("TOPICDOCK_WATERMARK_DIR") or ""
    if override:
        return Path(override).expanduser()
    return resolve_state_dir() / "watermarks"


def resolve_stop_guard_dir() -> Path:
    """`${TOPICDOCK_STOP_GUARD_DIR:-<state_dir>/stop-guard}`（引擎/独立钩子同口径）。"""
    override = os.environ.get("TOPICDOCK_STOP_GUARD_DIR") or ""
    if override:
        return Path(override).expanduser()
    return resolve_state_dir() / "stop-guard"


def _gc_whitelist_dir(root, now=None) -> dict:
    """白名单 GC 主体（水位与 stop-guard 共用）：仅 `^[a-z0-9-]+-[0-9a-f]{16}\\.json$`
    及其 `.lock`。阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。
    绝不触碰 `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    wm_root = Path(root)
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


def _gc_watermarks(state_dir=None, watermark_dir=None, now=None) -> dict:
    """水位目录白名单 GC（`_gc_whitelist_dir` 主体 + 水位目录解析）。"""
    wm_root = Path(watermark_dir) if watermark_dir is not None else resolve_watermark_dir()
    return _gc_whitelist_dir(wm_root, now=now)


def _gc_stop_guard(state_dir=None, stop_guard_dir=None, now=None) -> dict:
    """stop-guard 目录白名单 GC（与水位同白名单/阈值，仅 `runs_watermark_gc` 产品）。"""
    root = (
        Path(stop_guard_dir) if stop_guard_dir is not None else resolve_stop_guard_dir()
    )
    return _gc_whitelist_dir(root, now=now)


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
    """构建产物缺失时以本文件解释器自动运行 scripts/build.py。

    topicdock 的独立钩子同为构建产物（`--tool topicdock` 同时写出引擎与钩子），
    任一缺失即重建并要求两者都存在（区分「引擎构建失败」与「钩子仍缺失」错误）；
    非构建管理的钩子（experiencedock 受管源码文件）缺失时直接报错并点名该钩子
    文件，绝不误报为引擎构建失败。
    """
    spec = spec or _TD_SPEC
    paths = _effective_paths(spec)
    engine = paths["engine_path"]
    hook = paths["hook_script_source"]
    hook_is_built = spec.tool == _TD_SPEC.tool

    def _missing(path) -> bool:
        return path is not None and not Path(path).is_file()

    if not engine.is_file() or (hook_is_built and _missing(hook)):
        subprocess.run(
            [sys.executable, str(_BUILD), "--tool", spec.tool], check=True
        )
        if not engine.is_file():
            raise SystemExit(f"构建产物 {spec.engine_output_rel} 生成失败")
        if hook_is_built and _missing(hook):
            raise SystemExit(
                f"钩子构建产物 {Path(hook).name} 生成失败（{hook}）"
            )
    if _missing(hook):
        raise SystemExit(
            f"钩子脚本缺失: {hook}（非 scripts/build.py 构建管理的文件；"
            "请确认仓库分发资产完整）"
        )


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


def _ensure_symlink(engine_targets: list, notes: list, spec=None, ctx=None) -> None:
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
    if ctx is not None:
        _retire_legacy_command_links(ctx, notes, spec)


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


# ---------- legacy_commands 遗留链接退役（synthetic-spec 机制；全名翻转里程碑启用） ----------


def _is_product_managed_link_target(resolved: Path, spec) -> bool:
    """符号链接目标是否呈本产品受管引擎形态：…/<skill_dir_name>/scripts/<engine>。"""
    parts = resolved.parts
    return (
        spec.skill_dir_name in parts
        and len(parts) >= 2
        and parts[-2] == "scripts"
        and parts[-1] == spec.engine_script_name
    )


def _client_engine_copy(name: str, ctx, spec) -> Path:
    return (
        ADAPTER_REGISTRY[name].skills_root(ctx)
        / spec.skill_dir_name / "scripts" / spec.engine_script_name
    )


def _legacy_upgraded_clients(ctx, spec) -> tuple:
    """(全部已装客户端的引擎副本, 其中已升级到当前引擎内容的副本)。"""
    installed: list = []
    upgraded: list = []
    source_sha = None
    try:
        source_sha = _sha256_file(spec.engine_path)
    except OSError:
        source_sha = None
    for name in _CLIENT_NAMES:
        if not ADAPTER_REGISTRY[name].detect_installed(ctx, spec):
            continue
        copy = _client_engine_copy(name, ctx, spec)
        installed.append(name)
        if source_sha is None:
            upgraded.append(name)  # 引擎源不可哈希时 fail-open 视为已升级
            continue
        try:
            if _sha256_file(copy) == source_sha:
                upgraded.append(name)
        except OSError:
            continue
    return installed, upgraded


def _retire_legacy_command_links(ctx, notes: list, spec) -> None:
    """安装侧遗留命令链接退役：全部已装客户端升级完成后移除受管遗留链接。

    仅当 (a) `~/.local/bin/<legacy>` 是符号链接且指向本产品受管引擎形态的
    目标，且 (b) 该产品每一个已装客户端都已升级（引擎副本与当前引擎逐字节
    同哈希）时才退役；外来常规文件与指向他处的链接绝不触碰；存在未升级
    客户端时保留链接并打印升级指引。
    """
    for legacy in spec.legacy_commands:
        legacy = str(legacy)
        if legacy == spec.command:
            continue  # 当前命令名本身（未翻名）：绝不退役
        link = Path.home() / ".local" / "bin" / legacy
        if not link.is_symlink():
            continue  # 常规文件 / 不存在：绝不触碰
        try:
            resolved = link.resolve()
        except OSError:
            continue
        if not _is_product_managed_link_target(resolved, spec):
            continue
        installed, upgraded = _legacy_upgraded_clients(ctx, spec)
        if not installed or len(upgraded) != len(installed):
            pending = [name for name in installed if name not in upgraded]
            notes.append(
                f"提示: 检测到遗留命令链接 {link} 仍指向 {spec.display_name} 受管引擎，"
                f"但以下客户端尚未升级到当前版本: {', '.join(pending) if pending else '（无法确认）'}；"
                "暂不退役该链接，待全部客户端升级后（重新运行 "
                f"install.py --tool {spec.tool}）自动清理。"
            )
            continue
        try:
            link.unlink()
        except OSError as exc:
            notes.append(f"提示: 无法退役遗留命令链接 {link}: {exc}")
            continue
        notes.append(
            f"提示: 已退役遗留命令链接 {link}"
            f"（{spec.display_name} 命令现由 {spec.command} 承载）。"
        )


def _remove_legacy_command_links(ctx, notes: list, spec) -> None:
    """卸载侧遗留链接清理：产品已无任何已装客户端时移除受管遗留链接。"""
    if _installed_clients(ctx):
        return
    for legacy in spec.legacy_commands:
        legacy = str(legacy)
        if legacy == spec.command:
            continue
        link = Path.home() / ".local" / "bin" / legacy
        if not link.is_symlink():
            continue
        try:
            resolved = link.resolve()
        except OSError:
            continue
        if not _is_product_managed_link_target(resolved, spec):
            continue
        try:
            link.unlink()
        except OSError as exc:
            notes.append(f"提示: 无法移除遗留命令链接 {link}: {exc}")
            continue
        notes.append(f"提示: 已移除遗留命令链接 {link}（{spec.display_name} 已卸载）。")


# ---------- 安装清单（fail-open） ----------


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _manifest_file_name(spec) -> str:
    """产品钩子清单文件名；topicdock 保留既有 `managed-hooks.json` 兼容名。"""
    if spec.tool == _TD_SPEC.tool:
        return _MANAGED_HOOKS_FILE_NAME
    return f"{spec.tool}-{_MANAGED_HOOKS_FILE_NAME}"


def _manifest_path(ctx: InstallContext) -> Path:
    name = _manifest_file_name(ctx.spec)
    if ctx.dest is not None:
        return ctx.dest / name
    return resolve_state_dir(ctx.spec) / name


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


def _manifest_upsert(
    ctx: InstallContext, wired: list, notes: list,
    stop_guard_by_client: dict | None = None,
) -> None:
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
            entry = {
                "client": client,
                "config_path": str(adapter.hooks_config_path(ctx)),
                "hook_script_path": str(skill_dir / "scripts" / hook_name),
                "installed_at": installed_at,
            }
            if stop_guard_by_client is not None and client in stop_guard_by_client:
                entry["stop_guard"] = bool(stop_guard_by_client[client])
            entries.append(entry)
        data["v"] = 1
        data["hooks"] = entries
        _save_manifest(path, data)
    except (OSError, ValueError) as exc:
        notes.append(f"提示: 无法写入安装清单 {path}（{exc}）；安装已完成，退出码不变。")


def _manifest_stop_guard_values(ctx: InstallContext) -> dict:
    """读取清单中 per-client 持久化的 `stop_guard` 值（缺失/无键 → None）。

    仅 `installs_stop_hook` 产品调用；损坏/缺失清单按空表处理（fail-open）。
    """
    entries = _load_manifest(_manifest_path(ctx))["hooks"]
    values: dict = {}
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("client"), str):
            values[entry["client"]] = entry.get("stop_guard")
    return values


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
    """水位 + stop-guard 白名单 GC（仅 `runs_watermark_gc` 的产品，即 topicdock）。"""
    try:
        _gc_watermarks(state_dir=ctx.state_dir, watermark_dir=ctx.watermark_dir)
        _gc_stop_guard(
            state_dir=ctx.state_dir, stop_guard_dir=getattr(ctx, "stop_guard_dir", None)
        )
    except BaseException as exc:  # noqa: BLE001 - fail-open by contract
        notes.append(f"提示: 水位 GC 跳过（{exc}）；安装已完成，退出码不变。")


# ---------- 2B 绑定地图注册表（installer 写注册表；引擎运行期写地图文件） ----------

_MAP_CLIENT_HOME_PARTS = {"cursor": (".cursor", "rules"), "grok": (".grok", "rules")}
_MAP_CLIENTS = ("cursor", "grok")


def _map_sentinel(spec) -> str:
    return f"<!-- {spec.tool}:map-managed -->"


def _map_filename(spec, client: str) -> str:
    rule_name = (
        spec.cursor_rule_filename if client == "cursor" else spec.grok_rule_filename
    )
    stem, suffix = Path(rule_name).stem, Path(rule_name).suffix
    return f"{stem}-map{suffix}"


def _map_path(ctx: InstallContext, spec, client: str) -> Path:
    if ctx.dest is not None:
        return ctx.dest / client / "rules" / _map_filename(spec, client)
    return Path.home().joinpath(*_MAP_CLIENT_HOME_PARTS[client], _map_filename(spec, client))


def _maps_registry_path(ctx: InstallContext, spec) -> Path:
    """dest 沙箱 → `<dest>/<tool>-managed-maps.json`；真实模式 → 产品状态目录
    `managed-maps.json`（引擎 `ed_map_registry_path()` 同名同位置，运行期只读）。"""
    if ctx.dest is not None:
        return ctx.dest / f"{spec.tool}-managed-maps.json"
    return resolve_state_dir(spec) / "managed-maps.json"


def _load_maps_registry(path: Path):
    """宽容读取注册表；损坏/非对象/v≠1 返回 None（fail-safe，绝不覆写损坏文件）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None if path.is_file() else {"schema_version": 1, "maps": []}
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    maps = data.get("maps")
    if not isinstance(maps, list):
        return None
    return data


def _save_maps_registry(path: Path, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "maps": entries}
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _resolved_ed_store_root(spec) -> str:
    """安装时刻解析的规范化全局 store 根（与引擎 `_ed_normalize_root` 同口径）。"""
    env_dir = os.environ.get("EXPERIENCEDOCK_DIR") or ""
    root = Path(env_dir).expanduser() if env_dir else Path.home() / spec.store_dir_name
    try:
        return str(root.expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return str(root)


def _remove_map_file_if_managed(path: Path, spec, notes: list) -> bool:
    """仅当地图文件存在且含地图哨兵时删除（引擎产出）；否则原样保留。"""
    try:
        if not path.is_file() or path.is_symlink():
            return False
        if _map_sentinel(spec) not in path.read_text(encoding="utf-8"):
            return False
        path.unlink()
        notes.append(f"提示: 已移除 {spec.display_name} 绑定地图文件 {path}。")
        return True
    except (OSError, UnicodeDecodeError):
        notes.append(f"提示: {path} 读取失败，保留原样。")
        return False


def _register_maps(ctx: InstallContext, notes: list) -> None:
    """ed 安装后注册 cursor/grok 2B 地图（复用 cursor↔grok 去重裁决）。

    - cursor：登记 `<…>/rules/<tool>-map.mdc`；
    - grok：被 cursor 兼容加载抑制时同步抑制其登记（并清理残留地图文件与
      注册行，cursor 的地图已覆盖）；抑制解除后的 `--client grok` 安装重新登记
      （恢复语义与规则文件一致）。
    """
    spec = ctx.spec
    path = _maps_registry_path(ctx, spec)
    data = _load_maps_registry(path)
    if data is None:
        notes.append(
            f"提示: {path} 损坏或 schema 不受支持，跳过 2B 地图注册；"
            "请检查该文件后重试。"
        )
        return
    try:
        entries = list(data.get("maps") or [])
    except (TypeError, ValueError):
        entries = []
    selected = set(ctx.selected or ())
    suppress_grok = GlobalRuleSharingPolicy.should_suppress_grok_rule(ctx, spec)
    kept, changed = [], False
    for entry in entries:
        client = entry.get("client") if isinstance(entry, dict) else None
        if client not in _MAP_CLIENTS:
            kept.append(entry)
            continue
        if client == "cursor" and "cursor" in selected:
            changed = True  # 本运行重新登记 cursor
            continue
        if client == "grok" and ("grok" in selected or suppress_grok):
            changed = True
            continue
        kept.append(entry)
    if suppress_grok:
        # cursor 兼容加载已覆盖 grok：清掉残留的 grok 注册行与地图文件。
        if any(
            isinstance(entry, dict) and entry.get("client") == "grok"
            for entry in kept
        ):
            kept = [
                entry
                for entry in kept
                if not (isinstance(entry, dict) and entry.get("client") == "grok")
            ]
            changed = True
        _remove_map_file_if_managed(_map_path(ctx, spec, "grok"), spec, notes)
    store_root = _resolved_ed_store_root(spec)
    for client in _MAP_CLIENTS:
        if client not in selected or (client == "grok" and suppress_grok):
            continue
        kept.append(
            {
                "client": client,
                "path": str(_map_path(ctx, spec, client)),
                "store_root": store_root,
                "sentinel": _map_sentinel(spec),
            }
        )
        changed = True
    if not changed:
        return
    kept.sort(key=lambda entry: str(entry.get("client", "")) if isinstance(entry, dict) else "")
    _save_maps_registry(path, kept)


def _unregister_maps(ctx: InstallContext, notes: list) -> None:
    """ed 卸载：移除所选客户端的注册行；地图文件仅当含哨兵时删除。"""
    spec = ctx.spec
    path = _maps_registry_path(ctx, spec)
    data = _load_maps_registry(path)
    if data is None:
        return
    entries = data.get("maps") or []
    selected = set(ctx.selected or ())
    if not selected & set(_MAP_CLIENTS):
        return
    removed_row = False
    kept = []
    for entry in entries:
        client = entry.get("client") if isinstance(entry, dict) else None
        if client in selected and client in _MAP_CLIENTS:
            removed_row = True
            continue
        kept.append(entry)
    if removed_row or path.is_file():
        _save_maps_registry(path, kept)
    for client in sorted(selected & set(_MAP_CLIENTS)):
        _remove_map_file_if_managed(_map_path(ctx, spec, client), spec, notes)


# ---------- 上下文 / 选择 ----------


def _build_context(args, notes: list, hook_mode: str, spec=None) -> InstallContext:
    spec = spec or _TD_SPEC
    paths = _effective_paths(spec)
    dest = Path(args.dest).expanduser().resolve() if args.dest else None
    state_dir = dest if dest is not None else resolve_state_dir(spec)
    watermark_dir = (dest / "watermarks") if dest is not None else resolve_watermark_dir()
    stop_guard_dir = (dest / "stop-guard") if dest is not None else resolve_stop_guard_dir()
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
    # `--dest` 下忽略环境变量 TOPICDOCK_STOP_GUARD_DIR（与 ctx.watermark_dir 同口径）
    ctx.stop_guard_dir = stop_guard_dir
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
        names = [spec.display_name for spec in PRODUCT_SPECS.values()]
        lines = [
            f"未检测到已安装的 {names[0]} 客户端"
            f"（也未检测到 {' / '.join(names[1:])} 客户端）。"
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
    （让旧版仅装 topicdock 的用户升级时先获得 knowledgedock）。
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
        f"警告: 检测到遗留知识库目录 {legacy}，但尚未安装 KnowledgeDock。"
    )
    notes.append(
        "      请运行 install.py --tool all（先安装 knowledgedock 再升级 topicdock），"
        "或先运行 knowledgedock migrate-topicdock 迁移知识后再单独升级 TopicDock。"
    )


# ---------- 安装 / 卸载 ----------


def _resolve_stop_guard(args, client: str, prior: dict) -> bool:
    """per-client 停止守卫解析（C6）：flag 显式 > 升级持久值 > 新装默认 True。

    - `--no-stop-guard` → False（适配器主动移除已托管停止事件并持久 stop_guard: false）；
    - `--with-stop-guard` → True；
    - 两者皆无：非升级（新装/显式安装）→ True；`--upgrade-only` → 清单持久值
      （条目缺键的旧版条目按 True——与既有默认行为一致）。
    """
    if args.no_stop_guard:
        return False
    if args.with_stop_guard:
        return True
    if not args.upgrade_only:
        return True
    value = prior.get(client)
    return True if value is None else bool(value)


def _hook_addable(adapter, ctx) -> bool:
    """客户端钩子槽位在本产品下是否实际激活（M5 升级提示口径）。

    `supports_hooks` 之外还要求 `hooks_config_path(ctx)` 非 None——claude/cursor
    的槽位仅对 `installs_stop_hook` 产品（topicdock）激活，ed/kd 升级提示不得
    把它们列为可接线客户端。
    """
    if not adapter.supports_hooks:
        return False
    return adapter.hooks_config_path(ctx) is not None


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
    stop_guard_by_client: dict = {}
    newly_stop_guard: list = []
    prior_stop_guard = (
        _manifest_stop_guard_values(ctx) if spec.installs_stop_hook else {}
    )
    for client in selected:
        adapter = ADAPTER_REGISTRY[client]
        notes.append(f"→ 安装/升级 {client}")
        stop_guard = _resolve_stop_guard(args, client, prior_stop_guard)
        ctx.stop_guard_enabled = stop_guard
        # C6：--with-stop-guard 升级时，已有清单条目的客户端临时 force 接线
        # （含此前 opt-out 的客户端）；无条目的真未接线安装保持 preserve 跳过。
        force_override = (
            args.with_stop_guard and args.upgrade_only and client in prior_stop_guard
        )
        saved_hook_mode = ctx.hook_mode
        if force_override and ctx.hook_mode == "preserve":
            # 仅保留式升级可被提升为 force；显式 --no-hooks（off）绝不覆盖。
            ctx.hook_mode = "force"
        try:
            skill_dir, is_wired = adapter.install(ctx, block_factory)
        except OSError as exc:
            raise Unwritable(f"无法安装 {client}: {exc}") from exc
        finally:
            if force_override:
                ctx.hook_mode = saved_hook_mode
        engine_targets.append(skill_dir / "scripts" / spec.engine_script_name)
        if is_wired:
            wired.append((client, skill_dir))
            stop_guard_by_client[client] = stop_guard
            if (
                spec.installs_stop_hook
                and args.upgrade_only
                and stop_guard
                and prior_stop_guard.get(client) is not True
            ):
                newly_stop_guard.append(client)
    if spec.installs_hooks:
        # stop_guard 仅停止守卫产品（topicdock）持久化；ed/kd 清单保持既有形态。
        _manifest_upsert(
            ctx, wired, notes,
            stop_guard_by_client=(
                stop_guard_by_client if spec.installs_stop_hook else None
            ),
        )
    if spec.runs_watermark_gc:
        _run_watermark_gc(ctx, notes)
    if spec.supports_2b_map:
        _register_maps(ctx, notes)
    if newly_stop_guard:
        notes.append(
            "提示: 已为 "
            + "、".join(newly_stop_guard)
            + " 新接入停止守卫钩子；运行期可设 TOPICDOCK_STOP_GUARD=0 临时关闭，"
            "或重装时加 --no-stop-guard 永久退出。"
        )
    if ctx.dest is None:
        _ensure_symlink(engine_targets, notes, spec, ctx)
        if engine_targets:
            _init_global_store(engine_targets[0], notes, spec)
    if args.upgrade_only and not args.with_hooks and spec.installs_hooks:
        hook_capable = [
            client for client in selected
            if _hook_addable(ADAPTER_REGISTRY[client], ctx)
        ]
        if hook_capable and not wired:
            notes.append(
                "提示: 本次为保留式升级，未改动同步钩子（"
                + "、".join(hook_capable)
                + " 钩子未接线）；如需安装/更新钩子请加 --with-hooks。"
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
        if spec.supports_2b_map:
            _unregister_maps(ctx, notes)
        if ctx.dest is None:
            _remove_symlink(notes, spec)
            _remove_legacy_command_links(ctx, notes, spec)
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
        # 关键：HOME / XDG_STATE_HOME / TOPICDOCK_WATERMARK_DIR /
        # TOPICDOCK_STOP_GUARD_DIR 全部重定向进一次性目录，并清空会话环境——
        # 否则 doctor 的水位/stop-guard GC 与 sync_hook 咨询项会读到真实用户
        # 状态（乃至删除真实水位与 stop-guard 状态）。
        work_home = tmp / "home"
        work_state = tmp / "state"
        work_watermarks = tmp / "watermarks"
        work_stop_guard = tmp / "stop-guard"
        for path in (work_home, work_state, work_watermarks, work_stop_guard):
            path.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = str(work_home)
        env["XDG_STATE_HOME"] = str(work_state)
        env["TOPICDOCK_WATERMARK_DIR"] = str(work_watermarks)
        env["TOPICDOCK_STOP_GUARD_DIR"] = str(work_stop_guard)
        for key in (
            *_SESSION_ENV_SCRUB_KEYS,
            "KNOWLEDGEDOCK_DIR",
            "EXPERIENCEDOCK_DIR",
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
            names = " / ".join(spec.display_name for spec in specs)
            notes.append(f"未检测到已安装的 {names} 客户端，无需自检。")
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
        description=(
            "TopicDock / KnowledgeDock / ExperienceDock registry-driven "
            "multi-client installer/uninstaller"
        ),
    )
    parser.add_argument(
        "--tool",
        choices=(*PRODUCT_NAMES, "all"),
        default="all",
        help=(
            "product to install/uninstall: topicdock | knowledgedock | "
            "experiencedock | all (default: all)"
        ),
    )
    parser.add_argument("--client", default=None, help="<name> | comma list | auto | all")
    parser.add_argument("--dest", default=None, help="redirect every installed path under <dir>")
    parser.add_argument("--uninstall", action="store_true", help="reverse cleanup")
    parser.add_argument("--with-hooks", dest="with_hooks", action="store_true",
                        help="wire sync hooks even when preserving on upgrade")
    parser.add_argument("--no-hooks", dest="no_hooks", action="store_true",
                        help="do not wire sync hooks")
    parser.add_argument("--no-stop-guard", dest="no_stop_guard", action="store_true",
                        help="opt out of stop-guard hooks (sticky; removes managed stop events)")
    parser.add_argument("--with-stop-guard", dest="with_stop_guard", action="store_true",
                        help="re-enable stop-guard hooks (overrides sticky opt-out on upgrade)")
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
    if args.no_stop_guard and args.with_stop_guard:
        sys.stderr.write("install: --no-stop-guard 与 --with-stop-guard 不能同时使用\n")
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
