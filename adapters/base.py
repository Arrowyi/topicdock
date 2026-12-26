"""Ports-and-Adapters 基础层（design M6/C6）。

`ClientAdapter` ABC 定义单一客户端的路径契约与安装/卸载操作；共享守则组
（`agents_md` / `trae_rules`）、命令模板所有权、钩子命令行构造、原子写与
JSON 宽容读取都集中在这里实现，供 `adapters/*.py` 与 `scripts/install.py` 复用。
守则块投递经 `RuleDelivery` 端口（`SharedGroupBlockRule` / `OwnedBlockRule` /
`ManagedRuleFile`），客户端特例通过 `ClientAdapter` 模板钩子（`after_install_artifacts`
等）表达。cursor ↔ grok 全局规则去重由 `GlobalRuleSharingPolicy` 单一裁决，经
`CursorDedupRuleDelivery` / `GrokDedupRuleDelivery` 包装器在规则写入/移除之后执行。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import uuid
from abc import ABC, abstractmethod
from pathlib import Path

from .product import PRODUCT_SPECS, ProductSpec

try:
    import tomllib as _tomllib
except ImportError:  # Python < 3.11：走严格子集解析器
    _tomllib = None

DEFAULT_SPEC = PRODUCT_SPECS["topicdock"]

# 兼容旧属性名（默认 product 的哨兵/标记），由 ProductSpec 派生。
SENTINEL_BEGIN = DEFAULT_SPEC.sentinel_begin
SENTINEL_END = DEFAULT_SPEC.sentinel_end
COMMAND_SENTINEL = DEFAULT_SPEC.command_sentinel
RULE_MANAGED_SENTINEL = DEFAULT_SPEC.rule_managed_sentinel
CURSOR_RULE_FRONTMATTER = DEFAULT_SPEC.cursor_rule_frontmatter
MANAGED_BY = DEFAULT_SPEC.managed_by
MANAGED_MARKER = "--managed-by " + MANAGED_BY
MANAGED_MANIFEST_FILE_NAME = ".managed-manifest.json"

AGENTS_MD_GROUP = "agents_md"
TRAE_RULES_GROUP = "trae_rules"
SHARED_RULE_GROUPS = {
    AGENTS_MD_GROUP: ("opencode", "codex"),
    TRAE_RULES_GROUP: ("trae", "trae-cn"),
}


def delivers_group_rules(group: str, spec: ProductSpec) -> bool:
    """共享守则组的投递门禁：每产品 spec 决定是否向该组投递守则块。

    - `agents_md`（项目级 AGENTS.md/CLAUDE.md）由 `delivers_project_rule_files` 门控；
    - `trae_rules`（项目级 .trae/rules）由 `delivers_trae_rule_files` 门控；
    - 其他组默认投递。
    """
    if group == AGENTS_MD_GROUP:
        return spec.delivers_project_rule_files
    if group == TRAE_RULES_GROUP:
        return spec.delivers_trae_rule_files
    return True


def spec_for(ctx=None, spec=None) -> ProductSpec:
    """解析当前操作的 ProductSpec：显式 spec > ctx.spec > 默认 topicdock。"""
    if spec is not None:
        return spec
    if ctx is not None:
        ctx_spec = getattr(ctx, "spec", None)
        if ctx_spec is not None:
            return ctx_spec
    return DEFAULT_SPEC


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


# ---------- 通用 I/O ----------


def atomic_write_text(path, text: str) -> None:
    """同目录唯一临时名 → os.replace 的原子文本写（钩子配置等）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _resolve_symlink_target(path: Path) -> Path:
    """符号链接的最终目标；环路（3.9 抛 RuntimeError，3.13 返回仍是链接的路径）→ OSError。"""
    try:
        real = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise OSError(f"符号链接 {path} 无法解析（可能存在环路）: {exc}") from exc
    if real.is_symlink():
        raise OSError(f"符号链接 {path} 存在环路，无法解析真实目标")
    return real


def symlink_safe_atomic_write(path, text: str) -> None:
    """原子写；路径是符号链接时写入其真实目标，链接本身绝不被替换。"""
    path = Path(path)
    if not path.is_symlink():
        atomic_write_text(path, text)
        return
    real = _resolve_symlink_target(path)
    if not real.parent.is_dir():
        raise OSError(f"符号链接 {path} 的目标目录 {real.parent} 不存在")
    atomic_write_text(real, text)


