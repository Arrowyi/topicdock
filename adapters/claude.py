"""Claude Code 适配器：Skill + `/topicdock` 命令 + `<cwd>/CLAUDE.md`
+ `~/.claude/settings.json` 钩子（design C5(2)/M5）。

钩子槽位仅对安装停止守卫的产品（topicdock）激活：`hooks_config_path` 返回
`None` 时 base 的 `install()` 不会把该客户端计入 wired。settings 家族
（`merge_settings_hooks` / `remove_settings_hooks`）绝不写 `version` 键、
绝不 unlink 文件、逐位保留权限并写穿符号链接；卸载只移除本产品托管项。
Windows 细节：Claude Code 的命令钩子默认跑在 Git Bash——命令一律以
`shell="posix"` 构造（绝不沿用 `ctx.shell`），保证 Windows 也产生 POSIX 引号。
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    ClientAdapter,
    OwnedBlockRule,
    build_hook_command,
    claude_rule_path,
    commands_root_for,
    has_managed_hooks,
    merge_settings_hooks,
    read_json_object,
    remove_settings_hooks,
    skills_root_for,
    spec_for,
)
from .protocol_loader import load_host_protocols


class ClaudeAdapter(ClientAdapter):
    name = "claude"
    installs_command = True
    supports_hooks = True
    host_marker = ".claude"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".claude", "skills"))

    def commands_root(self, ctx):
        return commands_root_for(ctx, self.name, (".claude", "commands"))

    def rule_delivery(self, ctx=None):
        spec = spec_for(ctx)
        if not spec.delivers_project_rule_files:
            return None
        return OwnedBlockRule(claude_rule_path, spec)

    def memory_paths(self, ctx):
        if not spec_for(ctx).delivers_project_rule_files:
            return []
        return [claude_rule_path(ctx)]

    # ----- 钩子槽位（仅 installs_stop_hook 产品） -----

    @staticmethod
    def _marker(spec) -> str:
        return "--managed-by " + spec.managed_by

    def hooks_config_path(self, ctx):
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return None
        if ctx.dest is not None:
            return ctx.dest / "claude" / "settings.json"
        return Path.home() / ".claude" / "settings.json"

    def hooks_present(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        return has_managed_hooks(
            read_json_object(self.hooks_config_path(ctx)), self._marker(spec)
        )

    def _entries(self, ctx, skill_dir) -> dict:
        """settings.json `hooks.<Event>` = hook 组数组（与 TRAE 同组形态）。

        停止守卫关闭时只接 SessionStart + UserPromptSubmit；开启时额外接
        `PostToolUse`（matcher 编辑/命令工具）与 `Stop`。命令一律 POSIX 引号。
        """
        spec = spec_for(ctx)
        hook_script = str(skill_dir / "scripts" / spec.hook_script_name)

        def command_item(args) -> dict:
            return {
                "type": "command",
                "command": build_hook_command(
                    ctx.py_bin,
                    hook_script,
                    args,
                    shell="posix",
                    managed_by=spec.managed_by,
                ),
            }

        entries = {
            "SessionStart": [{"hooks": [command_item(
                ["session-start", "--client", self.name, "--stdin"],
            )]}],
            "UserPromptSubmit": [{"hooks": [command_item(
                ["prompt-submit", "--client", self.name, "--stdin"],
            )]}],
        }
        if ctx.stop_guard_enabled:
            entries["PostToolUse"] = [{
                "matcher": load_host_protocols().post_tool_matcher(self.name),
                "hooks": [command_item(
                    ["post-tool-use", "--client", self.name, "--stdin"],
                )],
            }]
            entries["Stop"] = [{"hooks": [command_item(
                ["stop-check", "--client", self.name, "--stdin"],
            )]}]
        return entries

    def install_hooks(self, ctx, skill_dir) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        if ctx.hook_mode == "off":
            return False
        if ctx.hook_mode == "preserve" and not self.hooks_present(ctx):
            return False
        path = self.hooks_config_path(ctx)
        if not merge_settings_hooks(
            path, self._entries(ctx, skill_dir), self._marker(spec)
        ):
            ctx.notes.append(
                f"提示: {path} 不是合法 JSON，已跳过钩子写入并保留原文件；"
                "修复后重跑安装或加 --with-hooks 即可接线。"
            )
            return False
        if not ctx.stop_guard_enabled:
            # 退出停止守卫：主动移除本产品此前托管的 PostToolUse/Stop（外来项原样）。
            remove_settings_hooks(
                path, self._marker(spec), events=["PostToolUse", "Stop"]
            )
        return True

    def uninstall_hooks(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_stop_hook:
            return False
        # settings 家族卸载绝不 unlink 文件：其余键与外来钩子原样保留。
        return remove_settings_hooks(
            self.hooks_config_path(ctx), self._marker(spec)
        )
