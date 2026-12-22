"""TRAE 适配器：`trae` 与 `trae-cn` 两个注册条目。

两者共享 `trae_rules` 守则组（同一个 `<cwd>/.trae/rules/topicdock.md`），
并各自把 `SessionStart` + `UserPromptSubmit` 幂等合并进
`~/.trae[-cn]/hooks.json`（`version: 1`、`type: "command"`、`--managed-by topicdock`
+ `; exit 0`；原子写；既有非法 JSON 原样保留、绝不覆盖）。
"""

from __future__ import annotations

from pathlib import Path

from .base import (
    TRAE_RULES_GROUP,
    ClientAdapter,
    build_hook_command,
    commands_root_for,
    has_managed_hooks,
    merge_managed_hooks,
    read_json_object,
    remove_managed_hooks,
    skills_root_for,
    spec_for,
)


class _TraeBase(ClientAdapter):
    shared_rule_group = TRAE_RULES_GROUP
    installs_command = True
    supports_hooks = True
    home_dir_name = ".trae"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (self.home_dir_name, "skills"))

    def commands_root(self, ctx):
        return commands_root_for(
            ctx, self.name, (self.home_dir_name, "commands")
        )

    def hooks_config_path(self, ctx):
        if ctx.dest is not None:
            return ctx.dest / self.name / "hooks.json"
        return Path.home() / self.home_dir_name / "hooks.json"

    @staticmethod
    def _marker(spec) -> str:
        return "--managed-by " + spec.managed_by

    def _entries(self, ctx, skill_dir) -> dict:
        """TRAE `hooks.<Event>` = hook 组数组；每组 `{hooks: [{type, command}]}`。"""
        spec = spec_for(ctx)
        hook_script = str(skill_dir / "scripts" / spec.hook_script_name)
        return {
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": build_hook_command(
                                ctx.py_bin,
                                hook_script,
                                ["session-start", "--client", self.name, "--stdin"],
                                shell=ctx.shell,
                                managed_by=spec.managed_by,
                            ),
                        }
                    ]
                }
            ],
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": build_hook_command(
                                ctx.py_bin,
                                hook_script,
                                ["prompt-submit", "--client", self.name, "--stdin"],
                                shell=ctx.shell,
                                managed_by=spec.managed_by,
                            ),
                        }
                    ]
                }
            ],
        }

    def hooks_present(self, ctx) -> bool:
        spec = spec_for(ctx)
        return has_managed_hooks(
            read_json_object(self.hooks_config_path(ctx)), self._marker(spec)
        )

    def install_hooks(self, ctx, skill_dir) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_hooks:
            return False
        if ctx.hook_mode == "off":
            return False
        if ctx.hook_mode == "preserve" and not self.hooks_present(ctx):
            return False
        path = self.hooks_config_path(ctx)
        if not merge_managed_hooks(
            path, self._entries(ctx, skill_dir), self._marker(spec)
        ):
            ctx.notes.append(
                f"提示: {path} 不是合法 JSON，已跳过钩子写入并保留原文件；"
                "修复后重跑安装或加 --with-hooks 即可接线。"
            )
            return False
        return True

    def uninstall_hooks(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_hooks:
            return False
        return remove_managed_hooks(self.hooks_config_path(ctx), self._marker(spec))


class TraeAdapter(_TraeBase):
    name = "trae"
    host_marker = ".trae"


class TraeCnAdapter(_TraeBase):
    name = "trae-cn"
    home_dir_name = ".trae-cn"
    host_marker = ".trae-cn"