def read_json_object(path) -> dict:
    """宽容读取 JSON 对象；缺失 / 损坏 / 非对象 → 空 dict。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_json_object_strict(path: Path):
    """严格读取 JSON 对象，供钩子配置合并器的 fail-safe 门禁。

    文件缺失或全空白 → `({}, False)`；读取失败 / 非法 JSON / 非对象 →
    `(None, True)`（调用方返回 False 且绝不覆写字节）。
    """
    if not path.is_file():
        return {}, False
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, True
    if not raw.strip():
        return {}, False
    try:
        data = json.loads(raw)
    except ValueError:
        return None, True
    if not isinstance(data, dict):
        return None, True
    return data, False


def _mode_preserving_write(path, text: str, default_mode: int) -> None:
    """写穿符号链接的原子写，逐位保留目标真实文件的权限位。

    既有文件的模式取自符号链接解析后的真实目标；同目录唯一临时文件以 0o600
    建立，写入后 `os.chmod` 回原模式再 `os.replace` —— umask 永远无法改变
    最终权限（settings.json 可能携带环境机密，须严格保留 0o600）。新建文件
    用 `default_mode`。链接本身绝不替换，目标目录不存在时抛 OSError。
    """
    path = Path(path)
    if path.is_symlink():
        real = _resolve_symlink_target(path)
        if not real.parent.is_dir():
            raise OSError(f"符号链接 {path} 的目标目录 {real.parent} 不存在")
    else:
        real = path
        real.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(os.stat(real).st_mode)
    except OSError:
        mode = default_mode
    tmp_path = real.parent / f"{real.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)  # fdopen 失败路径：显式回收已打开的 fd，杜绝泄漏
            raise
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, real)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ---------- 守则块注入 ----------


def has_block(path, spec=None) -> bool:
    spec = spec or DEFAULT_SPEC
    path = Path(path)
    if not path.is_file():
        return False
    try:
        return spec.sentinel_begin in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _splice_block(text: str, block: str, begin: str = SENTINEL_BEGIN,
                  end: str = SENTINEL_END) -> str:
    """把 `begin..end` 切片替换为 block（text 须含 begin 与 end）。

    结束哨兵缺失（残缺块）时 fail-safe：不修改原文本，绝不截断其后的内容
    （同文件中的另一产品哨兵块必须逐字节保留）。
    """
    start = text.find(begin)
    stop = text.find(end, start)
    if stop == -1:
        return text
    return text[:start] + block + text[stop + len(end):]


def _report_incomplete_block(notes, path, spec, action: str) -> None:
    if notes is None:
        return
    notes.append(
        f"提示: {path} 中的 {spec.display_name} 守则块缺少结束哨兵 "
        f"{spec.sentinel_end}（文件残缺）；已跳过{action}并保留原文件。"
    )


def _other_product_begins(begin: str) -> tuple:
    return tuple(
        other.sentinel_begin
        for other in PRODUCT_SPECS.values()
        if other.sentinel_begin != begin
    )


def _remove_block_slice(text: str, begin: str, end: str) -> str:
    """移除指定产品哨兵块，并恢复其注入时加入的相邻分隔换行。

    多产品共处同一守则文件（AGENTS.md / CLAUDE.md）时，移除一个产品的块必须让
    另一个产品的块及文件其余字节保持逐字节不变。结束哨兵缺失（残缺块）时
    fail-safe：返回原文本不变，绝不截断其后的另一产品块。
    """
    start = text.find(begin)
    if start == -1:
        return text
    stop = text.find(end, start)
    if stop == -1:
        return text
    after = stop + len(end)
    if after < len(text) and text[after] == "\n":
        after += 1  # 块自身尾随换行
    prefix = text[:start]
    suffix = text[after:]
    for other_begin in _other_product_begins(begin):
        if suffix.startswith("\n" + other_begin):
            suffix = suffix[1:]  # 两产品块之间的空行分隔符
            break
    if suffix == "" and prefix.endswith("\n\n"):
        prefix = prefix[:-1]  # 尾块注入时加入的 "\n\n" 分隔符
    return prefix + suffix


def inject_block(path, block: str, spec=None, notes=None) -> bool:
    """幂等注入/更新哨兵守则块；文件其余内容（含其他产品块）不动。

    已有本产品残缺块（缺结束哨兵）时 fail-safe 跳过并报告，返回 False；
    成功写入返回 True。
    """
    spec = spec or DEFAULT_SPEC
    path = Path(path)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if spec.sentinel_begin in text:
        start = text.find(spec.sentinel_begin)
        stop = text.find(spec.sentinel_end, start)
        if stop == -1:
            _report_incomplete_block(notes, path, spec, "注入/更新")
            return False
        block_text = block
        if text[stop + len(spec.sentinel_end):].startswith("\n"):
            block_text = block.rstrip("\n")
        updated = _splice_block(
            text, block_text, spec.sentinel_begin, spec.sentinel_end
        )
    else:
        updated = (text.rstrip("\n") + "\n\n" + block) if text.strip() else block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(updated, encoding="utf-8")
    return True


def remove_block(path, spec=None, notes=None) -> bool:
    """解除指定产品守则块；文件不存在/无该产品块/残缺块 fail-safe 跳过返回 False。"""
    spec = spec or DEFAULT_SPEC
    path = Path(path)
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if spec.sentinel_begin not in text:
        return False
    start = text.find(spec.sentinel_begin)
    if text.find(spec.sentinel_end, start) == -1:
        _report_incomplete_block(notes, path, spec, "移除")
        return False
    updated = _remove_block_slice(text, spec.sentinel_begin, spec.sentinel_end)
    path.write_text(
        updated.rstrip("\n") + "\n" if updated.strip() else "", encoding="utf-8"
    )
    return True


def rule_file_for_group(group: str, ctx, spec=None) -> Path:
    """共享守则组的规则文件。

    - 默认（无 `--dest`）：项目级 `<cwd>/AGENTS.md` 或 `<cwd>/.trae/rules/<rule>`。
    - `--dest <dir>`：重定向到 `<dir>/rules/<name>`，绝不触碰真实 cwd。
    - 每个产品拥有独立 trae 规则文件名；AGENTS.md 由两产品独立哨兵块共存。
    """
    spec = spec_for(ctx, spec)
    if group == TRAE_RULES_GROUP:
        name = spec.trae_rule_filename
    else:
        name = "AGENTS.md"
    if ctx is not None and ctx.dest is not None:
        return ctx.dest / "rules" / name
    if group == TRAE_RULES_GROUP:
        return Path.cwd() / ".trae" / "rules" / name
    return Path.cwd() / "AGENTS.md"


def claude_rule_path(ctx) -> Path:
    """CLAUDE.md 规则文件：`--dest` 下重定向到 `<dir>/rules/CLAUDE.md`。"""
    if ctx is not None and ctx.dest is not None:
        return ctx.dest / "rules" / "CLAUDE.md"
    return Path.cwd() / "CLAUDE.md"


# ---------- 钩子命令行 ----------


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_hook_command(python_bin, hook_script, extra_args=(), *,
                       shell: str = "posix", managed_by: str = MANAGED_BY) -> str:
    """安装用启动命令行：argv-only 引号 + 尾部 `; exit 0`（缺脚本/解释器也不阻塞）。"""
    tail = [str(arg) for arg in extra_args] + ["--managed-by", str(managed_by)]
    if shell == "powershell":
        parts = [_ps_quote(item) for item in [python_bin, hook_script, *tail]]
        return "& " + " ".join(parts) + " ; exit 0"
    parts = [shlex.quote(item) for item in [python_bin, hook_script, *tail]]
    return " ".join(parts) + " ; exit 0"


def _managed_marker_forms(marker: str) -> tuple:
    """托管标记的两种命令行形态：POSIX 明文与 PowerShell 逐 token 单引号。

    `build_hook_command(shell="powershell")` 用 `_ps_quote` 包裹每个 argv token
    （内嵌 `'` 双写为 `''`），故已装命令中标记呈 `'--managed-by' '<product>'`；
    匹配器必须同时识别两种形态，否则 Windows 重装产生重复受管钩子、卸载
    产生孤儿受管钩子（AF3）。
    """
    forms = (marker,)
    tokens = marker.split()
    if len(tokens) > 1:
        ps = " ".join(_ps_quote(token) for token in tokens)
        if ps != marker:
            forms = forms + (ps,)
    return forms


def _is_managed_hook_item(item, marker: str = MANAGED_MARKER) -> bool:
    """单个 hook 项是否由本工具管理（命令含 POSIX 或 PowerShell 形态的托管标记）。"""
    if not isinstance(item, dict) or not isinstance(item.get("command"), str):
        return False
    command = item["command"]
    return any(form in command for form in _managed_marker_forms(marker))


def _split_groups(entries: list, marker: str = MANAGED_MARKER,
                  preserve_empties: bool = False) -> tuple:
    """从事件数组中移除受管 hook 项；保留外来组/项与组级字段。

    事件数组元素应为 TRAE 文档化的 hook 组 `{matcher?, hooks: [...]}`；同时
    兼容旧版本写下的扁平受管项（直接删除，迁移到新组形态），其余扁平项原样保留。
    - `preserve_empties=False`（嵌套家族既有文档化契约）：剪除空组——含被本
      工具移除清空的组，也包括先前就为空的组。
    - `preserve_empties=True`（settings/flat 家族）：仅剪除**被本工具移除清空**
      的组；先前就为空的外来组逐字节保留。
    返回 `(kept_groups, changed)`。
    """
    kept: list = []
    changed = False
    for element in entries:
        if isinstance(element, dict) and isinstance(element.get("hooks"), list):
            inner = element["hooks"]
            kept_inner = [
                item for item in inner if not _is_managed_hook_item(item, marker)
            ]
            if len(kept_inner) != len(inner):
                changed = True
                if kept_inner:
                    group = dict(element)
                    group["hooks"] = kept_inner
                    kept.append(group)
                # 被本工具移除清空的组：剪除
            elif kept_inner or preserve_empties:
                kept.append(element)
            # preserve_empties=False 时的既有空组：剪除（嵌套家族契约）
        elif _is_managed_hook_item(element, marker):
            changed = True  # 旧版扁平受管项：迁移时移除
        else:
            kept.append(element)
    return kept, changed


def has_managed_hooks(data: dict, marker: str = MANAGED_MARKER) -> bool:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for element in entries:
            if isinstance(element, dict) and isinstance(element.get("hooks"), list):
                if any(_is_managed_hook_item(item, marker) for item in element["hooks"]):
                    return True
            elif _is_managed_hook_item(element, marker):
                return True
    return False


def merge_managed_hooks(path, entries_by_event: dict,
                        marker: str = MANAGED_MARKER) -> bool:
    """幂等 JSON 合并：按 TRAE 文档化的组结构替换本工具的 hook 项。

    `hooks.<Event>` 是 **hook 组** 的数组；每组 `{matcher?, hooks: [...]}` 内的
    `hooks` 数组承载 `{type: "command", command, timeout?}` 项。合并时只移除本工具
    管理的 hook 项（并剪除因此变空的组），保留外来组、组级字段、外来项与其余键。
    既有文件不是合法 JSON 对象（或结构非法）时返回 False，**绝不覆盖**。
    """
    path = Path(path)
    data: dict = {}
    if path.is_file():
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if raw.strip():
            try:
                data = json.loads(raw)
            except ValueError:
                return False
            if not isinstance(data, dict):
                return False
    data.setdefault("version", 1)
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        return False
    for event, new_groups in entries_by_event.items():
        existing = hooks.get(event)
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            return False
        kept, _changed = _split_groups(existing, marker)
        kept.extend(new_groups)
        hooks[event] = kept
    data["hooks"] = hooks
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return True


def _strip_managed_events(hooks: dict, marker: str, events=None,
                          preserve_empties: bool = False) -> bool:
    """就地剥离 hooks.<event> 中的受管项；返回是否发生变更。

    `events` 给定时只处理命名事件（同事件内的外来项与其余事件原样保留）；
    缺省处理全部事件。仅处理列表形态的事件值（非法结构原样保留）。
    - `preserve_empties=False`（嵌套家族既有契约）：事件值变为空即剪除该键，
      与变更与否无关。
    - `preserve_empties=True`（settings/flat 家族）：仅在本工具实际移除了内容
      时才重写/剪除该键——先前就为空的外来事件键逐字节保留。
    """
    changed = False
    for event in (list(events) if events is not None else list(hooks)):
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept, event_changed = _split_groups(entries, marker, preserve_empties)
        if event_changed:
            changed = True
        if not event_changed and preserve_empties:
            continue
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    return changed


def remove_managed_hooks(path, marker: str = MANAGED_MARKER, events=None) -> bool:
    """卸载：从各组内移除受管 hook 项，剪除空组；空事件键一并移除。

    `events` 给定时只从命名事件中移除（同事件内的外来项与其余事件原样保留），
    缺省移除全部受管项。非法 JSON 原样保留并返回 False；没有本工具管理的项时
    返回 False。结果恰为 `{version, hooks}` 空骨架时删除文件。
    """
    path = Path(path)
    if not path.is_file():
        return False
    data, invalid = _read_json_object_strict(path)
    if invalid:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    if not _strip_managed_events(hooks, marker, events):
        return False
    if not hooks and set(data) <= {"version", "hooks"}:
        path.unlink()
        return True
    data["hooks"] = hooks
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return True


def merge_settings_hooks(path, entries_by_event: dict,
                         marker: str = MANAGED_MARKER) -> bool:
    """Claude `~/.claude/settings.json` 家族幂等合并（hooks.<Event> 组数组）。

    组形态与 TRAE 家族一致（`{matcher?, hooks: [...]}`）；绝不写 "version" 键。
    既有文件非法 JSON / 非对象 → False，字节不动；外来顶层键（env/model 等）
    与外来组逐字保留（含先前就为空的组）。文件不存在以 0o600 新建（settings
    可能携带环境机密）；既有文件的权限位经同目录 0o600 临时写 + os.chmod 逐位
    保留；符号链接写穿真实目标且链接本身绝不替换。
    """
    path = Path(path)
    data, invalid = _read_json_object_strict(path)
    if invalid:
        return False
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        return False
    for event, new_groups in entries_by_event.items():
        existing = hooks.get(event)
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            return False
        kept, _changed = _split_groups(existing, marker, preserve_empties=True)
        kept.extend(new_groups)
        hooks[event] = kept
    data["hooks"] = hooks
    _mode_preserving_write(
        path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", 0o600
    )
    return True


def remove_settings_hooks(path, marker: str = MANAGED_MARKER, events=None) -> bool:
    """Claude settings.json 家族卸载：移除受管 hook 项，但**绝不 unlink 文件**。

    `events` 给定时只从命名事件中移除（同事件内的外来项与其余事件原样保留），
    缺省移除全部受管项。仅被本工具移除清空的组与事件键一并移除；先前就为空的
    外来组/事件键逐字节保留，文件保留（其余键与外来钩子原样）；非法 JSON 原样
    保留并返回 False；没有本工具管理的项时返回 False。权限位逐位保留，符号
    链接写穿真实目标。
    """
    path = Path(path)
    if not path.is_file():
        return False
    data, invalid = _read_json_object_strict(path)
    if invalid:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    if not _strip_managed_events(hooks, marker, events, preserve_empties=True):
        return False
    data["hooks"] = hooks
    _mode_preserving_write(
        path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", 0o600
    )
    return True


def merge_flat_hooks(path, entries_by_event: dict,
                     marker: str = MANAGED_MARKER) -> bool:
    """Cursor `~/.cursor/hooks.json` 家族幂等合并（扁平 items 形态）。

    `hooks.<Event>` 是 **扁平 hook 项** 的数组（`{type: "command", command,
    matcher?, timeout?}`，无组嵌套）；合并时移除本工具管理的项（含旧版本组
    形态遗留），追加新扁平项，外来项与组级字段保留。`"version": 1` 经
    setdefault 维护——绝不移除或改写既有值。模式保留（新建 0o644，与
    atomic_write_text 约定一致）与符号链接写穿同 settings 家族；非法 JSON /
    非对象 → False，字节不动。
    """
    path = Path(path)
    data, invalid = _read_json_object_strict(path)
    if invalid:
        return False
    data.setdefault("version", 1)
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        return False
    for event, new_items in entries_by_event.items():
        existing = hooks.get(event)
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            return False
        kept, _changed = _split_groups(existing, marker, preserve_empties=True)
        kept.extend(new_items)
        hooks[event] = kept
    data["hooks"] = hooks
    _mode_preserving_write(
        path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", 0o644
    )
    return True


def remove_flat_hooks(path, marker: str = MANAGED_MARKER, events=None) -> bool:
    """Cursor hooks.json 家族卸载：移除受管 hook 项；空骨架时才 unlink。

    `events` 给定时只从命名事件中移除（同事件内的外来项与其余事件原样保留），
    缺省移除全部受管项。仅当结果恰为 `{version, hooks}` 空骨架（无其余顶层
    键且无任何剩余 hook 项）时删除文件（符号链接除外：写穿空骨架到真实目标，
    绝不移除链接本身，也绝不删除链接指向的用户文件），否则保留（外来项/键
    原样）。非法 JSON 原样保留并返回 False；没有本工具管理的项时返回 False。
    """
    path = Path(path)
    if not path.is_file():
        return False
    data, invalid = _read_json_object_strict(path)
    if invalid:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    if not _strip_managed_events(hooks, marker, events, preserve_empties=True):
        return False
    if not hooks and set(data) <= {"version", "hooks"} and not path.is_symlink():
        path.unlink()
        return True
    data["hooks"] = hooks
    _mode_preserving_write(
        path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", 0o644
    )
    return True


# ---------- 路径与树复制 ----------


def skills_root_for(ctx, home_parts) -> Path:
    if ctx.dest is not None:
        return ctx.dest
    return Path.home().joinpath(*home_parts)


def commands_root_for(ctx, client: str, home_parts) -> Path:
    if ctx.dest is not None:
        return ctx.dest / client / "commands"
    return Path.home().joinpath(*home_parts)


def _safe_skill_child(target: Path, relpath: str) -> Path:
    """把 manifest/`ProductSpec` 中的 skill 相对路径限制在 target 内。"""
    if not isinstance(relpath, str) or not relpath:
        return None
    candidate = Path(relpath)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    return target / candidate


def _prune_empty_parents(path: Path, stop: Path) -> None:
    """删除因淘汰 managed 文件而变空的子目录（不越过 skill 根）。"""
    current = path
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _read_managed_manifest(target: Path):
    """读取 `<skill_dir>/.managed-manifest.json` 的 files 映射；缺失/损坏返回 None。"""
    path = target / MANAGED_MANIFEST_FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return None
    return {
        key: value
        for key, value in files.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def _write_managed_manifest(target: Path, spec: ProductSpec, files: dict) -> None:
    payload = {
        "v": 1,
        "tool": spec.tool,
        "files": dict(sorted(files.items())),
    }
    atomic_write_text(
        target / MANAGED_MANIFEST_FILE_NAME,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def _prune_obsolete_managed_files(target: Path, new_files: dict, prior,
                                  spec: ProductSpec, ctx) -> list:
    """淘汰旧版受管文件：严格按 manifest SHA-256 或首升级退役路径哨兵/哈希。

    绝不删除外来文件或用户已修改的文件（当前 SHA 与 manifest 记录不符即保留）。
    """
    removed: list = []
    if prior is not None:
        for relpath, recorded_sha in sorted(prior.items()):
            if relpath in new_files:
                continue
            path = _safe_skill_child(target, relpath)
            if path is None or path.is_symlink() or not path.is_file():
                continue
            try:
                current_sha = _sha256_file(path)
            except OSError:
                continue
            if current_sha != recorded_sha:
                continue  # 用户已修改：不删除
            try:
                path.unlink()
            except OSError:
                continue
            removed.append(relpath)
            _prune_empty_parents(path.parent, target)
    else:
        # 首升级引导（无先验 manifest）：精确退役路径仅识别候选，删除必须与
        # 已验证历史内容 SHA-256 逐字节一致；命中哨兵但哈希不符 → 报告并保留。
        kept_candidates: list = []
        for entry in spec.retired_legacy_files:
            path = _safe_skill_child(target, entry.relpath)
            if path is None or path.is_symlink() or not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            has_sentinel = False
            if entry.sentinel is not None:
                try:
                    has_sentinel = entry.sentinel in data.decode("utf-8")
                except UnicodeDecodeError:
                    has_sentinel = False
            exact_hash = (
                entry.sha256 is not None
                and _sha256_bytes(data) == entry.sha256
            )
            if exact_hash:
                try:
                    path.unlink()
                except OSError:
                    continue
                removed.append(entry.relpath)
                _prune_empty_parents(path.parent, target)
            elif has_sentinel:
                kept_candidates.append(entry.relpath)
        if kept_candidates and ctx is not None:
            ctx.notes.append(
                f"提示: 保留 {spec.display_name} 旧受管路径候选 "
                f"{', '.join(kept_candidates)}（含已知旧哨兵但内容哈希与历史版本"
                "不符，可能为用户已修改或外来文件，未删除）。"
            )
    if removed and ctx is not None:
        ctx.notes.append(
            f"提示: 已清理 {spec.display_name} 不再分发的受管旧文件: "
            f"{', '.join(removed)}"
        )
    return removed


def install_skill_tree(adapter, ctx) -> Path:
    """复制 SKILL.md + references/ + 引擎（+ topicdock 钩子）到产品技能目录；
    记录 `.managed-manifest.json`，并按 manifest/哨兵淘汰不再分发的旧受管文件。"""
    spec = spec_for(ctx)
    target = adapter.skills_root(ctx) / spec.skill_dir_name
    target.mkdir(parents=True, exist_ok=True)
    (target / "references").mkdir(exist_ok=True)
    (target / "scripts").mkdir(exist_ok=True)
    prior_manifest = _read_managed_manifest(target)
    installed: dict = {}

    def _copy(source: Path, relpath: str, executable: bool = False) -> None:
        destination = target / relpath
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        if executable:
            os.chmod(destination, 0o755)
        installed[relpath] = _sha256_file(destination)

    _copy(ctx.skill_md, "SKILL.md")
    for ref in sorted(ctx.references_dir.glob("*.md")):
        _copy(ref, f"references/{ref.name}")
    engine_rel = f"scripts/{spec.engine_script_name}"
    _copy(ctx.engine_path, engine_rel, executable=True)
    if spec.hook_script_source is not None and spec.hook_script_name:
        _copy(spec.hook_script_source, f"scripts/{spec.hook_script_name}")

    _prune_obsolete_managed_files(target, installed, prior_manifest, spec, ctx)
    _write_managed_manifest(target, spec, installed)
    return target


# ---------- 命令模板 ----------


def install_command_template(adapter, ctx) -> None:
    spec = spec_for(ctx)
    root = adapter.commands_root(ctx)
    if root is None:
        return
    target = root / spec.command_file_name
    if (
        target.is_file()
        and spec.command_sentinel not in target.read_text(encoding="utf-8")
    ):
        ctx.notes.append(
            f"提示: {target} 已存在且不是 {spec.display_name} 安装的命令模板（缺少"
            f"{spec.command_sentinel} 哨兵），已跳过不覆盖；如需接管请先手动删除该文件。"
        )
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ctx.template_path.read_text(encoding="utf-8"), encoding="utf-8")


def remove_command_template(adapter, ctx) -> None:
    """仅删除含本产品哨兵的命令模板；外来 / 不可读（非 UTF-8）文件不动。"""
    spec = spec_for(ctx)
    root = adapter.commands_root(ctx)
    if root is None:
        return
    target = root / spec.command_file_name
    try:
        if target.is_file() and spec.command_sentinel in target.read_text(encoding="utf-8"):
            target.unlink()
    except UnicodeDecodeError:
        return


def cleanup_legacy_cursor_command(ctx) -> None:
    """cursor 命令模板下线后的安装侧自愈：清理含哨兵的遗留文件。"""
    spec = spec_for(ctx)
    root = ctx.registry["cursor"].commands_root(ctx)
    target = root / spec.command_file_name
    try:
        if not target.is_file():
            return
        if spec.command_sentinel not in target.read_text(encoding="utf-8"):
            return
        target.unlink()
    except (OSError, UnicodeDecodeError):
        ctx.notes.append(
            f"提示: {target} 读取或删除失败，已保留原样"
            f"（可能为外来或非 UTF-8 文件）；{spec.display_name} 不再管理 cursor 命令模板。"
        )
        return
    ctx.notes.append(
        f"提示: 已清理遗留命令模板 {target}；Cursor 2.4 起斜杠入口由 skills 承载，"
        f"{spec.display_name} 不再安装 cursor 命令模板。"
    )


# ---------- 共享守则组 ----------


def remove_shared_group_rule(adapter, ctx, spec=None) -> None:
    """卸载共享守则：仍有同伴存活 → 把块重写为存活同伴的引擎路径；否则移除。"""
    spec = spec_for(ctx, spec)
    group = adapter.shared_rule_group
    if not group:
        return
    path = rule_file_for_group(group, ctx, spec)
    remaining = [
        name
        for name in SHARED_RULE_GROUPS[group]
        if name != adapter.name
        and ctx.registry[name].detect_installed(ctx, spec)
    ]
    if remaining:
        if has_block(path, spec):
            block_factory = getattr(ctx, "block_factory", None)
            survivor = ctx.registry[remaining[0]]
            survivor_skill = survivor.skills_root(ctx) / spec.skill_dir_name
            try:
                block = block_factory(survivor_skill) if block_factory else None
            except BaseException:  # noqa: BLE001 - 卸载不得因守则提取失败而中断
                block = None
            if block:
                injected = inject_block(path, block, spec, ctx.notes)
                if injected:
                    ctx.notes.append(
                        f"提示: {path} 守则块保留并改指向 {' / '.join(remaining)} 的已装引擎；"
                        "如不再使用请卸载对应客户端或手动删除该块。"
                    )
        return
    remove_block(path, spec, ctx.notes)
    if group == TRAE_RULES_GROUP:
        try:
            if path.is_file() and not path.read_text(encoding="utf-8").strip():
                path.unlink()
        except (OSError, UnicodeDecodeError):
            pass


# ---------- 守则投递端口（RuleDelivery） ----------


class RuleDelivery(ABC):
    """守则块投递端口：安装 / 卸载 / 校验（verify 返回错误字符串列表）。"""

    @abstractmethod
    def install(self, adapter, ctx, block_factory) -> None:
        raise NotImplementedError

    @abstractmethod
    def uninstall(self, adapter, ctx) -> None:
        raise NotImplementedError

    @abstractmethod
    def verify(self, adapter, ctx) -> list:
        raise NotImplementedError


class SharedGroupBlockRule(RuleDelivery):
    """共享守则组（agents_md / trae_rules）：同伴感知的块注入与卸载。"""

    def __init__(self, group, spec=None):
        self.group = group
        self.spec = spec or DEFAULT_SPEC

    def install(self, adapter, ctx, block_factory) -> None:
        skill_dir = adapter.skills_root(ctx) / self.spec.skill_dir_name
        inject_block(
            rule_file_for_group(self.group, ctx, self.spec),
            block_factory(skill_dir),
            self.spec,
            getattr(ctx, "notes", None),
        )

    def uninstall(self, adapter, ctx) -> None:
        remove_shared_group_rule(adapter, ctx, self.spec)

    def verify(self, adapter, ctx) -> list:
        return []


class OwnedBlockRule(RuleDelivery):
    """客户端独占的规则文件（如 CLAUDE.md）：直接注入/移除块。"""

    def __init__(self, path_fn, spec=None):
        self.path_fn = path_fn
        self.spec = spec or DEFAULT_SPEC

    def install(self, adapter, ctx, block_factory) -> None:
        skill_dir = adapter.skills_root(ctx) / self.spec.skill_dir_name
        inject_block(
            self.path_fn(ctx), block_factory(skill_dir), self.spec,
            getattr(ctx, "notes", None),
        )

    def uninstall(self, adapter, ctx) -> None:
        remove_block(self.path_fn(ctx), self.spec, getattr(ctx, "notes", None))

    def verify(self, adapter, ctx) -> list:
        return []


class ManagedRuleFile(RuleDelivery):
    """客户端规则目录下产品独占的规则文件（哨兵所有权 + 符号链接安全）。

    外来文件（begin 与 rule-managed 标记皆缺，或非 UTF-8）绝不覆盖/删除；
    仅剩标记行的文件（余量保留卸载所留）重装时在标记行后重挂块；升级只替换哨兵切片；
    符号链接写入其真实目标，空余量卸载只移除链接本身。
    """

    def __init__(self, client_name, rel_home_parts, filename, frontmatter=None,
                 spec=None):
        self.client_name = client_name
        self.rel_home_parts = tuple(rel_home_parts)
        self.filename = filename
        self.frontmatter = frontmatter
        self.spec = spec or DEFAULT_SPEC

    def path(self, ctx) -> Path:
        if ctx.dest is not None:
            return ctx.dest / self.client_name / "rules" / self.filename
        return Path.home().joinpath(*self.rel_home_parts, self.filename)

    def _fresh_text(self, block: str) -> str:
        head = f"{self.frontmatter}\n" if self.frontmatter is not None else ""
        return f"{head}{self.spec.rule_managed_sentinel}\n\n{block}"

    def install(self, adapter, ctx, block_factory) -> None:
        spec = self.spec
        path = self.path(ctx)
        block = block_factory(adapter.skills_root(ctx) / spec.skill_dir_name)
        if not path.exists():  # 含悬空/环路链接：写穿链接，环路与缺目标目录抛 OSError
            symlink_safe_atomic_write(path, self._fresh_text(block))
            return
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = None
        if (
            text is not None
            and spec.sentinel_begin not in text
            and spec.rule_managed_sentinel in text
        ):
            symlink_safe_atomic_write(path, self._insert_after_marker(text, block))
            return
        if text is None or spec.sentinel_begin not in text:
            ctx.notes.append(
                f"提示: 拒绝覆盖外来规则文件 {path}（不是 UTF-8 文本或缺少 "
                f"{spec.sentinel_begin} / {spec.rule_managed_sentinel} 哨兵，"
                f"非 {spec.display_name} 管理）；"
                f"如需由 {spec.display_name} 接管，请先手动删除该文件后重新运行安装。"
            )
            return
        begin = text.find(spec.sentinel_begin)
        stop = text.find(spec.sentinel_end, begin)
        if stop == -1:
            # 单产品规则文件既有修复语义：从残缺 begin 到 EOF 重挂完整块
            # （该文件只归属本产品，不含同伴产品块；共享守则文件走 fail-safe 跳过）。
            symlink_safe_atomic_write(path, text[:begin] + block)
            return
        block = block.rstrip("\n")  # 切片止于 end 哨兵，原尾随换行留在切片外
        symlink_safe_atomic_write(
            path,
            _splice_block(text, block, spec.sentinel_begin, spec.sentinel_end),
        )

    def _insert_after_marker(self, text: str, block: str) -> str:
        """余量保留卸载留下的文件：在首个标记行后空一行重挂块。

        end 哨兵后恒有换行；标记行后已有 ≥2 个换行时块占用其中两个，
        使 卸载→重装→卸载 字节稳定。
        """
        marker = self.spec.rule_managed_sentinel
        line_end = text.find("\n", text.find(marker))
        if line_end == -1:
            prefix, rest = text + "\n", ""
        else:
            prefix, rest = text[:line_end + 1], text[line_end + 1:]
        block_nl = block if block.endswith("\n") else block + "\n"
        if not rest.strip():
            return prefix + "\n" + block_nl
        if rest.startswith("\n\n"):
            return prefix + "\n" + block_nl + rest[2:]
        return prefix + "\n" + block_nl + rest

    def _user_remainder(self, stripped: str) -> str:
        rest = stripped
        if self.frontmatter is not None and rest.startswith(self.frontmatter):
            rest = rest[len(self.frontmatter):]
        return rest.replace(self.spec.rule_managed_sentinel, "", 1).strip()

    def uninstall(self, adapter, ctx) -> bool:
        """移除本产品规则块；返回卸载结果（False 表示块仍保留/不可判定，须 fail-safe）。"""
        spec = self.spec
        path = self.path(ctx)
        if not path.exists() and not path.is_symlink():
            return True  # 文件不存在：本产品块已不在
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if spec.sentinel_begin not in text:
            return True  # 外来文件/无本产品块：本产品块不在
        start = text.find(spec.sentinel_begin)
        if text.find(spec.sentinel_end, start) == -1:
            _report_incomplete_block(getattr(ctx, "notes", None), path, spec, "移除")
            return False
        stripped = _splice_block(text, "", spec.sentinel_begin, spec.sentinel_end)
        if self._user_remainder(stripped):
            symlink_safe_atomic_write(path, stripped.rstrip("\n") + "\n")
            return True
        if not path.is_symlink():
            path.unlink()
            return True
        target = _resolve_symlink_target(path)
        path.unlink()
        ctx.notes.append(
            f"提示: 已移除规则符号链接 {path}；其目标 {target} 保留未动"
            "（外部 dotfiles 文件请自行清理守则内容）。"
        )
        return True

    def verify(self, adapter, ctx) -> list:
        spec = self.spec
        path = self.path(ctx)
        if not path.exists():
            return [f"{spec.display_name} 规则文件缺失: {path}"]
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = None
        if (
            text is not None
            and spec.sentinel_begin not in text
            and spec.rule_managed_sentinel in text
        ):
            return [
                f"{spec.display_name} 规则文件 {path} 缺少守则块"
                f"（{spec.sentinel_begin}），请重新运行安装"
            ]
        if text is None or spec.sentinel_begin not in text:
            return [
                f"规则文件 {path} 不可读或缺少 {spec.sentinel_begin} 哨兵"
                f"（外来文件，未由 {spec.display_name} 管理）"
            ]
        return []


CURSOR_RULE_FILE = ManagedRuleFile(
    "cursor",
    (".cursor", "rules"),
    DEFAULT_SPEC.cursor_rule_filename,
    CURSOR_RULE_FRONTMATTER,
    spec=DEFAULT_SPEC,
)
GROK_RULE_FILE = ManagedRuleFile(
    "grok",
    (".grok", "rules"),
    DEFAULT_SPEC.grok_rule_filename,
    spec=DEFAULT_SPEC,
)
_KD_SPEC = PRODUCT_SPECS["knowledgedock"]
# topicdock 条目保持模块常量身份（tests 钉死 identity）；其余产品按 spec 惰性构建缓存，
# 使 TEST-ONLY 注入的 synthetic spec（如 legacy 退役机制测试）同样可用。
_CURSOR_RULE_FILES = {DEFAULT_SPEC.tool: CURSOR_RULE_FILE}
_GROK_RULE_FILES = {DEFAULT_SPEC.tool: GROK_RULE_FILE}


def cursor_rule_file(spec=None) -> ManagedRuleFile:
    spec = spec or DEFAULT_SPEC
    rule_file = _CURSOR_RULE_FILES.get(spec.tool)
    if rule_file is None:
        rule_file = ManagedRuleFile(
            "cursor",
            (".cursor", "rules"),
            spec.cursor_rule_filename,
            spec.cursor_rule_frontmatter,
            spec=spec,
        )
        _CURSOR_RULE_FILES[spec.tool] = rule_file
    return rule_file


def grok_rule_file(spec=None) -> ManagedRuleFile:
    spec = spec or DEFAULT_SPEC
    rule_file = _GROK_RULE_FILES.get(spec.tool)
    if rule_file is None:
        rule_file = ManagedRuleFile(
            "grok",
            (".grok", "rules"),
            spec.grok_rule_filename,
            spec=spec,
        )
        _GROK_RULE_FILES[spec.tool] = rule_file
    return rule_file


# ---------- Grok CLI config.toml 严格子集解析（3.9/3.10 无 tomllib） ----------

_TOML_WS = " \t"
_TOML_ASCII_CTRL = frozenset(chr(i) for i in range(32)) | {"\x7f"}
_TOML_ILLEGAL_STR_CHARS = _TOML_ASCII_CTRL - {"\t"}
_TOML_BARE_KEY_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)
_TOML_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_TOML_ESCAPES = {
    "b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\",
}
_TOML_TIME = r"([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9])(?:\.([0-9]{1,6})[0-9]*)?"
_TOML_DATETIME_RE = re.compile(
    r"([0-9]{4})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    r"(?:[Tt ]" + _TOML_TIME + r"(?:([Zz])|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))?)?"
)
_TOML_LOCALTIME_RE = re.compile(_TOML_TIME)
_TOML_NUMBER_RE = re.compile(
    r"0(?:x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*|b[01](?:_?[01])*|o[0-7](?:_?[0-7])*)"
    r"|[+-]?(?:0|[1-9](?:_?[0-9])*)"
    r"(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)?"
)
_TOML_LEAF = object()  # 非布尔、非表的值（字符串/数字/日期/静态数组/内联表）占位
_MISSING = object()


class TomlSubsetError(ValueError):
    """子集解析器无法确信解析的输入（调用方据此 fail-safe 为 False）。"""


class _TomlSubsetParser:
    """TOML 1.0 子集解析器（仅单行字符串/内联表，数组可跨行），表声明语义镜像 tomllib（重复声明/重定义即报错）。

    支持：注释、空行、`[table]` / `[[array]]` 表头、裸/引号/点分键、布尔、数字、
    单行基本/字面字符串、日期时间、数组（可跨行、可含注释）与单行内联表；多行字符串一律报错。
    """

    def __init__(self, text: str):
        self.src = text.replace("\r\n", "\n")
        self.pos = 0
        self.data: dict = {}
        self.explicit: set = set()
        self.pending: set = set()
        self.header: tuple = ()

    # ----- 词法 -----
    def _peek(self):
        return self.src[self.pos] if self.pos < len(self.src) else None

    def _skip_ws(self) -> None:
        while self._peek() is not None and self._peek() in _TOML_WS:
            self.pos += 1

    def _skip_comment(self) -> None:
        if self._peek() != "#":
            return
        self.pos += 1
        while self._peek() is not None and self._peek() != "\n":
            if self._peek() in _TOML_ILLEGAL_STR_CHARS:
                raise TomlSubsetError("注释含控制字符")
            self.pos += 1

    def _expect_line_end(self) -> None:
        self._skip_ws()
        self._skip_comment()
        char = self._peek()
        if char is None:
            return
        if char != "\n":
            raise TomlSubsetError("语句后应为换行")
        self.pos += 1

    # ----- 文档 -----
    def parse(self) -> dict:
        while True:
            self._skip_ws()
            char = self._peek()
            if char is None:
                return self.data
            if char == "\n":
                self.pos += 1
                continue
            if char in _TOML_BARE_KEY_CHARS or char in "\"'":
                self._key_value_rule(self.header)
            elif char == "[":
                self.explicit |= self.pending
                self.pending = set()
                if self.src.startswith("[[", self.pos):
                    self._array_table_rule()
                else:
                    self._table_rule()
            elif char != "#":
                raise TomlSubsetError("无效语句")
            self._expect_line_end()

    def _nest(self, key: tuple, root=None) -> dict:
        cont = self.data if root is None else root
        for part in key:
            if part not in cont:
                cont[part] = {}
            cont = cont[part]
            if root is None and isinstance(cont, list):
                cont = cont[-1]
            if not isinstance(cont, dict):
                raise TomlSubsetError("键背后不是表")
        return cont

    def _table_rule(self) -> None:
        self.pos += 1
        self._skip_ws()
        key = self._parse_key()
        if key in self.explicit:
            raise TomlSubsetError(f"重复声明表 {key}")
        self.explicit.add(key)
        self._nest(key)
        if self._peek() != "]":
            raise TomlSubsetError("表头缺少 ]")
        self.pos += 1
        self.header = key

    def _array_table_rule(self) -> None:
        self.pos += 2
        self._skip_ws()
        key = self._parse_key()
        self.explicit = {path for path in self.explicit if path[:len(key)] != key}
        self.explicit.add(key)
        parent = self._nest(key[:-1])
        existing = parent.get(key[-1], _MISSING)
        if existing is _MISSING:
            parent[key[-1]] = [{}]
        elif isinstance(existing, list):
            existing.append({})
        else:
            raise TomlSubsetError("数组表键背后不是数组表")
        if not self.src.startswith("]]", self.pos):
            raise TomlSubsetError("数组表头缺少 ]]")
        self.pos += 2
        self.header = key

    def _key_value_rule(self, header: tuple) -> None:
        key, value = self._parse_key_value_pair()
        for index in range(1, len(key)):
            container = header + key[:index]
            if container in self.explicit:
                raise TomlSubsetError(f"点分键重定义表 {container}")
            self.pending.add(container)
        nest = self._nest(header + key[:-1])
        if key[-1] in nest:
            raise TomlSubsetError("重复键")
        nest[key[-1]] = value

    # ----- 键 -----
    def _parse_key(self) -> tuple:
        parts = [self._parse_key_part()]
        self._skip_ws()
        while self._peek() == ".":
            self.pos += 1
            self._skip_ws()
            parts.append(self._parse_key_part())
            self._skip_ws()
        return tuple(parts)

    def _parse_key_part(self) -> str:
        char = self._peek()
        if char is not None and char in _TOML_BARE_KEY_CHARS:
            start = self.pos
            while self._peek() is not None and self._peek() in _TOML_BARE_KEY_CHARS:
                self.pos += 1
            return self.src[start:self.pos]
        if char == "'":
            return self._parse_literal_str()
        if char == '"':
            return self._parse_basic_str()
        raise TomlSubsetError("无效键")

    def _parse_key_value_pair(self):
        key = self._parse_key()
        if self._peek() != "=":
            raise TomlSubsetError("键后应为 =")
        self.pos += 1
        self._skip_ws()
        return key, self._parse_value()

    # ----- 值 -----
    def _parse_value(self):
        src, pos = self.src, self.pos
        char = self._peek()
        if char == '"':
            if src.startswith('"""', pos):
                raise TomlSubsetError("不支持多行字符串")
            self._parse_basic_str()
            return _TOML_LEAF
        if char == "'":
            if src.startswith("'''", pos):
                raise TomlSubsetError("不支持多行字符串")
            self._parse_literal_str()
            return _TOML_LEAF
        if src.startswith("true", pos):
            self.pos += 4
            return True
        if src.startswith("false", pos):
            self.pos += 5
            return False
        if char == "[":
            self._parse_array()
            return _TOML_LEAF
        if char == "{":
            self._parse_inline_table()
            return _TOML_LEAF
        match = _TOML_DATETIME_RE.match(src, pos)
        if match:
            self._check_datetime(match)
            self.pos = match.end()
            return _TOML_LEAF
        for regex in (_TOML_LOCALTIME_RE, _TOML_NUMBER_RE):
            match = regex.match(src, pos)
            if match:
                self.pos = match.end()
                return _TOML_LEAF
        if src[pos:pos + 3] in ("inf", "nan"):
            self.pos += 3
            return _TOML_LEAF
        if src[pos:pos + 4] in ("-inf", "+inf", "-nan", "+nan"):
            self.pos += 4
            return _TOML_LEAF
        raise TomlSubsetError("无效值")

    @staticmethod
    def _check_datetime(match) -> None:
        year, month, day = (int(match.group(i)) for i in (1, 2, 3))
        try:
            datetime.date(year, month, day)
        except ValueError as exc:
            raise TomlSubsetError("无效日期") from exc

    def _parse_basic_str(self) -> str:
        self.pos += 1
        out = []
        while True:
            char = self._peek()
            if char is None:
                raise TomlSubsetError("字符串未闭合")
            self.pos += 1
            if char == '"':
                return "".join(out)
            if char in _TOML_ILLEGAL_STR_CHARS:
                raise TomlSubsetError("字符串含控制字符")
            if char != "\\":
                out.append(char)
                continue
            escape = self._peek()
            self.pos += 1
            if escape is not None and escape in _TOML_ESCAPES:
                out.append(_TOML_ESCAPES[escape])
                continue
            width = {"u": 4, "U": 8}.get(escape)
            digits = self.src[self.pos:self.pos + width] if width else ""
            if not width or len(digits) != width or not _TOML_HEX_CHARS.issuperset(digits):
                raise TomlSubsetError("无效转义")
            code = int(digits, 16)
            if not (0 <= code <= 0xD7FF or 0xE000 <= code <= 0x10FFFF):
                raise TomlSubsetError("无效 Unicode 转义")
            out.append(chr(code))
            self.pos += width

    def _parse_literal_str(self) -> str:
        self.pos += 1
        start = self.pos
        while True:
            char = self._peek()
            if char is None:
                raise TomlSubsetError("字符串未闭合")
            if char == "'":
                self.pos += 1
                return self.src[start:self.pos - 1]
            if char in _TOML_ILLEGAL_STR_CHARS:
                raise TomlSubsetError("字符串含控制字符")
            self.pos += 1

    def _skip_array_ws(self) -> None:
        """数组内空白（tomllib 同款）：空格/制表符、换行与 `# 注释` 可任意混排；孤立 `\\r` 不在其内。"""
        while True:
            self._skip_ws()
            if self._peek() == "\n":
                self.pos += 1
            elif self._peek() == "#":
                self._skip_comment()
            else:
                return

    def _parse_array(self) -> None:
        self.pos += 1
        self._skip_array_ws()
        if self._peek() == "]":
            self.pos += 1
            return
        while True:
            self._parse_value()
            self._skip_array_ws()
            char = self._peek()
            if char == "]":
                self.pos += 1
                return
            if char != ",":
                raise TomlSubsetError("数组元素须以 , 分隔")
            self.pos += 1
            self._skip_array_ws()
            if self._peek() == "]":
                self.pos += 1
                return

    def _parse_inline_table(self) -> None:
        self.pos += 1
        table: dict = {}
        self._skip_ws()
        if self._peek() == "}":
            self.pos += 1
            return
        while True:
            key, value = self._parse_key_value_pair()
            nest = self._nest(key[:-1], root=table)
            if key[-1] in nest:
                raise TomlSubsetError("内联表重复键")
            nest[key[-1]] = value
            self._skip_ws()
            char = self._peek()
            if char == "}":
                self.pos += 1
                return
            if char != ",":
                raise TomlSubsetError("内联表须单行且以 , 分隔")
            self.pos += 1
            self._skip_ws()


