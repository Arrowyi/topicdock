"""Cursor 适配器：Skill + `AGENTS.md`（agents_md 组）+ 遗留命令模板清理。

Cursor 2.4 起斜杠入口由 skills 承载：不再安装命令模板，仅清理含哨兵的遗留文件。
"""

from __future__ import annotations

from pathlib import Path

from .base import AGENTS_MD_GROUP, ClientAdapter, commands_root_for, skills_root_for


class CursorAdapter(ClientAdapter):
    name = "cursor"
    shared_rule_group = AGENTS_MD_GROUP
    installs_command = False
    host_marker = ".cursor"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".cursor", "skills"))

    def commands_root(self, ctx):
        # 仅为遗留哨兵文件清理/卸载定位；不再安装命令模板。
        return commands_root_for(ctx, self.name, (".cursor", "commands"))
