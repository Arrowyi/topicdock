"""TRAE 适配器：`trae` 与 `trae-cn` 两个注册条目。

两者共享 `trae_rules` 守则组（同一个 `<cwd>/.trae/rules/topicdock.md`），
并各自把 `SessionStart` + `UserPromptSubmit` 幂等合并进
`~/.trae[-cn]/hooks.json`（`version: 1`、`type: "command"`、`--managed-by topicdock`
+ POSIX `{ ... || true ; }` 花括号组收尾（PowerShell 保持 `; exit 0`）；原子写；
既有非法 JSON 原样保留、绝不覆盖）。topicdock 产品且
停止守卫开启时额外接线 `PostToolUse` 与
`Stop`（组级 `loop_limit: 2`）；停止守卫关闭时主动移除本产品托管的这两事件。
PostToolUse 的 matcher 由协议数据 `post_tool_matcher(self.name)` 派生
（正则交替，各工具名逐一命中）。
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
from .protocol_loader import load_host_protocols


class _TraeBase(ClientAdapter):
    name = "trae"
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
        """TRAE `hooks.<Event>` = hook 组数组；每组 `{hooks: [{type, command}]}`。

        `installs_stop_hook` 产品（topicdock）且 `ctx.stop_guard_enabled` 时额外
        接线 `PostToolUse` / `Stop` 停止守卫两事件（组形态与基础事件一致）。
        """
        spec = spec_for(ctx)
        hook_script = str(skill_dir / "scripts" / spec.hook_script_name)
        entries = {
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
        if spec.installs_stop_hook and ctx.stop_guard_enabled:
            entries["PostToolUse"] = [
                {
                    "matcher": load_host_protocols().post_tool_matcher(self.name),
                    "hooks": [
                        {
                            "type": "command",
                            "command": build_hook_command(
                                ctx.py_bin,
                                hook_script,
                                ["post-tool-use", "--client", self.name, "--stdin"],
                                shell=ctx.shell,
                                managed_by=spec.managed_by,
                            ),
                        }
                    ],
                }
            ]
            entries["Stop"] = [
                {
                    "loop_limit": 2,
                    "hooks": [
                        {
                            "type": "command",
                            "command": build_hook_command(
                                ctx.py_bin,
                                hook_script,
                                ["stop-check", "--client", self.name, "--stdin"],
                                shell=ctx.shell,
                                managed_by=spec.managed_by,
                            ),
                        }
                    ],
                }
            ]
        return entries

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
        if spec.installs_stop_hook and not ctx.stop_guard_enabled:
            # 退出停止守卫：主动移除本产品此前托管的 PostToolUse/Stop（外来项原样）。
            remove_managed_hooks(
                path, self._marker(spec), events=["PostToolUse", "Stop"]
            )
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