def _toml_prescan_rejects(text: str) -> bool:
    """tomllib 与子集解析器共用的文本预扫描：多行字符串、括号不平衡、compat/cursor 键内联表 → 拒绝。

    整段词法扫描（跳过字符串与注释），括号深度跨行携带，故多行数组放行；
    仅深度 0 语句起首的 `键 = {` 才视为语句键，数组元素/内联表内的键不算。
    """
    if '"""' in text or "'''" in text:
        return True
    text = text.replace("\r\n", "\n")
    depth = 0
    stmt_start = 0
    key_seen = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "#":
            index = text.find("\n", index)
            if index < 0:
                break
            continue
        if char in "\"'":
            close = index + 1
            while close < len(text) and text[close] not in (char, "\n"):
                close += 2 if char == '"' and text[close] == "\\" else 1
            if close >= len(text) or text[close] != char:
                return True  # 单行字符串未闭合
            index = close + 1
            continue
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth < 0:
                return True
        elif char == "\n" and depth == 0:
            stmt_start, key_seen = index + 1, False
        elif char == "=" and depth == 0 and not key_seen:
            key_seen = True
            if _toml_inline_compat_value(text[stmt_start:index], text[index + 1:]):
                return True
        index += 1
    return depth != 0


def _toml_inline_compat_value(key_text: str, rest: str) -> bool:
    """语句 `键 = 值` 的值以 `{` 起首且末段键为 compat/cursor → True。"""
    if not rest.lstrip(_TOML_WS).startswith("{"):
        return False
    try:
        key = _TomlSubsetParser(key_text.strip(_TOML_WS))._parse_key()
    except TomlSubsetError:
        return False
    return bool(key) and key[-1] in ("compat", "cursor")


