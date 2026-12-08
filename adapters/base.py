"""Ports-and-Adapters 基础层（design M6/C6）。

`ClientAdapter` ABC 定义单一客户端的路径契约与安装/卸载操作；共享守则组
（`agents_md` / `trae_rules`）、命令模板所有权、钩子命令行构造、原子写与
JSON 宽容读取都集中在这里实现，供 `adapters/*.py` 与 `scripts/install.py` 复用。
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import uuid
from abc import ABC, abstractmethod
from pathlib import Path

SENTINEL_BEGIN = "<!-- topicdock:begin -->"
SENTINEL_END = "<!-- topicdock:end -->"
COMMAND_SENTINEL = "<!-- topicdock:command-managed -->"
MANAGED_BY = "topicdock"
MANAGED_MARKER = "--managed-by " + MANAGED_BY

AGENTS_MD_GROUP = "agents_md"
TRAE_RULES_GROUP = "trae_rules"
SHARED_RULE_GROUPS = {
    AGENTS_MD_GROUP: ("opencode", "cursor", "codex"),
    TRAE_RULES_GROUP: ("trae", "trae-cn"),
}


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


def read_json_object(path) -> dict:
    """宽容读取 JSON 对象；缺失 / 损坏 / 非对象 → 空 dict。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------- 守则块注入 ----------


def has_block(path) -> bool:
    path = Path(path)
    if not path.is_file():
        return False
    try:
        return SENTINEL_BEGIN in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def inject_block(path, block: str) -> None:
    """幂等注入/更新哨兵守则块；文件其余内容不动。"""
    path = Path(path)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    begin = text.find(SENTINEL_BEGIN)
    if begin != -1:
        end = text.find(SENTINEL_END, begin)
        if end != -1:
            updated = text[:begin] + block + text[end + len(SENTINEL_END):]
        else:  # 残缺块（有 begin 无 end）：丢弃 begin 起的全部内容再重挂
            updated = text[:begin] + block
    else:
        updated = (text.rstrip("\n") + "\n\n" + block) if text.strip() else block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(updated, encoding="utf-8")


def remove_block(path) -> bool:
    """解除守则块；文件不存在或无块返回 False。"""
    path = Path(path)
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    begin = text.find(SENTINEL_BEGIN)
    if begin == -1:
        return False
    end = text.find(SENTINEL_END, begin)
    if end != -1:
        updated = text[:begin] + text[end + len(SENTINEL_END):]
    else:
        updated = text[:begin]
    path.write_text(
        updated.rstrip("\n") + "\n" if updated.strip() else "", encoding="utf-8"
    )
    return True


def rule_file_for_group(group: str, ctx) -> Path:
    """共享守则组的规则文件。

    - 默认（无 `--dest`）：项目级 `<cwd>/AGENTS.md` 或 `<cwd>/.trae/rules/topicdock.md`。
    - `--dest <dir>`：重定向到 `<dir>/rules/<name>`，绝不触碰真实 cwd。
    """
    name = "topicdock.md" if group == TRAE_RULES_GROUP else "AGENTS.md"
    if ctx is not None and ctx.dest is not None:
        return ctx.dest / "rules" / name
    if group == TRAE_RULES_GROUP:
        return Path.cwd() / ".trae" / "rules" / "topicdock.md"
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


def _is_managed_hook_item(item) -> bool:
    """单个 hook 项是否由本工具管理（命令含 `--managed-by topicdock`）。"""
    return (
        isinstance(item, dict)
        and isinstance(item.get("command"), str)
        and MANAGED_MARKER in item["command"]
    )


def _split_groups(entries: list) -> tuple:
    """从事件数组中移除受管 hook 项并剪除空组，保留外来组/项与组级字段。

    事件数组元素应为 TRAE 文档化的 hook 组 `{matcher?, hooks: [...]}`；同时
    兼容旧版本写下的扁平受管项（直接删除，迁移到新组形态），其余扁平项原样保留。
    返回 `(kept_groups, changed)`。
    """
    kept: list = []
    changed = False
    for element in entries:
        if isinstance(element, dict) and isinstance(element.get("hooks"), list):
            inner = element["hooks"]
            kept_inner = [item for item in inner if not _is_managed_hook_item(item)]
            if len(kept_inner) != len(inner):
                changed = True
            if not kept_inner:
                continue
            if len(kept_inner) != len(inner):
                group = dict(element)
                group["hooks"] = kept_inner
                kept.append(group)
            else:
                kept.append(element)
        elif _is_managed_hook_item(element):
            changed = True  # 旧版扁平受管项：迁移时移除
        else:
            kept.append(element)
    return kept, changed


