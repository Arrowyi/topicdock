"""Cursor（Grok Build Desktop）适配器：Skill + 用户级全局规则 `~/.cursor/rules/topicdock.mdc`
+ 遗留命令模板清理 + 遗留 `<cwd>/AGENTS.md` 守则块迁移。

Cursor 2.4 起斜杠入口由 skills 承载：不再安装命令模板，仅清理含哨兵的遗留文件。
cursor 已退出 agents_md 组：规则经 `CursorDedupRuleDelivery` 写入 `alwaysApply: true`
的全局 `.mdc`（`--dest` 下为 `<dest>/cursor/rules/topicdock.mdc`），并与 grok 去重。
非 `--dest` 安装/卸载时，`<cwd>/AGENTS.md` 中 Invoke 行指向本客户端引擎的遗留块
改指向仍安装的 opencode/codex，否则移除；其他客户端拥有的块绝不触碰。
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    AGENTS_MD_GROUP,
    CURSOR_RULE_FILE,
    SENTINEL_BEGIN,
    SENTINEL_END,
    SHARED_RULE_GROUPS,
    ClientAdapter,
    CursorDedupRuleDelivery,
    cleanup_legacy_cursor_command,
    commands_root_for,
    inject_block,
    remove_block,
    remove_command_template,
    rule_file_for_group,
    skills_root_for,
)

_INVOKE_PREFIX = "- **Invoke**:"


class CursorAdapter(ClientAdapter):
    name = "cursor"
    shared_rule_group = None
    installs_command = False
    host_marker = ".cursor"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".cursor", "skills"))

    def rule_delivery(self):
        return CursorDedupRuleDelivery(CURSOR_RULE_FILE)

    def after_install_artifacts(self, ctx, skill_dir, block_factory) -> None:
        cleanup_legacy_cursor_command(ctx)
        self._migrate_legacy_agents_md(ctx)

    def after_uninstall_artifacts(self, ctx) -> None:
        remove_command_template(self, ctx)
        self._migrate_legacy_agents_md(ctx)

    def commands_root(self, ctx):
        # 仅为遗留哨兵文件清理/卸载定位；不再安装命令模板。
        return commands_root_for(ctx, self.name, (".cursor", "commands"))

    # ----- 遗留 <cwd>/AGENTS.md 迁移（design C4） -----

    def _owns_legacy_block(self, ctx, text: str) -> bool:
        begin = text.find(SENTINEL_BEGIN)
        if begin == -1:
            return False
        end = text.find(SENTINEL_END, begin)
        if end == -1:
            return False
        engine = str(self.skills_root(ctx) / "topicdock" / "scripts" / "topicdock.py")
        return any(
            line.startswith(_INVOKE_PREFIX) and engine in line
            for line in text[begin:end].splitlines()
        )

    def _migrate_legacy_agents_md(self, ctx) -> None:
        # --dest 下各客户端共享 <dest>/topicdock 引擎，无法按路径判定归属。
        if ctx.dest is not None:
            return
        path = rule_file_for_group(AGENTS_MD_GROUP, ctx)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        if not self._owns_legacy_block(ctx, text):
            return
        peers = [
            name
            for name in SHARED_RULE_GROUPS[AGENTS_MD_GROUP]
            if ctx.registry[name].detect_topicdock_installed(ctx)
        ]
        if not peers:
            remove_block(path)
            ctx.notes.append(
                f"提示: 已从 {path} 移除 cursor 遗留守则块（cursor 现改用全局规则 "
                f"{CURSOR_RULE_FILE.path(ctx)}），其余内容保留。"
            )
            return
        block_factory = getattr(ctx, "block_factory", None)
        if block_factory is None:
            return
        survivor_skill = ctx.registry[peers[0]].skills_root(ctx) / "topicdock"
        inject_block(path, block_factory(survivor_skill))
        ctx.notes.append(
            f"提示: {path} 中的 cursor 遗留守则块已改指向 {peers[0]} 的已装引擎"
            f"（cursor 现改用全局规则 {CURSOR_RULE_FILE.path(ctx)}）。"
        )