# ---------- cursor ↔ grok 全局规则共享策略 ----------

GROK_CURSOR_RULES_ENV = "GROK_CURSOR_RULES_ENABLED"
_ENV_TRUE = frozenset(("true", "1", "yes"))


class GlobalRuleSharingPolicy:
    """cursor ↔ grok 去重的单一裁决者（design C3）。

    仅当 Grok CLI 兼容加载 `~/.cursor/rules/*.mdc` 被**确信**启用、且 cursor 规则文件
    含 TopicDock 守则块时才抑制 `~/.grok/rules/topicdock.md`；任何不确定（未识别的
    环境变量值、不可读/非法/含 compat/cursor 内联表或多行字符串的 config.toml）都 fail-safe 为物化。
    """

    cursor_rule = CURSOR_RULE_FILE
    grok_rule = GROK_RULE_FILE

    @staticmethod
    def grok_config_path(ctx) -> Path:
        if ctx.dest is not None:
            return ctx.dest / "grok" / "config.toml"
        return Path.home() / ".grok" / "config.toml"

    @classmethod
    def grok_compat_cursor_rules_enabled(cls, ctx) -> bool:
        if ctx.dest is None:
            raw = os.environ.get(GROK_CURSOR_RULES_ENV)
            if raw:
                return raw.strip().lower() in _ENV_TRUE
        path = cls.grok_config_path(ctx)
        try:
            if not path.exists():
                return True
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return cls.compat_rules_from_text(text)

    @classmethod
    def compat_rules_from_text(cls, text: str, parse=None) -> bool:
        """预扫描后交给 tomllib（≥3.11）或严格子集解析器；`parse` 供测试强制指定解析器。"""
        if _toml_prescan_rejects(text):
            return False
        if parse is None:
            parse = cls.parse_with_tomllib if _tomllib is not None else cls.parse_with_subset
        return parse(text)

    @staticmethod
    def parse_with_subset(text: str) -> bool:
        try:
            data = _TomlSubsetParser(text).parse()
        except (TomlSubsetError, RecursionError):
            return False
        return _compat_rules_from_data(data)

    @staticmethod
    def parse_with_tomllib(text: str) -> bool:
        if _tomllib is None:
            raise RuntimeError("tomllib 需要 Python ≥ 3.11")
        try:
            data = _tomllib.loads(text)
        except (ValueError, RecursionError):
            return False
        return _compat_rules_from_data(data)

    @classmethod
    def cursor_rule_active(cls, ctx, spec=None) -> bool:
        spec = spec_for(ctx, spec)
        try:
            return (
                spec.sentinel_begin
                in cls.cursor_rule_for(spec).path(ctx).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError):
            return False

    @classmethod
    def cursor_rule_for(cls, spec=None):
        return cursor_rule_file(spec_for(None, spec))

    @classmethod
    def grok_rule_for(cls, spec=None):
        return grok_rule_file(spec_for(None, spec))

    @classmethod
    def should_suppress_grok_rule(cls, ctx, spec=None) -> bool:
        spec = spec_for(ctx, spec)
        return cls.grok_compat_cursor_rules_enabled(ctx) and cls.cursor_rule_active(
            ctx, spec
        )

    @staticmethod
    def installed_grok(ctx, spec=None):
        spec = spec_for(ctx, spec)
        grok = ctx.registry.get("grok") if ctx.registry is not None else None
        if grok is not None and grok.detect_installed(ctx, spec):
            return grok
        return None

    @classmethod
    def dedup_note(cls, ctx, spec=None) -> str:
        spec = spec_for(ctx, spec)
        return (
            f"提示: {cls.cursor_rule_for(spec).path(ctx)} 已含 {spec.display_name} 守则且 "
            f"Grok CLI 兼容加载 cursor 规则（[compat.cursor] rules）已启用，不再保留 "
            f"{cls.grok_rule_for(spec).path(ctx)}"
            "（避免 Grok CLI 重复加载守则）；若之后改为 [compat.cursor] rules = false"
            f"（或设置 {GROK_CURSOR_RULES_ENV}=false），请重新运行 "
            f"install.py --client grok --tool {spec.tool}。"
        )

    @classmethod
    def recovery_note(cls, ctx, spec=None) -> str:
        spec = spec_for(ctx, spec)
        return (
            f"提示: cursor 规则已移除，已为仍安装的 grok 恢复 "
            f"{cls.grok_rule_for(spec).path(ctx)}。"
        )


