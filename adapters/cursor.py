"""Cursor（Grok Build Desktop）适配器：Skill + 用户级全局规则 `~/.cursor/rules/topicdock.mdc`
+ 遗留命令模板清理 + 遗留 `<cwd>/AGENTS.md` 守则块迁移。

Cursor 2.4 起斜杠入口由 skills 承载：不再安装命令模板，仅清理含哨兵的遗留文件。
cursor 已退出 agents_md 组：规则经 `CursorDedupRuleDelivery` 写入 `alwaysApply: true`
的全局 `.mdc`（`--dest` 下为 `<dest>/cursor/rules/topicdock.mdc`），并与 grok 去重。
非 `--dest` 安装/卸载时，`<cwd>/AGENTS.md` 中 Invoke 行指向本客户端引擎的遗留块
改指向仍安装的 opencode/codex，否则移除；其他客户端拥有的块绝不触碰。
钩子槽位仅对安装停止守卫的产品（topicdock）激活：`~/.cursor/hooks.json`
flat 五事件（sessionStart/beforeSubmitPrompt/postToolUse/afterAgentResponse/stop）
一体接线或一体移除；卸载按本产品托管标记移除、外来项原样。
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    AGENTS_MD_GROUP,
    SHARED_RULE_GROUPS,
    ClientAdapter,
    CursorDedupRuleDelivery,
    build_hook_command,
    cleanup_legacy_cursor_command,
    cursor_rule_file,
    commands_root_for,
    has_managed_hooks,
    inject_block,
    merge_flat_hooks,
    read_json_object,
    remove_block,
    remove_command_template,
    remove_flat_hooks,
    rule_file_for_group,
    skills_root_for,
    spec_for,
)
from .protocol_loader import load_host_protocols

_INVOKE_PREFIX = "- **Invoke**:"


class CursorAdapter(ClientAdapter):
    name = "cursor"
    shared_rule_group = None
    installs_command = False
    supports_hooks = True
    host_marker = ".cursor"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".cursor", "skills"))

    def rule_delivery(self, ctx=None):
        spec = spec_for(ctx)
        return CursorDedupRuleDelivery(cursor_rule_file(spec), spec)

    def after_install_artifacts(self, ctx, skill_dir, block_factory) -> None:
        cleanup_legacy_cursor_command(ctx)
        self._migrate_legacy_agents_md(ctx)

    def after_uninstall_artifacts(self, ctx) -> None:
        remove_command_template(self, ctx)
        self._migrate_legacy_agents_md(ctx)

    def commands_root(self, ctx):
        # 仅为遗留哨兵文件清理/卸载定位；不再安装命令模板。
        return commands_root_for(ctx, self.name, (".cursor", "commands"))

    # ----- 钩子槽位（仅 installs_stop_hook 产品，flat 家族） -----

    @staticmethod
    def _marker(spec) -> str:
        return "--managed-by " + spec.managed_by

    def hooks_config_path(self, ctx):
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return None
        if ctx.dest is not None:
            return ctx.dest / "cursor" / "hooks.json"
        return Path.home() / ".cursor" / "hooks.json"

    def hooks_present(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        return has_managed_hooks(
            read_json_object(self.hooks_config_path(ctx)), self._marker(spec)
        )

    def _entries(self, ctx, skill_dir) -> dict:
        """hooks.json `hooks.<Event>` = 扁平 hook 项数组（flat 家族，无组嵌套）。

        五事件一体为停止守卫包：sessionStart / beforeSubmitPrompt /
        postToolUse（item 级 matcher 由协议数据
        `post_tool_matcher("cursor")` 派生：``Write|StrReplace|EditNotebook|Shell``）
        / afterAgentResponse / stop（item 级 `loop_limit: null`）。命令沿用
        `ctx.shell`（无 Git Bash 覆盖——那是 claude 独有细节）。
        """
        spec = spec_for(ctx)
        hook_script = str(skill_dir / "scripts" / spec.hook_script_name)

        def command_item(args, **extra) -> dict:
            item = {
                "type": "command",
                "command": build_hook_command(
                    ctx.py_bin,
                    hook_script,
                    args,
                    shell=ctx.shell,
                    managed_by=spec.managed_by,
                ),
            }
            item.update(extra)
            return item

        return {
            "sessionStart": [command_item(
                ["session-start", "--client", self.name, "--stdin"],
            )],
            "beforeSubmitPrompt": [command_item(
                ["before-prompt", "--client", self.name, "--stdin"],
            )],
            "postToolUse": [command_item(
                ["post-tool-use", "--client", self.name, "--stdin"],
                matcher=load_host_protocols().post_tool_matcher(self.name),
            )],
            "afterAgentResponse": [command_item(
                ["after-response", "--client", self.name, "--stdin"],
            )],
            "stop": [command_item(
                ["stop-check", "--client", self.name, "--stdin"],
                loop_limit=None,
            )],
        }

    def install_hooks(self, ctx, skill_dir) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        if ctx.hook_mode == "off":
            return False
        if ctx.hook_mode == "preserve" and not self.hooks_present(ctx):
            return False
        path = self.hooks_config_path(ctx)
        if ctx.stop_guard_enabled:
            if not merge_flat_hooks(
                path, self._entries(ctx, skill_dir), self._marker(spec)
            ):
                ctx.notes.append(
                    f"提示: {path} 不是合法 JSON，已跳过钩子写入并保留原文件；"
                    "修复后重跑安装或加 --with-hooks 即可接线。"
                )
                return False
            return True
        # 退出停止守卫：五事件一体移除（events=None = 全部受管项，外来项原样），
        # 客户端仍算接线（wired），清单条目保留并记 stop_guard: false。
        remove_flat_hooks(path, self._marker(spec))
        return True

    def uninstall_hooks(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        return remove_flat_hooks(self.hooks_config_path(ctx), self._marker(spec))

    # ----- 遗留 <cwd>/AGENTS.md 迁移（design C4） -----

    def _owns_legacy_block(self, ctx, text: str) -> bool:
        spec = spec_for(ctx)
        begin_marker = spec.sentinel_begin
        end_marker = spec.sentinel_end
        begin = text.find(begin_marker)
        if begin == -1:
            return False
        end = text.find(end_marker, begin)
        if end == -1:
            return False
        engine = str(
            self.skills_root(ctx) / spec.skill_dir_name / "scripts" / spec.engine_script_name
        )
        return any(
            line.startswith(_INVOKE_PREFIX) and engine in line
            for line in text[begin:end].splitlines()
        )

    def _migrate_legacy_agents_md(self, ctx) -> None:
        # --dest 下各客户端共享 <dest>/<product> 引擎，无法按路径判定归属。
        if ctx.dest is not None:
            return
        spec = spec_for(ctx)
        path = rule_file_for_group(AGENTS_MD_GROUP, ctx, spec)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        if not self._owns_legacy_block(ctx, text):
            return
        peers = [
            name
            for name in SHARED_RULE_GROUPS[AGENTS_MD_GROUP]
            if ctx.registry[name].detect_installed(ctx, spec)
        ]
        if not peers:
            remove_block(path, spec, ctx.notes)
            ctx.notes.append(
                f"提示: 已从 {path} 移除 cursor 遗留守则块（cursor 现改用全局规则 "
                f"{cursor_rule_file(spec).path(ctx)}），其余内容保留。"
            )
            return
        block_factory = getattr(ctx, "block_factory", None)
        if block_factory is None:
            return
        survivor_skill = (
            ctx.registry[peers[0]].skills_root(ctx) / spec.skill_dir_name
        )
        inject_block(path, block_factory(survivor_skill), spec, ctx.notes)
        ctx.notes.append(
            f"提示: {path} 中的 cursor 遗留守则块已改指向 {peers[0]} 的已装引擎"
            f"（cursor 现改用全局规则 {cursor_rule_file(spec).path(ctx)}）。"
        )
