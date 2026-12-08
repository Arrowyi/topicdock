"""Codex 适配器：项目级 Skill 根 `<cwd>/.agents/skills` + `AGENTS.md`（agents_md 组）。

Codex 官方已弃用 custom prompts：不安装命令模板，也不写 `~/.codex`。
"""

from __future__ import annotations

from pathlib import Path

from .base import AGENTS_MD_GROUP, ClientAdapter


class CodexAdapter(ClientAdapter):
    name = "codex"
    shared_rule_group = AGENTS_MD_GROUP
    installs_command = False
    host_marker = ".codex"

    def skills_root(self, ctx) -> Path:
        if ctx.dest is not None:
            return ctx.dest
        return Path.cwd() / ".agents" / "skills"