def _compat_rules_from_data(data) -> bool:
    node = data
    for part in ("compat", "cursor"):
        node = node.get(part, _MISSING)
        if node is _MISSING:
            return True
        if not isinstance(node, dict):
            return False
    rules = node.get("rules", _MISSING)
    return rules is _MISSING or rules is True


class GrokDedupRuleDelivery(RuleDelivery):
    """grok 规则投递：cursor 规则已被 Grok CLI 兼容加载时改为保留余量的清理。"""

    def __init__(self, inner, spec=None):
        self.inner = inner
        self.spec = spec or getattr(inner, "spec", DEFAULT_SPEC)

    def install(self, adapter, ctx, block_factory) -> None:
        if GlobalRuleSharingPolicy.should_suppress_grok_rule(ctx, self.spec):
            removed = self.inner.uninstall(adapter, ctx)
            if removed:
                ctx.notes.append(GlobalRuleSharingPolicy.dedup_note(ctx, self.spec))
            return
        self.inner.install(adapter, ctx, block_factory)

    def uninstall(self, adapter, ctx) -> None:
        self.inner.uninstall(adapter, ctx)

    def verify(self, adapter, ctx) -> list:
        errors = self.inner.verify(adapter, ctx)
        if not errors or GlobalRuleSharingPolicy.should_suppress_grok_rule(ctx, self.spec):
            return []
        return errors


