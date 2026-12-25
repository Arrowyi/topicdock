"""Claude Code 适配器：Skill + `/topicdock` 命令 + `<cwd>/CLAUDE.md`。"""

from __future__ import annotations

from pathlib import Path

from .base import (
    ClientAdapter,
    OwnedBlockRule,
    claude_rule_path,
    commands_root_for,
    skills_root_for,
    spec_for,
)


class ClaudeAdapter(ClientAdapter):
    name = "claude"
    installs_command = True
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