def has_managed_hooks(data: dict) -> bool:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for element in entries:
            if isinstance(element, dict) and isinstance(element.get("hooks"), list):
                if any(_is_managed_hook_item(item) for item in element["hooks"]):
                    return True
            elif _is_managed_hook_item(element):
                return True
    return False


def merge_managed_hooks(path, entries_by_event: dict) -> bool:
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
        kept, _changed = _split_groups(existing)
        kept.extend(new_groups)
        hooks[event] = kept
    data["hooks"] = hooks
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return True


def remove_managed_hooks(path) -> bool:
    """卸载：从各组内移除受管 hook 项，剪除空组；空事件键一并移除。

    非法 JSON 原样保留并返回 False；没有本工具管理的项时返回 False。
    """
    path = Path(path)
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if not raw.strip():
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        kept, event_changed = _split_groups(entries)
        if event_changed:
            changed = True
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not changed:
        return False
    if not hooks and set(data) <= {"version", "hooks"}:
        path.unlink()
        return True
    data["hooks"] = hooks
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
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


def install_skill_tree(adapter, ctx) -> Path:
    """复制 SKILL.md + references/ + 引擎与独立钩子到技能目录（覆盖语义）。"""
    target = adapter.skills_root(ctx) / "topicdock"
    target.mkdir(parents=True, exist_ok=True)
    (target / "references").mkdir(exist_ok=True)
    (target / "scripts").mkdir(exist_ok=True)
    shutil.copyfile(ctx.skill_md, target / "SKILL.md")
    for ref in sorted(ctx.references_dir.glob("*.md")):
        shutil.copyfile(ref, target / "references" / ref.name)
    engine_target = target / "scripts" / "topicdock.py"
    shutil.copyfile(ctx.engine_path, engine_target)
    os.chmod(engine_target, 0o755)
    shutil.copyfile(ctx.hook_script_source, target / "scripts" / "topicdock_hook.py")
    return target


# ---------- 命令模板 ----------


def install_command_template(adapter, ctx) -> None:
    root = adapter.commands_root(ctx)
    if root is None:
        return
    target = root / "topicdock.md"
    if target.is_file() and COMMAND_SENTINEL not in target.read_text(encoding="utf-8"):
        ctx.notes.append(
            f"提示: {target} 已存在且不是 TopicDock 安装的命令模板（缺少"
            f"{COMMAND_SENTINEL} 哨兵），已跳过不覆盖；如需接管请先手动删除该文件。"
        )
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(ctx.template_path.read_text(encoding="utf-8"), encoding="utf-8")


def remove_command_template(adapter, ctx) -> None:
    """仅删除含哨兵的命令模板；外来 / 不可读（非 UTF-8）文件不动。"""
    root = adapter.commands_root(ctx)
    if root is None:
        return
    target = root / "topicdock.md"
    try:
        if target.is_file() and COMMAND_SENTINEL in target.read_text(encoding="utf-8"):
            target.unlink()
    except UnicodeDecodeError:
        return


def cleanup_legacy_cursor_command(ctx) -> None:
    """cursor 命令模板下线后的安装侧自愈：清理含哨兵的遗留文件。"""
    root = ctx.registry["cursor"].commands_root(ctx)
    target = root / "topicdock.md"
    try:
        if not target.is_file():
            return
        if COMMAND_SENTINEL not in target.read_text(encoding="utf-8"):
            return
        target.unlink()
    except (OSError, UnicodeDecodeError):
        ctx.notes.append(
            f"提示: {target} 读取或删除失败，已保留原样"
            f"（可能为外来或非 UTF-8 文件）；TopicDock 不再管理 cursor 命令模板。"
        )
        return
    ctx.notes.append(
        f"提示: 已清理遗留命令模板 {target}；Cursor 2.4 起斜杠入口由 skills 承载，"
        "TopicDock 不再安装 cursor 命令模板。"
    )


# ---------- 共享守则组 ----------