class CursorDedupRuleDelivery(RuleDelivery):
    """cursor 规则投递：写入后清理已被兼容加载覆盖的 grok 规则，移除后为存活 grok 恢复。"""

    def __init__(self, inner, spec=None):
        self.inner = inner
        self.spec = spec or getattr(inner, "spec", DEFAULT_SPEC)

    def install(self, adapter, ctx, block_factory) -> None:
        self.inner.install(adapter, ctx, block_factory)
        grok = GlobalRuleSharingPolicy.installed_grok(ctx, self.spec)
        if grok is None or not GlobalRuleSharingPolicy.should_suppress_grok_rule(
            ctx, self.spec
        ):
            return
        removed = GlobalRuleSharingPolicy.grok_rule_for(self.spec).uninstall(grok, ctx)
        if removed:
            ctx.notes.append(GlobalRuleSharingPolicy.dedup_note(ctx, self.spec))

    def uninstall(self, adapter, ctx) -> None:
        removed = self.inner.uninstall(adapter, ctx)
        if not removed:
            # Cursor 块仍保留（残缺/不可判定）：绝不恢复 grok 规则，也不声称已移除。
            return
        grok = GlobalRuleSharingPolicy.installed_grok(ctx, self.spec)
        if grok is None:
            return
        block_factory = getattr(ctx, "block_factory", None)
        if block_factory is None:
            ctx.notes.append(
                f"提示: 无法为仍安装的 grok 恢复 "
                f"{GlobalRuleSharingPolicy.grok_rule_for(self.spec).path(ctx)}"
                f"（缺少守则块生成器）；请重新运行 install.py --client grok "
                f"--tool {self.spec.tool}。"
            )
            return
        grok_rule = GlobalRuleSharingPolicy.grok_rule_for(self.spec)
        grok_rule.install(grok, ctx, block_factory)
        if grok_rule.verify(grok, ctx) == []:
            ctx.notes.append(GlobalRuleSharingPolicy.recovery_note(ctx, self.spec))

    def verify(self, adapter, ctx) -> list:
        return self.inner.verify(adapter, ctx)


