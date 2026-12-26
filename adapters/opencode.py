"""OpenCode 适配器：Skill + `/topicdock` 命令 + `AGENTS.md`（agents_md 组）
+ OpenCode V2 薄插件（design M8/C3）。

插件目录 `~/.config/opencode/plugins/topicdock/`（`--dest` 下重定向到
`<dest>/opencode/plugins/topicdock/`）承载 `index.js` + `package.json` +
`plugin-config.json`（安装的绝对 Python 与 `topicdock_hook.py` 路径）。
宿主对裸目录自动发现（OQ1 已闭），绝不创建/编辑 `opencode.jsonc`；
`supports_hooks = True` 使插件走与 TRAE 钩子同一套同意门（`--no-hooks` /
`--upgrade-only` 保留）与 `managed-hooks.json` 清单口径。卸载按归属删除：
`index.js` 首行哨兵、`package.json` / `plugin-config.json` 的 `managed_by`
标记；外来同名文件原样保留。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from .base import (
    AGENTS_MD_GROUP,
    ClientAdapter,
    atomic_write_text,
    commands_root_for,
    read_json_object,
    skills_root_for,
    spec_for,
)

PLUGIN_INDEX_SENTINEL = "// topicdock:plugin-managed"
_PLUGIN_SOURCE_DIR = Path(__file__).resolve().parent / "opencode_plugin"
_PLUGIN_FILES = ("index.js", "package.json")

class OpenCodeAdapter(ClientAdapter):
    name = "opencode"
    shared_rule_group = AGENTS_MD_GROUP
    installs_command = True
    supports_hooks = True  # V2 薄插件即钩子接线载体（M8）
    host_marker = ".config/opencode"

    def skills_root(self, ctx) -> Path:
        return skills_root_for(ctx, (".config", "opencode", "skills"))

    def commands_root(self, ctx):
        return commands_root_for(
            ctx, self.name, (".config", "opencode", "commands")
        )

    # ----- V2 薄插件 -----

    def plugin_dir(self, ctx) -> Path:
        spec = spec_for(ctx)
        if ctx.dest is not None:
            return ctx.dest / self.name / "plugins" / spec.managed_by
        return (
            Path.home() / ".config" / "opencode" / "plugins" / spec.managed_by
        )

    def hooks_config_path(self, ctx):
        return self.plugin_dir(ctx) / "plugin-config.json"

    def hooks_present(self, ctx) -> bool:
        spec = spec_for(ctx)
        return read_json_object(self.hooks_config_path(ctx)).get("managed_by") == spec.managed_by

    @staticmethod
    def _plugin_index_sentinel(spec) -> str:
        """插件 index.js 首行哨兵：per-spec（默认产品回退到兼容常量）。"""
        return spec.plugin_sentinel or PLUGIN_INDEX_SENTINEL

    def _plugin_source_dir(self, spec) -> Path:
        return spec.hook_plugin_source_dir or _PLUGIN_SOURCE_DIR

    def _is_plugin_owned(self, path: Path, name: str, spec) -> bool:
        if name == "index.js":
            try:
                return path.read_text(encoding="utf-8").startswith(
                    self._plugin_index_sentinel(spec)
                )
            except (OSError, UnicodeDecodeError):
                return False
        return read_json_object(path).get("managed_by") == spec.managed_by

    def _plugin_config_text(self, ctx, skill_dir: Path) -> str:
        spec = spec_for(ctx)
        config = {
            "v": 1,
            "managed_by": spec.managed_by,
            "python_bin": ctx.py_bin,
            "hook_script": str(skill_dir / "scripts" / spec.hook_script_name),
        }
        if spec.installs_stop_hook:
            # 仅 topicdock 写停止守卫开关；ed/kd 配置内容保持既有字节形态。
            config["stop_guard"] = bool(ctx.stop_guard_enabled)
        return json.dumps(config, ensure_ascii=False, indent=2) + "\n"

    def install_hooks(self, ctx, skill_dir) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_hooks:
            return False
        if ctx.hook_mode == "off":
            return False
        if ctx.hook_mode == "preserve" and not self.hooks_present(ctx):
            return False
        target = self.plugin_dir(ctx)
        for name in _PLUGIN_FILES:
            path = target / name
            if path.is_file() and not self._is_plugin_owned(path, name, spec):
                ctx.notes.append(
                    f"提示: {path} 已存在且不是 {spec.display_name} 管理的插件文件"
                    f"（缺少{'首行哨兵' if name == 'index.js' else '归属标记'}），"
                    "已跳过插件安装不覆盖；如需接管请先手动删除该文件。"
                )
                return False
        target.mkdir(parents=True, exist_ok=True)
        source_dir = self._plugin_source_dir(spec)
        for name in _PLUGIN_FILES:
            shutil.copyfile(source_dir / name, target / name)
        atomic_write_text(target / "plugin-config.json", self._plugin_config_text(ctx, skill_dir))
        return True

    def uninstall_hooks(self, ctx) -> bool:
        spec = spec_for(ctx)
        if not spec.installs_hooks:
            return False
        target = self.plugin_dir(ctx)
        removed = False
        for name in (*_PLUGIN_FILES, "plugin-config.json"):
            path = target / name
            if path.is_file() and self._is_plugin_owned(path, name, spec):
                try:
                    path.unlink()
                    removed = True
                except OSError:
                    pass
        try:
            if target.is_dir() and not any(target.iterdir()):
                target.rmdir()
        except OSError:
            pass
        return removed