def remove_shared_group_rule(adapter, ctx) -> None:
    """卸载共享守则：仍有同伴存活 → 把块重写为存活同伴的引擎路径；否则移除。"""
    group = adapter.shared_rule_group
    if not group:
        return
    path = rule_file_for_group(group, ctx)
    remaining = [
        name
        for name in SHARED_RULE_GROUPS[group]
        if name != adapter.name
        and ctx.registry[name].detect_topicdock_installed(ctx)
    ]
    if remaining:
        if has_block(path):
            block_factory = getattr(ctx, "block_factory", None)
            survivor = ctx.registry[remaining[0]]
            survivor_skill = survivor.skills_root(ctx) / "topicdock"
            try:
                block = block_factory(survivor_skill) if block_factory else None
            except BaseException:  # noqa: BLE001 - 卸载不得因守则提取失败而中断
                block = None
            if block:
                inject_block(path, block)
            ctx.notes.append(
                f"提示: {path} 守则块保留并改指向 {' / '.join(remaining)} 的已装引擎；"
                "如不再使用请卸载对应客户端或手动删除该块。"
            )
        return
    remove_block(path)
    if group == TRAE_RULES_GROUP:
        try:
            if path.is_file() and not path.read_text(encoding="utf-8").strip():
                path.unlink()
        except (OSError, UnicodeDecodeError):
            pass


# ---------- 上下文与适配器 ----------


class InstallContext:
    """一次安装/卸载运行共享的路径、解释器与决策上下文。"""

    def __init__(self, *, dest, repo_root, skill_md, references_dir, engine_path,
                 hook_script_source, template_path, py_bin, hook_mode, shell,
                 notes, registry):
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
        self.selected = ()
        self.state_dir = None
        self.watermark_dir = None
        self.block_factory = None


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
        if self.shared_rule_group:
            return [rule_file_for_group(self.shared_rule_group, ctx)]
        return []

    # ----- 探测 -----
    def detect_host_installed(self) -> bool:
        if not self.host_marker:
            return False
        return Path.home().joinpath(*self.host_marker.split("/")).exists()

    def dest_marker_path(self, ctx) -> Path:
        """`--dest` 模式下每客户端的安装标记（共享技能根无法按客户端区分）。"""
        return ctx.dest / self.name / ".topicdock-installed"

    def detect_topicdock_installed(self, ctx) -> bool:
        if ctx.dest is not None:
            return self.dest_marker_path(ctx).is_file()
        return (self.skills_root(ctx) / "topicdock").is_dir()

    # ----- 安装 -----
    def install(self, ctx, block_factory):
        skill_dir = install_skill_tree(self, ctx)
        if self.installs_command:
            install_command_template(self, ctx)
        if self.name == "cursor":
            cleanup_legacy_cursor_command(ctx)
        paths = self.memory_paths(ctx)
        if paths:
            block = block_factory(skill_dir)
            for path in paths:
                inject_block(path, block)
        wired = self.install_hooks(ctx, skill_dir) if self.supports_hooks else False
        if ctx.dest is not None:
            marker = self.dest_marker_path(ctx)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("topicdock\n", encoding="utf-8")
        return skill_dir, wired

    # ----- 卸载 -----
    def _remove_install_artifacts(self, ctx) -> None:
        if ctx.dest is not None:
            marker = self.dest_marker_path(ctx)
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
            shared = ctx.dest / "topicdock"
            others = [
                name
                for name in ctx.registry
                if name != self.name
                and ctx.registry[name].dest_marker_path(ctx).is_file()
            ]
            if shared.is_dir() and not others:
                shutil.rmtree(shared)
            return
        target = self.skills_root(ctx) / "topicdock"
        if target.is_dir():
            shutil.rmtree(target)

    def uninstall(self, ctx) -> None:
        self._remove_install_artifacts(ctx)
        if self.installs_command or self.name == "cursor":
            remove_command_template(self, ctx)
        if self.shared_rule_group:
            remove_shared_group_rule(self, ctx)
        elif self.name == "claude":
            remove_block(claude_rule_path(ctx))
        if self.supports_hooks:
            self.uninstall_hooks(ctx)

    # ----- 钩子槽位（默认无） -----
    def hooks_config_path(self, ctx):
        return None

    def hooks_present(self, ctx) -> bool:
        return False

    def install_hooks(self, ctx, skill_dir) -> bool:
        return False

    def uninstall_hooks(self, ctx) -> bool:
        return False