# ---------- 上下文与适配器 ----------


class InstallContext:
    """一次安装/卸载运行共享的路径、解释器与决策上下文（绑定单一 ProductSpec）。"""

    def __init__(self, *, dest, repo_root, skill_md, references_dir, engine_path,
                 hook_script_source, template_path, py_bin, hook_mode, shell,
                 notes, registry, spec=None, stop_guard_enabled=True):
        self.dest = dest
        self.repo_root = repo_root
        self.skill_md = skill_md
        self.references_dir = references_dir
        self.engine_path = engine_path
        self.hook_script_source = hook_script_source
        self.template_path = template_path
        self.py_bin = py_bin
        self.hook_mode = hook_mode
        self.shell = shell
        self.notes = notes
        self.registry = registry
        self.spec = spec or DEFAULT_SPEC
        self.selected = ()
        self.state_dir = None
        self.watermark_dir = None
        self.block_factory = None
        self.stop_guard_enabled = stop_guard_enabled


class ClientAdapter(ABC):
    """单一客户端适配器：路径契约 + 安装/卸载 + 钩子槽位（默认无钩子）。"""

    name = ""
    shared_rule_group = None  # type: ignore[assignment]
    installs_command = False
    supports_hooks = False
    host_marker = ""

    # ----- 路径契约（子类实现） -----
    @abstractmethod
    def skills_root(self, ctx) -> Path:
        raise NotImplementedError

    def commands_root(self, ctx):
        return None

    def memory_paths(self, ctx):
        spec = spec_for(ctx)
        if self.shared_rule_group and delivers_group_rules(self.shared_rule_group, spec):
            return [rule_file_for_group(self.shared_rule_group, ctx, spec)]
        return []

    # ----- 探测 -----
    def detect_host_installed(self) -> bool:
        if not self.host_marker:
            return False
        return Path.home().joinpath(*self.host_marker.split("/")).exists()

    def dest_marker_path(self, ctx, spec=None) -> Path:
        """`--dest` 模式下每客户端、每产品的安装标记（共享技能根无法按客户端区分）。"""
        spec = spec_for(ctx, spec)
        return ctx.dest / self.name / f".{spec.managed_by}-installed"

    def detect_installed(self, ctx, spec=None) -> bool:
        spec = spec_for(ctx, spec)
        if ctx.dest is not None:
            return self.dest_marker_path(ctx, spec).is_file()
        return (self.skills_root(ctx) / spec.skill_dir_name).is_dir()

    def detect_topicdock_installed(self, ctx) -> bool:
        """兼容旧方法名：默认检测 topicdock 产品安装状态。"""
        return self.detect_installed(ctx, DEFAULT_SPEC)

    # ----- 安装 -----
    def install(self, ctx, block_factory):
        spec = spec_for(ctx)
        skill_dir = install_skill_tree(self, ctx)
        if self.installs_command:
            install_command_template(self, ctx)
        self.after_install_artifacts(ctx, skill_dir, block_factory)
        delivery = self.rule_delivery(ctx)
        if delivery is not None:
            delivery.install(self, ctx, block_factory)
        wired = (
            self.install_hooks(ctx, skill_dir)
            if (self.supports_hooks and spec.installs_hooks)
            else False
        )
        if ctx.dest is not None:
            marker = self.dest_marker_path(ctx, spec)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(spec.managed_by + "\n", encoding="utf-8")
        return skill_dir, wired

    # ----- 卸载 -----
    def _remove_install_artifacts(self, ctx) -> None:
        spec = spec_for(ctx)
        if ctx.dest is not None:
            marker = self.dest_marker_path(ctx, spec)
            if marker.is_file():
                try:
                    marker.unlink()
                except OSError as exc:
                    # 标记移除失败时绝不删除共享技能树：保持标记/树一致（都保留）
                    # 并让卸载以非 0 状态上报，避免“已装但引擎缺失”的半态。
                    raise OSError(
                        f"无法移除安装标记 {marker}（{exc}）；"
                        "已保留共享技能树以维持一致性"
                    ) from exc
            elif marker.exists():
                raise OSError(
                    f"安装标记 {marker} 不是普通文件且无法移除；"
                    "已保留共享技能树以维持一致性"
                )
            shared = ctx.dest / spec.skill_dir_name
            others = [
                name
                for name in ctx.registry
                if name != self.name
                and ctx.registry[name].dest_marker_path(ctx, spec).is_file()
            ]
            if shared.is_dir() and not others:
                shutil.rmtree(shared)
            return
        target = self.skills_root(ctx) / spec.skill_dir_name
        if target.is_dir():
            shutil.rmtree(target)

    def uninstall(self, ctx) -> None:
        spec = spec_for(ctx)
        self._remove_install_artifacts(ctx)
        if self.installs_command:
            remove_command_template(self, ctx)
        self.after_uninstall_artifacts(ctx)
        delivery = self.rule_delivery(ctx)
        if delivery is not None:
            delivery.uninstall(self, ctx)
        if self.supports_hooks and spec.installs_hooks:
            self.uninstall_hooks(ctx)

    # ----- 模板钩子（默认无操作） -----
    def after_install_artifacts(self, ctx, skill_dir, block_factory) -> None:
        return None

    def after_uninstall_artifacts(self, ctx) -> None:
        return None

    def rule_delivery(self, ctx=None):
        spec = spec_for(ctx)
        if self.shared_rule_group and delivers_group_rules(self.shared_rule_group, spec):
            return SharedGroupBlockRule(self.shared_rule_group, spec)
        return None

    def verify_rules(self, ctx) -> list:
        delivery = self.rule_delivery(ctx)
        return delivery.verify(self, ctx) if delivery is not None else []

    # ----- 钩子槽位（默认无） -----
    def hooks_config_path(self, ctx):
        return None

    def hooks_present(self, ctx) -> bool:
        return False

    def install_hooks(self, ctx, skill_dir) -> bool:
        return False

    def uninstall_hooks(self, ctx) -> bool:
        return False
