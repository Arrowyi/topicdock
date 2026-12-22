"""Grok CLI 适配器：Skill `~/.grok/skills/topicdock` + 用户级全局规则 `~/.grok/rules/topicdock.md`。

Grok CLI 在所有项目（含未信任目录）加载 `~/.grok/rules/*.md`，且默认经
`[compat.cursor] rules` 兼容加载 `~/.cursor/rules/*.mdc`：规则经
`GrokDedupRuleDelivery` 投递，cursor 守则已被兼容加载时不再保留 grok 规则（去重）。
`--dest` 下规则为 `<dest>/grok/rules/topicdock.md`，兼容配置只读 `<dest>/grok/config.toml`。
无命令模板、无钩子（宿主钩子不支持提示词前上下文注入）。
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    ClientAdapter,
    GrokDedupRuleDelivery,
    grok_rule_file,
    skills_root_for,
    spec_for,
)


class GrokAdapter(ClientAdapter):
    name = "grok"
    shared_rule_group = None
    installs_command = False
    supports_hooks = False
    host_marker = ".grok"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".grok", "skills"))

    def rule_delivery(self, ctx=None):
        spec = spec_for(ctx)
        return GrokDedupRuleDelivery(grok_rule_file(spec), spec)
