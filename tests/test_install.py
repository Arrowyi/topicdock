"""M8/M5 安装测试 —— tests.test_install：七 client 各自独立技能目录（cursor 全局
~/.cursor/skills、grok 全局 ~/.grok/skills、codex 项目级 <cwd>/.agents/skills、
trae/trae-cn 全局根）、哨兵块幂等、按记忆文件定义的 uninstall 归属（AGENTS.md 由
opencode/codex 跨 client 探测 / CLAUDE.md 仅 claude / trae_rules 共享规则探测 /
cursor、grok 用户级全局规则文件 + cursor↔grok 去重）、引擎执行位、全局库自动初始化、td 链接、自动
build、/topicdock 命令模板（claude/opencode/trae/trae-cn；cursor 已下线，含哨兵的
遗留文件在安装/卸载时自动清理，codex 无）、TRAE hooks.json 幂等合并、
managed-hooks.json 清单与注册表驱动的多客户端 flag、OpenCode V2 薄插件
（plugins/topicdock/：index.js + package.json + plugin-config.json）。"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

import topicdock

from tests.util import TopicDockTestCase, make_store, run_cli_json

_REPO_ROOT = Path(__file__).resolve().parent.parent
_INSTALL = _REPO_ROOT / "scripts" / "install.py"
_INSTALL_SH = _REPO_ROOT / "scripts" / "install.sh"
_SKILL_MD = _REPO_ROOT / "SKILL.md"
_TEMPLATE = _REPO_ROOT / "scripts" / "templates" / "topicdock-command.md"

SENTINEL_BEGIN = "<!-- topicdock:begin -->"
SENTINEL_END = "<!-- topicdock:end -->"
COMMAND_SENTINEL = "<!-- topicdock:command-managed -->"
RULE_MANAGED_SENTINEL = "<!-- topicdock:rule-managed -->"
ALL_CLIENTS = ("claude", "opencode", "cursor", "codex", "trae", "trae-cn", "grok")

SKILL_DIR_FILES = (
    "SKILL.md",
    "references/markdown-spec.md",
    "references/cli-contract.md",
    "scripts/topicdock.py",
    "scripts/topicdock_hook.py",
)


def run_install(*cli_args: str) -> subprocess.CompletedProcess:
    """在隔离 cwd/HOME 下以子进程运行 scripts/install.py（继承环境）。"""
    return subprocess.run(
        [sys.executable, str(_INSTALL), *cli_args],
        capture_output=True, text=True,
    )


class InstallLayoutTestCase(TopicDockTestCase):
    """六 client 目录/文件落位 + 记忆文件注入断言。"""

    def setUp(self) -> None:
        super().setUp()
        self._sync_env_backup = {
            key: os.environ.get(key)
            for key in (
                "OPENCODE_SESSION_ID",
                "TOPICDOCK_SESSION_ID",
                "TOPICDOCK_CLIENT",
                "XDG_STATE_HOME",
                "TOPICDOCK_WATERMARK_DIR",
                "GROK_CURSOR_RULES_ENABLED",
            )
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        self.addCleanup(self._restore_sync_env)

    def _restore_sync_env(self) -> None:
        for key, value in self._sync_env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @property
    def state_dir(self) -> Path:
        return self.state_home / "topicdock"

    @property
    def manifest_path(self) -> Path:
        return self.state_dir / "managed-hooks.json"

    def _skill_root(self, client: str) -> Path:
        return {
            "claude": self.home_dir / ".claude" / "skills" / "topicdock",
            "opencode": self.home_dir / ".config" / "opencode" / "skills" / "topicdock",
            # cursor 全局技能目录
            "cursor": self.home_dir / ".cursor" / "skills" / "topicdock",
            # codex 官方项目级技能根
            "codex": self.workspace_dir / ".agents" / "skills" / "topicdock",
            "trae": self.home_dir / ".trae" / "skills" / "topicdock",
            "trae-cn": self.home_dir / ".trae-cn" / "skills" / "topicdock",
            "grok": self.home_dir / ".grok" / "skills" / "topicdock",
        }[client]

    def _engine(self, client: str) -> str:
        return str(self._skill_root(client) / "scripts" / "topicdock.py")

    def _agents_md(self) -> Path:
        return self.workspace_dir / "AGENTS.md"

    def _cursor_rule(self) -> Path:
        return self.home_dir / ".cursor" / "rules" / "topicdock.mdc"

    def _grok_rule(self) -> Path:
        return self.home_dir / ".grok" / "rules" / "topicdock.md"

    def _memory_file(self, client: str) -> Path:
        if client == "cursor":
            return self._cursor_rule()
        if client == "grok":
            return self._grok_rule()
        return self.workspace_dir / ("CLAUDE.md" if client == "claude" else "AGENTS.md")

    def _assert_global_rule(self, client: str) -> None:
        """cursor/grok 用户级全局规则：标记行 + 守则块 + 指向本客户端引擎；.mdc 带 alwaysApply。"""
        self._assert_block(client)
        text = self._memory_file(client).read_text(encoding="utf-8")
        self.assertIn(RULE_MANAGED_SENTINEL, text)
        self.assertIn(self._engine(client), text)
        if client == "cursor":
            self.assertTrue(text.startswith("---\n"), "cursor 规则必须以 frontmatter 开头")
            frontmatter = text.split("---", 2)[1]
            self.assertIn("alwaysApply: true", frontmatter)

    def _command_path(self, client: str) -> Path:
        return {
            "claude": self.home_dir / ".claude" / "commands" / "topicdock.md",
            "opencode": self.home_dir / ".config" / "opencode" / "commands" / "topicdock.md",
            "cursor": self.home_dir / ".cursor" / "commands" / "topicdock.md",
            "trae": self.home_dir / ".trae" / "commands" / "topicdock.md",
            "trae-cn": self.home_dir / ".trae-cn" / "commands" / "topicdock.md",
        }[client]

    def _hooks_path(self, client: str) -> Path:
        return {
            "trae": self.home_dir / ".trae" / "hooks.json",
            "trae-cn": self.home_dir / ".trae-cn" / "hooks.json",
        }[client]

    def _trae_rule(self) -> Path:
        return self.workspace_dir / ".trae" / "rules" / "topicdock.md"

    def _assert_skill_layout(self, client: str) -> None:
        root = self._skill_root(client)
        for rel in SKILL_DIR_FILES:
            self.assertTrue((root / rel).is_file(), f"{client} 缺少 {rel}")
        # 不复制分片与 build.py（只复制构建产物）
        self.assertFalse((root / "scripts" / "layers").exists())
        self.assertFalse((root / "scripts" / "build.py").exists())

    def _assert_block(self, client: str, count: int = 1) -> None:
        text = self._memory_file(client).read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), count)
        self.assertEqual(text.count(SENTINEL_END), count)
        self.assertIn("## TopicDock Resident Rules (auto-injected by scripts/install.py; do not edit manually)", text)
        self.assertIn("- **TopicDock Read (Mount)**:", text)
        self.assertIn("- **TopicDock Trace (Lineage)**:", text)
        self.assertIn("- **TopicDock Write (Distill)**:", text)
        self.assertIn("td exit codes: 0=OK", text)
        self.assertIn("- **Invoke**: `python3", text)
        self.assertIn("- **Exit codes**: td exit codes:", text)
        self.assertIn("scripts/topicdock.py", text)


class TestInstallLayout(InstallLayoutTestCase):
    def test_install_claude(self):
        proc = run_install("--client", "claude")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("claude")
        self._assert_block("claude")

    def test_install_opencode(self):
        proc = run_install("--client", "opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("opencode")
        self._assert_block("opencode")

    def test_install_cursor(self):
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("cursor")
        self._assert_global_rule("cursor")
        self.assertFalse(self._agents_md().exists(), "cursor 不再写 <cwd>/AGENTS.md")

    def test_install_codex(self):
        proc = run_install("--client", "codex")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("codex")
        self._assert_block("codex")
        # codex 无命令模板：命令客户端落位均不得出现
        self.assertFalse(self._command_path("cursor").exists())
        self.assertFalse((self.home_dir / ".claude" / "commands").exists())
        self.assertFalse((self.home_dir / ".config" / "opencode" / "commands").exists())
        # 无 ~/.codex / .codex 写入
        self.assertFalse((self.home_dir / ".codex").exists())
        self.assertFalse((self.workspace_dir / ".codex").exists())
        # 幂等重装
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        self._assert_block("codex", count=1)

    def test_install_all_targets_all_seven(self):
        proc = run_install("--client", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client in ALL_CLIENTS:
            self._assert_skill_layout(client)
        for client in ("claude", "opencode", "codex"):
            self._assert_block(client)
        # cursor 写全局 .mdc；grok 被去重（Grok CLI 默认兼容加载 cursor 规则）
        self._assert_global_rule("cursor")
        self.assertFalse(self._grok_rule().exists(), "cursor 规则生效时 grok 规则应去重")
        self.assertIn("install.py --client grok", proc.stdout)
        # 7 个独立技能目录：trae/trae-cn/grok 全局根，codex 项目级 <cwd>/.agents/skills
        skill_roots = {self._skill_root(client) for client in ALL_CLIENTS}
        self.assertEqual(len(skill_roots), 7, "七客户端技能目录必须彼此独立")
        for client in ALL_CLIENTS:
            self.assertTrue(self._skill_root(client).is_dir())
        # 4 个命令模板（claude/opencode/trae/trae-cn），codex 无，cursor 已下线
        for client in ("claude", "opencode", "trae", "trae-cn"):
            self.assertTrue(self._command_path(client).is_file())
        self.assertFalse(self._command_path("cursor").exists())
        self.assertFalse((self.workspace_dir / ".codex").exists())
        self.assertFalse((self.home_dir / ".codex").exists())
        # opencode/codex 共注后 <cwd>/AGENTS.md 恰有一个哨兵块，且不再引用 cursor 引擎
        agents_text = self._agents_md().read_text(encoding="utf-8")
        self.assertEqual(agents_text.count(SENTINEL_BEGIN), 1)
        self.assertNotIn(self._engine("cursor"), agents_text)
        # trae/trae-cn 共注同一个 .trae 规则文件，且各自接线 hooks.json
        rule_text = self._trae_rule().read_text(encoding="utf-8")
        self.assertEqual(rule_text.count(SENTINEL_BEGIN), 1)
        for client in ("trae", "trae-cn"):
            hooks = json.loads(self._hooks_path(client).read_text(encoding="utf-8"))
            self.assertEqual(hooks["version"], 1)
            self.assertEqual(
                set(hooks["hooks"]), {"SessionStart", "UserPromptSubmit"}
            )

    def test_dest_overrides_skills_root(self):
        dest = self.tmp_root / "custom-skills"
        proc = run_install("--client", "cursor", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((dest / "topicdock" / "SKILL.md").is_file())
        self.assertFalse((self.workspace_dir / ".agents" / "skills" / "topicdock").exists())

    def test_bad_client_exits_2(self):
        proc = run_install("--client", "vscode")
        self.assertEqual(proc.returncode, 2)

    def test_unwritable_target_exits_1(self):
        blocked = self.home_dir / ".claude"
        blocked.mkdir()
        os.chmod(blocked, 0o555)
        try:
            proc = run_install("--client", "claude")
        finally:
            os.chmod(blocked, 0o755)
        self.assertEqual(proc.returncode, 1, proc.stderr)


class TestSentinelIdempotent(InstallLayoutTestCase):
    def test_second_install_does_not_duplicate(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self._assert_block("opencode", count=1)

    def test_opencode_cursor_codex_coinject_single_block(self):
        """opencode/codex 共注同一 <cwd>/AGENTS.md（哨兵块恰为一个）；cursor 只写自己的 .mdc。"""
        for client in ("opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        text = self._agents_md().read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertEqual(text.count(SENTINEL_END), 1)
        self.assertNotIn(self._engine("cursor"), text)
        self._assert_global_rule("cursor")

    def test_block_content_update_replaces_in_place(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        memory = self._memory_file("cursor")
        text = memory.read_text(encoding="utf-8")
        # 模拟旧版本块内容 + 用户块外备注：重装只替换哨兵切片，备注与 frontmatter 原样保留
        corrupted = text.replace("scripts/topicdock.py", "stale/old-engine.py")
        memory.write_text(corrupted + "\nmy cursor note\n", encoding="utf-8")
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        updated = memory.read_text(encoding="utf-8")
        self.assertEqual(updated.count(SENTINEL_BEGIN), 1)
        self.assertNotIn("stale/old-engine.py", updated)
        self.assertIn("- **TopicDock Read (Mount)**", updated)
        self.assertEqual(updated, text + "\nmy cursor note\n")


class TestWakeupRulesFailFast(InstallLayoutTestCase):
    """守则提取失败必须显式报错（SKILL.md 不可读 / 锚点不足 3 行），绝不静默注入零守则块。"""

    def _fresh_install_module(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_under_test_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_unreadable_skill_md_raises(self):
        mod = self._fresh_install_module()
        mod._SKILL_MD = self.tmp_root / "missing" / "SKILL.md"
        with self.assertRaises(SystemExit):
            mod._wakeup_rules()

    def test_insufficient_anchors_abort_install_without_block(self):
        fake = self.tmp_root / "fake-skill" / "SKILL.md"
        fake.parent.mkdir(parents=True)
        fake.write_text(
            "# Fake Skill\n\n- **TopicDock Read (Mount)**: only one anchor here\n",
            encoding="utf-8",
        )
        mod = self._fresh_install_module()
        mod._SKILL_MD = fake
        with self.assertRaises(SystemExit) as ctx:
            mod.main(["--client", "cursor"])
        # 必须是守则提取失败（锚点计数实证），而非其他路径的退出
        self.assertIn("found 1", str(ctx.exception))
        self.assertIn("resident wakeup rules", str(ctx.exception))
        # 钉死：SKILL.md 不可读时 AGENTS.md 不得被创建/注入守则块
        agents_md = self.workspace_dir / "AGENTS.md"
        self.assertFalse(
            agents_md.exists() and SENTINEL_BEGIN in agents_md.read_text(encoding="utf-8"),
            "守则提取失败时不得静默注入零守则块",
        )


class TestUninstall(InstallLayoutTestCase):
    def _seed_memory(self, client: str) -> str:
        memory = self._memory_file(client)
        memory.write_text("# 项目说明\n\n自有内容，安装与卸载均不得改动本段。\n", encoding="utf-8")
        return memory.read_text(encoding="utf-8")

    def test_uninstall_reverses_all(self):
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        self.assertTrue((self.home_dir / ".local" / "bin" / "td").is_symlink())
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client, "--uninstall").returncode, 0)
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertFalse(self._skill_root(client).exists())
        for client in ("claude", "opencode", "codex"):
            text = self._memory_file(client).read_text(encoding="utf-8")
            self.assertNotIn(SENTINEL_BEGIN, text)
            self.assertNotIn(SENTINEL_END, text)
        self.assertFalse(self._cursor_rule().exists(), "未改动的 cursor 规则文件卸载后应删除")
        self.assertFalse((self.home_dir / ".local" / "bin" / "td").exists())

    def test_uninstall_keeps_other_memory_content(self):
        original = self._seed_memory("opencode")
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "opencode", "--uninstall").returncode, 0)
        text = self._memory_file("opencode").read_text(encoding="utf-8")
        self.assertIn("# 项目说明", text)
        self.assertIn("自有内容，安装与卸载均不得改动本段。", text)
        self.assertNotIn(SENTINEL_BEGIN, text)

    def test_uninstall_without_install_is_noop(self):
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "", "no-op 卸载不得输出共享产物提示")

    def test_uninstall_codex_removes_own_products_keeps_cursor(self):
        """卸 codex：删自己的 <cwd>/.agents/skills 技能目录；cursor 全局技能目录与 .mdc 保留
        （命令模板已下线不再生成）；codex 是最后一个 agents_md 成员，AGENTS.md 块移除。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        proc = run_install("--client", "codex", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("codex").exists())
        self.assertTrue(self._skill_root("cursor").is_dir(), "codex 卸载不得移除 cursor 技能目录")
        self.assertFalse(self._command_path("cursor").exists(), "cursor 命令模板已下线，安装不再生成")
        text = self._memory_file("codex").read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text, "cursor 已退出 agents_md：codex 卸载后块应移除")
        self.assertNotIn("保留", proc.stdout)
        self._assert_global_rule("cursor")

    def test_uninstall_cursor_removes_own_products_and_command(self):
        """卸 cursor：删自己的 ~/.cursor/skills、.mdc 与预置的哨兵遗留命令文件（静默清理）；
        codex 拥有的 AGENTS.md 守则块字节不变。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        agents_before = self._agents_md().read_bytes()
        self.assertIn(self._engine("codex").encode(), agents_before)
        legacy = self._command_path("cursor")
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(f"{COMMAND_SENTINEL}\n# 遗留命令模板\n", encoding="utf-8")
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("cursor").exists())
        self.assertFalse(legacy.exists(), "cursor 卸载应清理预置的哨兵遗留命令文件")
        self.assertFalse(self._cursor_rule().exists(), "cursor 卸载应删除未改动的 .mdc")
        self.assertTrue(self._skill_root("codex").is_dir(), "cursor 卸载不得移除 codex 技能目录")
        self.assertEqual(self._agents_md().read_bytes(), agents_before,
                         "codex 拥有的 AGENTS.md 不得被 cursor 卸载触碰")


class TestTdSymlink(InstallLayoutTestCase):
    def test_symlink_points_to_installed_engine(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        link = self.home_dir / ".local" / "bin" / "td"
        self.assertTrue(link.is_symlink())
        target = Path(os.readlink(link))
        self.assertEqual(
            self.home_dir / ".claude" / "skills" / "topicdock" / "scripts" / "topicdock.py",
            target if target.is_absolute() else link.parent / target,
        )

    def test_unwritable_local_bin_prints_alias_hint(self):
        bin_dir = self.home_dir / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        os.chmod(bin_dir, 0o555)
        try:
            proc = run_install("--client", "claude")
        finally:
            os.chmod(bin_dir, 0o755)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("alias td=", proc.stdout)


class TestAutoBuild(InstallLayoutTestCase):
    def test_missing_artifact_is_rebuilt_by_install(self):
        engine = _REPO_ROOT / "scripts" / "topicdock.py"
        existed = engine.is_file()
        try:
            if existed:
                engine.unlink()
            self.assertFalse(engine.is_file())
            proc = run_install("--client", "cursor")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(engine.is_file(), "install 应自动重建构建产物")
            self.assertGreater(engine.stat().st_size, 0)
        finally:
            if not engine.is_file():
                subprocess.run(
                    [sys.executable, str(_REPO_ROOT / "scripts" / "build.py")],
                    check=True, capture_output=True,
                )


class TestCommandTemplate(InstallLayoutTestCase):
    """/topicdock 命令模板：两客户端（claude/opencode）落位、幂等、卸载对称、接管升级、
    外来不动、--dest 重定向；cursor 遗留哨兵文件在安装/卸载时自动清理。"""

    TEMPLATE_TEXT = _TEMPLATE.read_text(encoding="utf-8")

    def _assert_command_template(self, client: str) -> None:
        path = self._command_path(client)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text, self.TEMPLATE_TEXT, f"{client} 命令模板内容应与单一事实源一致")
        # 哨兵位于 frontmatter 之后第一行
        lines = text.splitlines()
        closing = lines.index("---", 1)  # frontmatter 结束行
        self.assertEqual(lines[closing + 1], COMMAND_SENTINEL)
        # 关键契约元素：$ARGUMENTS 参数判断、无参引导、列表列序、操作提示
        self.assertIn("$ARGUMENTS", text)
        self.assertIn("td use", text)
        self.assertIn("序号 | 标题 | id | 更新时间", text)
        self.assertIn("删 <序号>", text)
        # 合并零提及
        self.assertNotIn("merge", text)
        self.assertNotIn("合并", text)

    def test_command_template_knowledge_subspace_contract(self):
        """/topicdock k 知识子空间：k 分支先于 topic-id 判断评估、k list/use/match 三分支 +
        `知识` 别名、`看`（整篇）/`看`（单节）/`聊` 三路由分层契约（C7/C6）、无参引导
        底部知识库入口行、整篇连贯呈现铁律。"""
        text = self.TEMPLATE_TEXT
        # k 知识子空间三分支 + `知识` 别名
        for needle in (
            "td k list",
            "td k use <selector>",
            "td k match --query",
            "`k <序号|k_slug>`",
            "`k <关键词...>`",
            "`知识`",
            "`看 <序号>`",
            "`聊 <序号>`",
            "`td k delete <序号> --dry-run`",
            "`td k delete <k_slug> --yes`",
            "`只看 <领域>`",
        ):
            self.assertIn(needle, text)
        # 三路由分层契约（C7/C6）：整篇 看 → 单次 `--with-extensions --export-reader-auto`；
        # 单节 看 → 不带扩展旗标；聊 → `td k use` + 持续创作白名单与 CAS
        for needle in (
            "- **`看 <序号|k_slug>`**",
            "td k view <selector> --with-extensions --export-reader-auto",
            "`fused`",
            "`exported_reader_path`",
            "`术语速览`",
            "- **`看 <序号>.<节号>`**",
            "td k view <index>.<sec>` WITHOUT any extension flags",
            "- **`聊 <序号>`**",
            "td k use <序号>",
            "`upsert_section`",
            "`reorder_sections`",
            "`patch_meta`",
            "{title, summary, valid_for, aliases}",
            "(base_rev_oid, base_sha)",
            "`STALE_BASE`",
            "⚓ TopicDock-K:",
            "read <index> / 看 <序号>, chat <index> / 聊 <序号>",
        ):
            self.assertIn(needle, text)
        # 路由次序：整篇 看 → 单节 看 → 聊 → k 整篇挂载分支
        self.assertLess(
            text.index("- **`看 <序号|k_slug>`**"),
            text.index("- **`看 <序号>.<节号>`**"),
        )
        self.assertLess(
            text.index("- **`看 <序号>.<节号>`**"),
            text.index("- **`聊 <序号>`**"),
        )
        self.assertLess(
            text.index("- **`聊 <序号>`**"),
            text.index("- **`k <序号|k_slug>`"),
        )
        # 整篇连贯呈现铁律：一次性全文 / 不压缩为摘要 / 不暴露机器标签 / 不邀请逐节阅读
        self.assertIn("in ONE coherent pass", text)
        self.assertIn("Never compress the tutorial into a summary", text)
        self.assertIn("Never expose machine labels such as `[S1] (role=...)`", text)
        self.assertIn("Never invite the user to read the tutorial section by section", text)
        # 无参引导：同轮调用 + 底部知识库入口行 + 后续回复直达知识流
        self.assertIn("td k list --page-size 1", text)
        self.assertIn(
            "📚 知识库共 N 篇常青教程——回复 k 查看知识列表，或回复 k <序号> 整篇阅读对应知识",
            text,
        )
        self.assertIn("go directly into the matching knowledge flow", text)
        # 分支次序：知识子空间先于普通 topic-id 判断评估
        self.assertLess(
            text.index("knowledge-subspace branches"),
            text.index("`td use <id|序号> --trace auto`"),
        )

    def test_command_template_installed_claude_opencode(self):
        proc = run_install("--client", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client in ("claude", "opencode"):
            self._assert_command_template(client)
        # cursor 命令模板已下线：全量安装不得生成
        self.assertFalse(self._command_path("cursor").exists())

    def test_command_reinstall_is_idempotent_overwrite(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        path = self._command_path("claude")
        corrupted = path.read_text(encoding="utf-8").replace("td use", "stale/old-flow")
        path.write_text(corrupted, encoding="utf-8")
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        self._assert_command_template("claude")  # 内容恢复为最新模板（含哨兵恰一处）

    def test_command_uninstall_symmetric(self):
        self.assertEqual(run_install("--client", "all").returncode, 0)
        self.assertEqual(run_install("--client", "all", "--uninstall").returncode, 0)
        for client in ("claude", "opencode"):
            self.assertFalse(self._command_path(client).exists())

    def test_uninstall_without_install_is_noop_for_commands(self):
        proc = run_install("--client", "claude", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._command_path("claude").exists())

    def test_foreign_command_file_left_untouched_silently(self):
        """cursor 安装不再管理命令文件：外来同名文件静默保留（无任何提示），卸载同样不动。"""
        path = self._command_path("cursor")
        path.parent.mkdir(parents=True)
        foreign = "# 我的自定义 /topicdock 命令\n\n自有内容，不应被覆盖。\n"
        path.write_text(foreign, encoding="utf-8")
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), foreign, "外来同名文件绝不能被静默覆盖")
        self.assertNotIn("跳过", proc.stdout)
        self.assertNotIn(str(path), proc.stdout)
        # 卸载也不动外来文件
        self.assertEqual(run_install("--client", "cursor", "--uninstall").returncode, 0)
        self.assertEqual(path.read_text(encoding="utf-8"), foreign)

    def test_sentinel_file_takeover_upgrades_to_latest_template(self):
        path = self._command_path("opencode")
        path.parent.mkdir(parents=True)
        stale = (
            "---\ndescription: 旧版模板\n---\n\n"
            f"{COMMAND_SENTINEL}\n\n# 旧版 /topicdock\n\nstale/old-flow\n"
        )
        path.write_text(stale, encoding="utf-8")
        proc = run_install("--client", "opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_command_template("opencode")

    def test_dest_redirects_command_root_and_writes_nothing_to_real_locations(self):
        dest = self.tmp_root / "custom-root"
        proc = run_install("--client", "all", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client in ("claude", "opencode"):
            redirected = dest / client / "commands" / "topicdock.md"
            self.assertTrue(redirected.is_file(), f"{client} 命令模板应落在 <dest>/<client>/commands/")
            self.assertEqual(
                redirected.read_text(encoding="utf-8"), self.TEMPLATE_TEXT,
            )
        # 隔离 HOME 的默认命令目录与隔离 cwd 的 cursor 命令目录均不得写入
        self.assertFalse((self.home_dir / ".claude" / "commands").exists())
        self.assertFalse((self.home_dir / ".config" / "opencode" / "commands").exists())
        self.assertFalse((self.home_dir / ".cursor" / "commands").exists())


class TestSkillMdKnowledgeRules(unittest.TestCase):
    """SKILL.md 知识维度整篇连贯阅读铁律 + 段补丁 role 溯源条款（宽松子串钉）；
    3 行常驻守则锚点保持恰好一处、不受本次扩写影响。"""

    def test_integral_reading_and_role_provenance_clauses(self):
        text = _SKILL_MD.read_text(encoding="utf-8")
        # 整篇连贯阅读铁律
        self.assertIn("Integral coherent reading iron rule", text)
        self.assertIn("upsert_section", text)
        self.assertIn("sec_last_rev", text)
        self.assertIn("in ONE pass", text)
        self.assertIn("never compress the doc into a summary", text)
        self.assertIn("`[S1] (role=...)`", text)
        self.assertIn("section-by-section reading", text)
        # role 溯源条款
        self.assertIn("Section-patch role provenance", text)
        self.assertIn("`td k view <序号> --outline --json`", text)
        self.assertIn("`outline[].role`", text)
        self.assertIn("`td k use <序号>.<节号> --json`", text)
        self.assertIn("`section.role`", text)
        self.assertIn("INVALID_INPUT", text)
        self.assertIn("^[A-Za-z0-9_-]+$", text)
        # 常驻守则 3 行锚点恰好各一处（install.py:_wakeup_rules 的机械提取面）
        self.assertEqual(text.count("- **TopicDock Read (Mount)**:"), 1)
        self.assertEqual(text.count("- **TopicDock Trace (Lineage)**:"), 1)
        self.assertEqual(text.count("- **TopicDock Write (Distill)**:"), 1)


    def test_resident_read_write_knowledge_trigger_clauses(self):
        """常驻 Read/Write 行的知识捕获新触发文案（C6 (1)）被 pin；与既有锚点计数钉共存。"""
        text = _SKILL_MD.read_text(encoding="utf-8")
        self.assertIn(
            "or when an explicit knowledge-save command or a converged reusable "
            "technical insight needs capture (the same knowledge skill-load trigger "
            "as the Write line below)",
            text,
        )
        self.assertIn("the no-asking mandate covers Topic `td save` only", text)
        self.assertIn(
            "knowledge writes follow the skill's Knowledge-dimension capture/evolution "
            "rules; the knowledge skill-load trigger matches the Read line above",
            text,
        )

    def test_knowledge_capture_terminology_and_evolution_rules(self):
        """C6 捕获/演化与 C7 术语首用标准在 Knowledge dimension 的锚点（宽松子串钉）。"""
        text = _SKILL_MD.read_text(encoding="utf-8")
        for needle in (
            "Term/Acronym (English full name",
            "术语速览",
            "Explanation Closure",
            "Root-Cause or Trade-off Settled",
            "Topic Shift or Wrap-up",
            "Co-trigger with Topic `td save`",
            "in-context soft state that resets on compaction",
            "only a merge-vs-extend ambiguity needs user confirmation",
            "`reorder_sections`",
            "`patch_meta`",
            "{title, summary, valid_for, aliases}",
            "(base_rev_oid, base_sha)",
            "never `--force-merge`",
            "⚓ TopicDock-K:",
            '"amend": true|false',
            "zero historical changelog notes",
            "single-owner `extends` companion",
            "`td k view <sel> --with-extensions --export-reader-auto`",
            "exported_reader_path",
            "SOLE explicit exception to integral coherent reading",
            "`td k view <index>.<sec>`",
        ):
            self.assertIn(needle, text)


class TestEngineExecutable(InstallLayoutTestCase):
    def test_installed_engine_copy_is_executable(self):
        """技能目录内引擎副本必须保留执行位（否则 ~/.local/bin/td 会 permission denied）。"""
        proc = run_install("--client", "claude")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        engine = self._skill_root("claude") / "scripts" / "topicdock.py"
        self.assertTrue(os.access(engine, os.X_OK), f"{engine} 应保留执行位")


class TestGlobalStoreInit(InstallLayoutTestCase):
    """无 --dest 安装后自动 td init --scope global；--dest 跳过；卸载不删库。"""

    def _meta_path(self) -> Path:
        return self.home_dir / ".topicdock" / ".topicdock-meta.json"

    def test_install_initializes_global_store(self):
        proc = run_install("--client", "codex")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self._meta_path().is_file(), "无 --dest 安装后应自动建全局库")
        self.assertIn("已初始化全局库", proc.stdout)

    def test_dest_install_skips_global_store(self):
        dest = self.tmp_root / "custom-skills"
        proc = run_install("--client", "codex", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((dest / "topicdock" / "SKILL.md").is_file())
        self.assertFalse((self.home_dir / ".topicdock").exists(), "--dest 模式不得自动建库")

    def test_uninstall_keeps_global_store(self):
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        self.assertTrue(self._meta_path().is_file())
        proc = run_install("--client", "codex", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self._meta_path().is_file(), "uninstall 绝不删除数据库")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "以 root 运行时权限位无效")
    def test_init_failure_degrades_without_failing_install(self):
        """codex 写 cwd（不碰 HOME）成功、HOME 只读使 init 失败：安装仍 exit 0 且打印提示。"""
        os.chmod(self.home_dir, 0o555)
        try:
            proc = run_install("--client", "codex")
        finally:
            os.chmod(self.home_dir, 0o755)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("codex")
        self.assertIn(SENTINEL_BEGIN, self._memory_file("codex").read_text(encoding="utf-8"))
        self.assertIn("自动初始化全局库失败", proc.stdout)
        self.assertIn("init --scope global", proc.stdout)


class TestUninstallMemoryMatrix(InstallLayoutTestCase):
    """卸载归属按记忆文件判定：AGENTS.md 块跨 client 探测，CLAUDE.md 块仅 claude。"""

    def test_opencode_uninstall_keeps_block_while_codex_installed(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("opencode").exists())
        self.assertTrue(self._skill_root("codex").is_dir())
        text = self._memory_file("opencode").read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text, "仍有 agents_md 客户端安装时 AGENTS.md 块应保留")
        self.assertIn(self._engine("codex"), text)
        self.assertIn("保留", proc.stdout)
        self.assertIn("codex", proc.stdout)

    def test_opencode_uninstall_removes_block_although_cursor_installed(self):
        """cursor 已退出 agents_md：opencode 为最后成员时卸载即移除块，cursor 不再挽留。"""
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self._skill_root("cursor").is_dir())
        text = self._memory_file("opencode").read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text, "cursor 不得再保留 AGENTS.md 守则块")
        self.assertNotIn("保留", proc.stdout)
        self._assert_global_rule("cursor")

    def test_last_agents_client_uninstall_removes_block(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        self.assertEqual(run_install("--client", "opencode", "--uninstall").returncode, 0)
        self.assertIn(
            SENTINEL_BEGIN, self._memory_file("opencode").read_text(encoding="utf-8")
        )
        proc = run_install("--client", "codex", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(
            SENTINEL_BEGIN, self._memory_file("codex").read_text(encoding="utf-8"),
            "最后一个 AGENTS.md 客户端卸载后守则块应移除",
        )

    def test_claude_uninstall_removes_claude_block_only(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        proc = run_install("--client", "claude", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("claude").exists())
        self.assertNotIn(
            SENTINEL_BEGIN, self._memory_file("claude").read_text(encoding="utf-8"),
            "CLAUDE.md 块仅属 claude，卸载时无条件移除",
        )
        self.assertIn(
            SENTINEL_BEGIN, self._memory_file("opencode").read_text(encoding="utf-8"),
            "claude 卸载不得触碰 AGENTS.md",
        )

    def test_all_uninstall_removes_blocks(self):
        self.assertEqual(run_install("--client", "all").returncode, 0)
        proc = run_install("--client", "all", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(
            SENTINEL_BEGIN, self._memory_file("opencode").read_text(encoding="utf-8")
        )
        self.assertNotIn(
            SENTINEL_BEGIN, self._memory_file("claude").read_text(encoding="utf-8")
        )
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertFalse(self._skill_root(client).exists())

    def test_dest_uninstall_removes_redirected_rule_without_probing_home(self):
        dest = self.tmp_root / "custom-skills"
        self.assertEqual(
            run_install("--client", "cursor", "--dest", str(dest)).returncode, 0
        )
        redirected = dest / "cursor" / "rules" / "topicdock.mdc"
        self.assertTrue(redirected.is_file(), "--dest 模式 cursor 规则应落在 <dest>/cursor/rules/")
        text = redirected.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn(str(dest / "topicdock" / "scripts" / "topicdock.py"), text)
        self.assertFalse((dest / "rules" / "AGENTS.md").exists(), "cursor 不再写 AGENTS.md")
        self.assertFalse((self.workspace_dir / "AGENTS.md").exists(),
                         "--dest 模式不得写真实 cwd 守则文件")
        self.assertFalse((self.home_dir / ".cursor").exists(), "--dest 模式不得写真实 HOME")
        # 预置另一客户端全局技能目录：--dest 探测只看 dest 标记，不应保留规则
        other = self.home_dir / ".grok" / "skills" / "topicdock"
        other.mkdir(parents=True)
        proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(other.is_dir())
        self.assertFalse(redirected.exists(), "--dest 卸载应移除重定向 cursor 规则")
        self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists(),
                         "--dest 下 grok 未装（无 dest 标记）时不得物化 grok 规则")
        self.assertFalse((self.home_dir / ".grok" / "rules").exists())
        self.assertFalse((self.workspace_dir / "AGENTS.md").exists())


class TestLegacyAgentSkillsDir(InstallLayoutTestCase):
    """旧版 cursor 产物 <cwd>/.agents/skills/topicdock：不迁移不删除，探测按 codex 安装处置。"""

    def _seed_legacy_dir(self) -> Path:
        legacy = self.workspace_dir / ".agents" / "skills" / "topicdock"
        (legacy / "scripts").mkdir(parents=True)
        (legacy / "scripts" / "topicdock.py").write_text("# legacy engine\n", encoding="utf-8")
        return legacy

    def test_opencode_uninstall_treats_legacy_dir_as_codex(self):
        legacy = self._seed_legacy_dir()
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(legacy.is_dir(), "旧版产物不得被自动删除")
        self.assertIn(
            SENTINEL_BEGIN, self._memory_file("opencode").read_text(encoding="utf-8"),
            "探测到 <cwd>/.agents/skills/topicdock 时应按 codex 仍装保留守则块",
        )
        self.assertIn("保留", proc.stdout)
        self.assertIn("codex", proc.stdout)

    def test_cursor_uninstall_leaves_legacy_dir_and_agents_md_alone(self):
        """cursor 已退出 agents_md：旧版目录不删、AGENTS.md 零交互，只移除自己的 .mdc。"""
        legacy = self._seed_legacy_dir()
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self._assert_global_rule("cursor")
        self.assertFalse(self._agents_md().exists())
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(legacy.is_dir(), "旧版产物不得被自动删除")
        self.assertFalse(self._cursor_rule().exists(), "cursor 卸载应移除 .mdc")
        self.assertFalse(self._agents_md().exists(), "cursor 安装/卸载不得创建 AGENTS.md")
        self.assertNotIn("AGENTS.md", proc.stdout)


class TestInstallShell(TopicDockTestCase):
    """scripts/install.sh 一句话安装：bash 子进程 + 隔离 HOME/cwd/PATH。

    TOPICDOCK_SRC_DIR 指向仓库根，跳过下载分支（git clone / tarball / 临时清理
    属已声明未测项）。假体 python3 的 --version 固定输出 3.6.0、其余调用退出 1。
    """

    def setUp(self) -> None:
        super().setUp()
        self._sync_env_backup = {
            key: os.environ.get(key)
            for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID",
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR",
                        "GROK_CURSOR_RULES_ENABLED")
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        self.addCleanup(self._restore_sync_env)

    def _restore_sync_env(self) -> None:
        for key, value in self._sync_env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, *args, path=None, extra_env=None):
        env = os.environ.copy()
        env["HOME"] = str(self.home_dir)
        env["TOPICDOCK_SRC_DIR"] = str(_REPO_ROOT)
        if path is not None:
            env["PATH"] = path
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/bash", str(_INSTALL_SH), *args],
            capture_output=True, text=True,
            cwd=str(self.workspace_dir), env=env,
        )

    def _cursor_skill(self) -> Path:
        return self.home_dir / ".cursor" / "skills" / "topicdock"

    def _write_fake_python3(self, directory: Path, log_path: Path | None) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        fake = directory / "python3"
        log_line = (
            f'printf "%s\\n" "$*" >> "{log_path}"\n' if log_path is not None else ""
        )
        fake.write_text(
            "#!/bin/sh\n"
            + log_line
            + 'if [ "$1" = "--version" ]; then echo "Python 3.6.0"; exit 0; fi\n'
            + "exit 1\n",
            encoding="utf-8",
        )
        os.chmod(fake, 0o755)
        return fake

    def test_client_cursor_fresh_install(self):
        proc = self._run("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        skill = self._cursor_skill() / "SKILL.md"
        command = self.home_dir / ".cursor" / "commands" / "topicdock.md"
        engine = self._cursor_skill() / "scripts" / "topicdock.py"
        self.assertTrue(skill.is_file(), "cursor 技能应落位 ~/.cursor/skills/topicdock/SKILL.md")
        self.assertFalse(command.exists(), "cursor 命令模板已下线：新装不得生成 ~/.cursor/commands/topicdock.md")
        self.assertTrue(os.access(engine, os.X_OK), "已装引擎副本应保留执行位")
        self.assertTrue(
            (self.home_dir / ".topicdock" / ".topicdock-meta.json").is_file(),
            "安装应自动建立全局库",
        )
        self.assertIn("自检通过", proc.stdout)

    def test_no_arg_without_install_exits_2_with_hint(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        combined = proc.stdout + proc.stderr
        self.assertIn("未检测到已安装的 TopicDock 客户端", combined)
        self.assertIn("--client", combined)

    def test_no_arg_upgrades_installed_client(self):
        self.assertEqual(self._run("--client", "cursor").returncode, 0)
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("cursor", proc.stdout)
        self.assertTrue((self._cursor_skill() / "SKILL.md").is_file())

    def test_fake_python3_falls_back_to_modern_interpreter(self):
        fallback_name = None
        real_python = None
        for name in ("python3.13", "python3.12", "python3.11"):
            found = shutil.which(name)
            if found:
                fallback_name, real_python = name, found
                break
        if real_python is None or fallback_name is None:
            self.skipTest("本机无 python3.13/3.12/3.11，跳过 fallback 用例")

        fake_dir = self.tmp_root / "fakebin"
        fake_log = self.tmp_root / "fake-python.log"
        self._write_fake_python3(fake_dir, fake_log)

        # 使 fallback 解释器可被正确定位，同时记录其调用以断言验证步骤用的是它。
        wrapper_dir = self.tmp_root / "wrapbin"
        wrapper_dir.mkdir()
        fallback_log = self.tmp_root / "fallback-python.log"
        wrapper = wrapper_dir / fallback_name
        wrapper.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{fallback_log}"\n'
            f'exec "{real_python}" "$@"\n',
            encoding="utf-8",
        )
        os.chmod(wrapper, 0o755)

        path = os.pathsep.join(
            [str(fake_dir), str(wrapper_dir), os.environ.get("PATH", "")]
        )
        proc = self._run("--client", "cursor", path=path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue((self._cursor_skill() / "SKILL.md").is_file())

        fake_calls = fake_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(fake_calls, "假体 python3 应至少被探测调用一次")
        self.assertTrue(
            all(call.strip() == "--version" for call in fake_calls),
            f"假体 python3 只应被用于 --version 探测: {fake_calls}",
        )
        fallback_calls = fallback_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(
            any("install.py --verify" in call for call in fallback_calls),
            f"验证步骤应由 fallback 解释器以 install.py --verify 执行: {fallback_calls}",
        )

    def test_no_usable_python_exits_1_with_guidance(self):
        fake_dir = self.tmp_root / "fakebin-nopy"
        self._write_fake_python3(fake_dir, None)
        path = os.pathsep.join([str(fake_dir), "/usr/bin", "/bin"])
        proc = self._run("--client", "cursor", path=path)
        self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
        self.assertIn("请先安装 Python ≥ 3.9", proc.stderr)
        self.assertIn("brew install python", proc.stderr)

    def test_invalid_client_value_fails(self):
        proc = self._run("--client", "vscode")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestLegacyCursorCommandCleanup(InstallLayoutTestCase):
    """cursor 命令模板下线后的存量自愈：安装/卸载 cursor（或 all）自动清理含哨兵的
    遗留命令文件——安装侧命中打印提示、卸载侧静默；外来（不含哨兵）与不可读
    （非 UTF-8）文件一律不动；安装其他单客户端不触发清理。"""

    def _legacy_path(self) -> Path:
        return self._command_path("cursor")

    def test_install_cursor_removes_sentinel_legacy_file_with_hint(self):
        path = self._legacy_path()
        path.parent.mkdir(parents=True)
        path.write_text(f"{COMMAND_SENTINEL}\n# 旧版 /topicdock\n", encoding="utf-8")
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(path.exists(), "安装 cursor 应自动清理含哨兵的遗留命令文件")
        self.assertIn(str(path), proc.stdout, "清理命中应打印一行含路径的提示")
        self.assertIn("清理", proc.stdout)

    def test_install_cursor_keeps_non_utf8_file_with_degrade_hint(self):
        path = self._legacy_path()
        path.parent.mkdir(parents=True)
        raw = b"\xff\xfe\x00binary-not-utf8"
        path.write_bytes(raw)
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_bytes(), raw, "不可读（非 UTF-8）文件绝不能被动")
        self.assertIn("保留原样", proc.stdout, "读取失败应打印降级提示且不中断安装")

    def test_uninstall_non_utf8_file_survives_and_converges(self):
        """先装 cursor 再预置非 UTF-8 命令文件：卸载不中断（退出码 0）、文件原样保留、
        技能目录已删、cursor 全局规则 .mdc 被移除，且再次卸载同样
        退出码 0（重跑收敛钉）。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertIn(SENTINEL_BEGIN, self._cursor_rule().read_text(encoding="utf-8"))
        path = self._legacy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = b"\xff\xfe\x00binary-not-utf8"
        path.write_bytes(raw)
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_bytes(), raw, "卸载不得动不可读（非 UTF-8）文件")
        self.assertFalse(self._skill_root("cursor").exists(), "cursor 技能目录应被删除")
        self.assertFalse(self._cursor_rule().exists(), "cursor 卸载应移除其全局规则 .mdc")
        # 重跑收敛钉：重复卸载仍成功且文件仍原样
        self.assertEqual(run_install("--client", "cursor", "--uninstall").returncode, 0)
        self.assertEqual(path.read_bytes(), raw)

    def test_install_codex_does_not_touch_cursor_legacy_file(self):
        """README 口径钉子：仅 install/uninstall cursor 或 all 触发清理。"""
        path = self._legacy_path()
        path.parent.mkdir(parents=True)
        legacy = f"{COMMAND_SENTINEL}\n# 旧版 /topicdock\n"
        path.write_text(legacy, encoding="utf-8")
        proc = run_install("--client", "codex")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), legacy, "安装其他单客户端不得触发清理")


class TestAdapterRegistry(unittest.TestCase):
    """注册表 SSOT、脚本 import 与 shell-aware 命令行构造。"""

    def test_registry_has_seven_entries_and_groups(self):
        import adapters
        from adapters.base import SHARED_RULE_GROUPS

        self.assertEqual(list(adapters.ADAPTER_REGISTRY), list(ALL_CLIENTS))
        expected = {
            "claude": None,
            "opencode": "agents_md",
            "cursor": None,
            "codex": "agents_md",
            "trae": "trae_rules",
            "trae-cn": "trae_rules",
            "grok": None,
        }
        for name, group in expected.items():
            self.assertEqual(adapters.ADAPTER_REGISTRY[name].shared_rule_group, group)
        self.assertEqual(SHARED_RULE_GROUPS["agents_md"], ("opencode", "codex"))
        self.assertEqual(SHARED_RULE_GROUPS["trae_rules"], ("trae", "trae-cn"))

    def test_install_script_imports_adapters_via_sys_path(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_contract_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn(str(_REPO_ROOT), sys.path)
        self.assertEqual(list(mod.ADAPTER_REGISTRY), list(ALL_CLIENTS))
        # AC3a：模块属性仍在 install.py 本体
        for attr in ("_wakeup_rules", "_SKILL_MD", "_TEMPLATE", "main"):
            self.assertTrue(hasattr(mod, attr), attr)

    def test_hook_command_quoting_matches_probe_builder(self):
        from adapters.base import build_hook_command
        import topicdock_hook

        py = "/Applications/Python 3.13/bin/python3"
        hook = "/Users/a b/skill scripts/topicdock_hook.py"
        args = ["probe", "--session-id", "x"]
        cmd = build_hook_command(py, hook, args)
        self.assertEqual(cmd, topicdock_hook.build_launcher(py, hook, args))
        self.assertIn("'/Applications/Python 3.13/bin/python3'", cmd)
        self.assertIn("'/Users/a b/skill scripts/topicdock_hook.py'", cmd)
        self.assertIn("--managed-by topicdock", cmd)
        self.assertTrue(cmd.endswith("; exit 0"))

        ps = build_hook_command(
            r"C:\Program Files\Python\python.exe",
            r"C:\Users\o'brien\topicdock_hook.py",
            ["probe"],
            shell="powershell",
        )
        self.assertTrue(ps.startswith("& '"))
        self.assertIn("'C:\\Users\\o''brien\\topicdock_hook.py'", ps)
        self.assertIn("'--managed-by' 'topicdock'", ps)
        self.assertTrue(ps.endswith("; exit 0"))
        self.assertEqual(
            ps,
            topicdock_hook.build_launcher(
                r"C:\Program Files\Python\python.exe",
                r"C:\Users\o'brien\topicdock_hook.py",
                ["probe"],
                shell="powershell",
            ),
        )


class TestEachAdapterInstallUninstall(InstallLayoutTestCase):
    def test_each_adapter_install_uninstall_symmetric(self):
        for client in ALL_CLIENTS:
            proc = run_install("--client", client)
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            root = self._skill_root(client)
            for rel in SKILL_DIR_FILES:
                self.assertTrue((root / rel).is_file(), f"{client} 缺少 {rel}")
            self.assertFalse((root / "scripts" / "layers").exists())
            self.assertTrue(
                os.access(root / "scripts" / "topicdock.py", os.X_OK),
                f"{client} 引擎副本应保留执行位",
            )
            if client in ("trae", "trae-cn"):
                self.assertTrue(self._hooks_path(client).is_file())
                self.assertIn(SENTINEL_BEGIN, self._trae_rule().read_text(encoding="utf-8"))
            if client in ("cursor", "grok"):
                self._assert_global_rule(client)
            proc = run_install("--client", client, "--uninstall")
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            self.assertFalse(root.exists(), f"{client} 技能目录应被删除")
            if client in ("trae", "trae-cn"):
                self.assertFalse(self._hooks_path(client).exists(), f"{client} hooks.json 应被清理")
            if client in ("cursor", "grok"):
                self.assertFalse(self._memory_file(client).exists(), f"{client} 全局规则应被删除")
            if self.manifest_path.is_file():
                entries = json.loads(self.manifest_path.read_text(encoding="utf-8"))["hooks"]
                self.assertEqual(
                    [entry for entry in entries if entry.get("client") == client], []
                )
        self.assertFalse(self._trae_rule().exists())


class TestTraeSharedRuleProbing(InstallLayoutTestCase):
    def test_peer_probe_keeps_then_removes_shared_rule(self):
        for client in ("trae", "trae-cn"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        rule = self._trae_rule()
        text = rule.read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)

        proc = run_install("--client", "trae", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(rule.is_file(), "trae-cn 仍装时应保留共享规则文件")
        text = rule.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn(
            str(self._skill_root("trae-cn") / "scripts" / "topicdock.py"), text,
            "保留的守则必须改指向存活同伴 trae-cn 的引擎",
        )
        self.assertNotIn(
            str(self._skill_root("trae") / "scripts" / "topicdock.py"), text,
        )
        self.assertIn("保留", proc.stdout)
        self.assertIn("trae-cn", proc.stdout)

        proc = run_install("--client", "trae-cn", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(rule.exists(), "最后一个 trae_rules 客户端卸载后应移除规则文件")

    def test_reverse_order_uninstall_rewrites_invoke_to_surviving_trae(self):
        for client in ("trae", "trae-cn"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        rule = self._trae_rule()
        self.assertIn(
            str(self._skill_root("trae-cn") / "scripts" / "topicdock.py"),
            rule.read_text(encoding="utf-8"),
        )
        proc = run_install("--client", "trae-cn", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(rule.is_file(), "trae 仍装时应保留共享规则文件")
        text = rule.read_text(encoding="utf-8")
        self.assertIn(
            str(self._skill_root("trae") / "scripts" / "topicdock.py"), text,
            "反向卸载后守则必须改指向存活同伴 trae 的引擎",
        )
        self.assertNotIn(
            str(self._skill_root("trae-cn") / "scripts" / "topicdock.py"), text,
            "不得再引用已卸载同伴的引擎",
        )
        self.assertIn("trae", proc.stdout)

    def test_agents_md_reverse_order_rewrites_invoke_to_surviving_peer(self):
        for client in ("opencode", "codex"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        agents = self.workspace_dir / "AGENTS.md"
        self.assertIn(self._engine("codex"), agents.read_text(encoding="utf-8"))
        proc = run_install("--client", "codex", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = agents.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn(
            self._engine("opencode"), text,
            "agents_md 共享守则必须改指向存活同伴 opencode 的引擎",
        )
        self.assertNotIn(self._engine("codex"), text)
        self.assertIn("opencode", proc.stdout)


class TestTraeHooksJson(InstallLayoutTestCase):
    _FOREIGN_SESSION = {
        "matcher": "*",
        "hooks": [
            {"type": "command", "command": "echo foreign", "timeout": 5}
        ],
    }
    _FOREIGN_OTHER = {
        "hooks": [{"type": "command", "command": "echo other"}]
    }

    def _seed_foreign(self) -> None:
        path = self._hooks_path("trae")
        path.parent.mkdir(parents=True)
        data = {
            "version": 1,
            "extra": True,
            "hooks": {
                "SessionStart": [
                    dict(self._FOREIGN_SESSION),
                    # 旧版本写下的扁平受管项：迁移时应被移除，不得留在事件数组层
                    {
                        "type": "command",
                        "command": "stale session-start --managed-by topicdock ; exit 0",
                    },
                ],
                "UserPromptSubmit": [],
                "OtherEvent": [dict(self._FOREIGN_OTHER)],
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _inner_items(groups):
        items = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                items.extend(group["hooks"])
        return items

    def _managed_commands(self, groups):
        return [
            item["command"]
            for item in self._inner_items(groups)
            if isinstance(item, dict)
            and isinstance(item.get("command"), str)
            and "--managed-by topicdock" in item["command"]
        ]

    def _assert_group_schema(self, groups):
        """TRAE 文档化结构：事件数组元素是组；组的 `hooks` 是非空命令项数组。"""
        self.assertTrue(groups, "事件数组不得为空")
        for group in groups:
            self.assertIsInstance(group, dict)
            self.assertNotIn("command", group, "事件数组层不得出现扁平 hook 项")
            inner = group.get("hooks")
            self.assertIsInstance(inner, list, "每个 hook 组必须含 hooks 数组")
            self.assertTrue(inner, "hook 组的 hooks 数组不得为空")
            for item in inner:
                self.assertIsInstance(item, dict)
                self.assertEqual(item.get("type"), "command")
                self.assertIsInstance(item.get("command"), str)

    def test_merge_is_idempotent_and_preserves_foreign_groups(self):
        self._seed_foreign()
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        path = self._hooks_path("trae")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertTrue(data["extra"])
        session = data["hooks"]["SessionStart"]
        self._assert_group_schema(session)
        # 外来组（含 matcher/timeout）+ 本工具新组；旧扁平受管项已迁移移除
        self.assertEqual(len(session), 2)
        self.assertEqual(session[0], self._FOREIGN_SESSION)
        managed = self._managed_commands(session)
        self.assertEqual(len(managed), 1)
        self.assertIn("session-start", managed[0])
        self.assertIn("--stdin", managed[0],
                      "已装 SessionStart 命令必须自带 session-id 来源 --stdin")
        self.assertIn(str(self._skill_root("trae") / "scripts" / "topicdock_hook.py"),
                      managed[0])
        self.assertTrue(managed[0].endswith("; exit 0"))

        prompt = data["hooks"]["UserPromptSubmit"]
        self._assert_group_schema(prompt)
        prompt_managed = self._managed_commands(prompt)
        self.assertEqual(len(prompt_managed), 1)
        self.assertIn("prompt-submit", prompt_managed[0])
        self.assertIn("--stdin", prompt_managed[0],
                      "已装 UserPromptSubmit 命令必须自带 session-id 来源 --stdin")
        self.assertEqual(data["hooks"]["OtherEvent"], [self._FOREIGN_OTHER])

        self.assertEqual(run_install("--client", "trae").returncode, 0)
        again = json.loads(path.read_text(encoding="utf-8"))
        self._assert_group_schema(again["hooks"]["SessionStart"])
        self.assertEqual(len(again["hooks"]["SessionStart"]), 2)
        self.assertEqual(len(self._managed_commands(again["hooks"]["SessionStart"])), 1)
        self.assertEqual(len(again["hooks"]["UserPromptSubmit"]), 1)

        self.assertEqual(run_install("--client", "trae", "--uninstall").returncode, 0)
        final = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(final["hooks"]["SessionStart"], [self._FOREIGN_SESSION])
        self.assertNotIn("UserPromptSubmit", final["hooks"])
        self.assertEqual(final["hooks"]["OtherEvent"], [self._FOREIGN_OTHER])
        self.assertTrue(final["extra"])

    def test_written_shape_matches_documented_group_schema(self):
        """新装文件本身即符合 TRAE 文档组结构：无任何扁平事件项。"""
        for client in ("trae", "trae-cn"):
            self.assertEqual(run_install("--client", client).returncode, 0)
            data = json.loads(self._hooks_path(client).read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 1)
            self.assertEqual(set(data["hooks"]), {"SessionStart", "UserPromptSubmit"})
            for event in ("SessionStart", "UserPromptSubmit"):
                groups = data["hooks"][event]
                self._assert_group_schema(groups)
                self.assertEqual(len(self._managed_commands(groups)), 1, f"{client}/{event}")
                for group in groups:
                    self.assertNotIn("type", group)

    def test_installed_commands_supply_session_id_source(self):
        """安装的 TRAE 钩子命令必须自带 session-id 来源（`--stdin` 读宿主管道
        JSON）：没有它，session-start 拿不到会话写不进 env 文件、prompt-submit
        每轮静默返回 0 字节，同步路径永远不会启动。"""
        for client in ("trae", "trae-cn"):
            self.assertEqual(run_install("--client", client).returncode, 0)
            data = json.loads(self._hooks_path(client).read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 1)
            for event, subcommand in (
                ("SessionStart", "session-start"),
                ("UserPromptSubmit", "prompt-submit"),
            ):
                groups = data["hooks"][event]
                self._assert_group_schema(groups)
                commands = self._managed_commands(groups)
                self.assertEqual(len(commands), 1, f"{client}/{event}")
                command = commands[0]
                self.assertIn(subcommand, command)
                self.assertIn(f"--client {client}", command)
                self.assertIn("--stdin", command, f"{client}/{event}")
                self.assertTrue(command.endswith("; exit 0"))

    def test_rerun_rewrites_preexisting_managed_command_to_current_template(self):
        """幂等合并钉：重跑安装会把组内既有托管项替换为当前命令模板（旧模板缺
        `--stdin` 时重跑即升级改写）；外来组/项与其余键保持原样。"""
        path = self._hooks_path("trae")
        path.parent.mkdir(parents=True)
        old_command = (
            "python3 /stale/install/scripts/topicdock_hook.py"
            " session-start --client trae --managed-by topicdock ; exit 0"
        )
        foreign_item = {"type": "command", "command": "echo foreign"}
        data = {
            "version": 1,
            "extra": True,
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "m",
                        "hooks": [
                            dict(foreign_item),
                            {"type": "command", "command": old_command},
                        ],
                    }
                ],
                "UserPromptSubmit": [],
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        merged = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(merged["extra"])
        session = merged["hooks"]["SessionStart"]
        self._assert_group_schema(session)
        # 外来项留在原组（其余组级字段保留），托管项迁到新组并更新为当前模板
        self.assertEqual(session[0]["matcher"], "m")
        self.assertEqual(session[0]["hooks"], [foreign_item])
        managed = self._managed_commands(session)
        self.assertEqual(len(managed), 1)
        self.assertIn("session-start", managed[0])
        self.assertIn("--stdin", managed[0])
        self.assertIn(str(self._skill_root("trae") / "scripts" / "topicdock_hook.py"),
                      managed[0])
        self.assertTrue(managed[0].endswith("; exit 0"))
        prompt = merged["hooks"]["UserPromptSubmit"]
        self._assert_group_schema(prompt)
        prompt_managed = self._managed_commands(prompt)
        self.assertEqual(len(prompt_managed), 1)
        self.assertIn("prompt-submit", prompt_managed[0])
        self.assertIn("--stdin", prompt_managed[0])

    def test_invalid_existing_json_is_never_overwritten(self):
        path = self._hooks_path("trae")
        path.parent.mkdir(parents=True)
        raw = "{definitely not json"
        path.write_text(raw, encoding="utf-8")
        proc = run_install("--client", "trae")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), raw, "非法 JSON 必须原样保留")
        self.assertIn("保留", proc.stdout)
        proc = run_install("--client", "trae", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), raw)


class TestUpgradeAndFlags(InstallLayoutTestCase):
    def test_client_auto_without_host_exits_2(self):
        proc = run_install("--client", "auto")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("--client auto", proc.stderr)

    def test_client_auto_uses_host_markers(self):
        (self.home_dir / ".cursor").mkdir()
        proc = run_install("--client", "auto")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self._skill_root("cursor").is_dir())
        self.assertFalse(self._skill_root("claude").exists())

    def test_comma_list_installs_each_named_client(self):
        proc = run_install("--client", "opencode,trae")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self._skill_root("opencode").is_dir())
        self.assertTrue(self._skill_root("trae").is_dir())
        self.assertFalse(self._skill_root("cursor").exists())
        text = (self.workspace_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)

    def test_list_clients(self):
        proc = run_install("--list-clients")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), list(ALL_CLIENTS))

    def test_detect_installed_and_available(self):
        proc = run_install("--detect-installed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

        (self.home_dir / ".trae").mkdir()
        proc = run_install("--detect-available")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["trae"])
        self.assertFalse(self._skill_root("trae").exists(), "探测不得触发安装")

        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--detect-installed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["cursor"])

    def test_verify_runs_installed_engines(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--verify")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("自检通过", proc.stdout)
        self.assertIn("cursor", proc.stdout)

    def test_upgrade_only_never_silently_wires_hooks(self):
        self.assertEqual(run_install("--client", "trae", "--no-hooks").returncode, 0)
        hooks = self._hooks_path("trae")
        self.assertFalse(hooks.exists(), "--no-hooks 不得写 hooks.json")
        proc = run_install("--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(hooks.exists(), "保留式升级不得静默新增钩子")
        self.assertIn("--with-hooks", proc.stdout)

        self.assertEqual(run_install("--client", "trae", "--with-hooks").returncode, 0)
        self.assertTrue(hooks.is_file(), "显式 --with-hooks 应接线")

    def test_upgrade_only_preserves_existing_hooks(self):
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        hooks = self._hooks_path("trae")
        before = json.loads(hooks.read_text(encoding="utf-8"))
        proc = run_install("--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        after = json.loads(hooks.read_text(encoding="utf-8"))
        self.assertEqual(
            len(after["hooks"]["SessionStart"]), len(before["hooks"]["SessionStart"])
        )
        self.assertEqual(
            len(after["hooks"]["UserPromptSubmit"]), len(before["hooks"]["UserPromptSubmit"])
        )

    def test_upgrade_only_with_nothing_installed_exits_2(self):
        proc = run_install("--upgrade-only")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("未检测到已安装的 TopicDock 客户端", proc.stderr)
        self.assertIn("--client", proc.stderr)


class TestDestRedirection(InstallLayoutTestCase):
    def test_dest_redirects_every_path_and_leaves_real_home_untouched(self):
        dest = self.tmp_root / "custom dest with spaces"
        proc = run_install("--client", "trae", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((dest / "topicdock" / "SKILL.md").is_file())
        self.assertTrue((dest / "topicdock" / "scripts" / "topicdock.py").is_file())
        hook = dest / "topicdock" / "scripts" / "topicdock_hook.py"
        self.assertTrue(hook.is_file())
        self.assertTrue((dest / "trae" / "commands" / "topicdock.md").is_file())
        hooks_path = dest / "trae" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        group = data["hooks"]["SessionStart"][0]
        self.assertIsInstance(group.get("hooks"), list)
        command = group["hooks"][0]["command"]
        self.assertIn(str(hook), command)
        self.assertIn("; exit 0", command)
        manifest = json.loads((dest / "managed-hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["v"], 1)
        entry = manifest["hooks"][0]
        self.assertEqual(entry["client"], "trae")
        self.assertEqual(entry["config_path"], str(hooks_path))
        self.assertEqual(entry["hook_script_path"], str(hook))
        # 规则重定向到 <dest>/rules/；真实 cwd 的 .trae 规则不得被写入
        redirected_rule = dest / "rules" / "topicdock.md"
        self.assertTrue(redirected_rule.is_file(), "--dest 模式守则应落在 <dest>/rules/")
        self.assertIn(SENTINEL_BEGIN, redirected_rule.read_text(encoding="utf-8"))
        self.assertFalse((self.workspace_dir / ".trae" / "rules" / "topicdock.md").exists())
        self.assertFalse((self.workspace_dir / "AGENTS.md").exists())
        self.assertFalse((self.home_dir / ".trae").exists())
        self.assertFalse((self.home_dir / ".local").exists())
        self.assertFalse(self.state_dir.exists())
        self.assertFalse((self.home_dir / ".topicdock").exists())

        proc = run_install("--client", "trae", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((dest / "topicdock").exists())
        self.assertFalse(redirected_rule.exists())
        remaining = json.loads((dest / "managed-hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(remaining["hooks"], [])


class TestDestRuleRedirection(InstallLayoutTestCase):
    """A：`--dest` 下 AGENTS.md / CLAUDE.md / .trae 规则全部重定向且 cwd 不被触碰。"""

    def _dest(self) -> Path:
        return self.tmp_root / "dest rules with spaces"

    def test_all_rule_files_redirected_and_cwd_untouched(self):
        dest = self._dest()
        proc = run_install("--client", "all", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claude_rule = dest / "rules" / "CLAUDE.md"
        agents_rule = dest / "rules" / "AGENTS.md"
        trae_rule = dest / "rules" / "topicdock.md"
        cursor_rule = dest / "cursor" / "rules" / "topicdock.mdc"
        grok_rule = dest / "grok" / "rules" / "topicdock.md"
        for path in (claude_rule, agents_rule, trae_rule, cursor_rule):
            self.assertTrue(path.is_file(), f"重定向规则缺失: {path}")
            self.assertIn(SENTINEL_BEGIN, path.read_text(encoding="utf-8"))
        self.assertFalse(grok_rule.exists(), "cursor 规则生效时 <dest>/grok 规则应去重")
        for cwd_file in (
            self.workspace_dir / "CLAUDE.md",
            self.workspace_dir / "AGENTS.md",
            self.workspace_dir / ".trae" / "rules" / "topicdock.md",
        ):
            self.assertFalse(cwd_file.exists(), f"真实 cwd 不得被写入: {cwd_file}")

        # 选择性卸载 claude 只移除重定向 CLAUDE.md 的块，其余规则保留
        self.assertEqual(run_install("--client", "claude", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertNotIn(SENTINEL_BEGIN, claude_rule.read_text(encoding="utf-8"))
        self.assertIn(SENTINEL_BEGIN, agents_rule.read_text(encoding="utf-8"))
        self.assertIn(SENTINEL_BEGIN, trae_rule.read_text(encoding="utf-8"))

        # cursor 卸载：移除 .mdc 并为仍装的 grok 物化 <dest>/grok 规则；AGENTS.md 不受影响
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertFalse(cursor_rule.exists())
        self.assertIn(SENTINEL_BEGIN, grok_rule.read_text(encoding="utf-8"))
        self.assertIn(SENTINEL_BEGIN, agents_rule.read_text(encoding="utf-8"))
        self.assertEqual(run_install("--client", "grok", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertFalse(grok_rule.exists())

        # agents_md 依次减员：中间成员卸载后守则保留，最后一人移除块
        self.assertEqual(run_install("--client", "opencode", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertIn(SENTINEL_BEGIN, agents_rule.read_text(encoding="utf-8"))
        self.assertEqual(run_install("--client", "codex", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertNotIn(SENTINEL_BEGIN, agents_rule.read_text(encoding="utf-8"))

        # trae_rules 反向减员后规则文件随最后一人消失
        self.assertEqual(run_install("--client", "trae", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertIn(SENTINEL_BEGIN, trae_rule.read_text(encoding="utf-8"))
        self.assertEqual(run_install("--client", "trae-cn", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertFalse(trae_rule.exists())
        self.assertFalse((dest / "topicdock").exists())
        for cwd_file in (
            self.workspace_dir / "CLAUDE.md",
            self.workspace_dir / "AGENTS.md",
            self.workspace_dir / ".trae" / "rules" / "topicdock.md",
        ):
            self.assertFalse(cwd_file.exists())


class TestDestPerClientState(InstallLayoutTestCase):
    """C：`--dest` 下每客户端探测、升级选择与选择性卸载均按客户端准确。"""

    def _dest(self) -> Path:
        return self.tmp_root / "dest state"

    def _marker(self, dest: Path, client: str) -> Path:
        return dest / client / ".topicdock-installed"

    def test_detect_installed_only_reports_dest_clients(self):
        dest = self._dest()
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest)).returncode, 0)
        proc = run_install("--detect-installed", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["cursor"])
        self.assertTrue(self._marker(dest, "cursor").is_file())

        self.assertEqual(run_install("--client", "trae", "--dest", str(dest)).returncode, 0)
        proc = run_install("--detect-installed", "--dest", str(dest))
        self.assertEqual(proc.stdout.split(), ["cursor", "trae"])

    def test_upgrade_only_selects_only_dest_installed_clients(self):
        dest = self._dest()
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest)).returncode, 0)
        self.assertEqual(run_install("--client", "trae", "--dest", str(dest)).returncode, 0)
        proc = run_install("--dest", str(dest), "--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("→ 安装/升级 cursor", proc.stdout)
        self.assertIn("→ 安装/升级 trae", proc.stdout)
        for absent in ("claude", "opencode", "codex", "trae-cn", "grok"):
            self.assertNotIn(f"→ 安装/升级 {absent}", proc.stdout)

    def test_selective_uninstall_keeps_shared_tree_until_last(self):
        dest = self._dest()
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest)).returncode, 0)
        self.assertEqual(run_install("--client", "trae", "--dest", str(dest)).returncode, 0)
        tree = dest / "topicdock"
        self.assertTrue(tree.is_dir())
        self.assertTrue((dest / "trae" / "commands" / "topicdock.md").is_file())
        self.assertTrue((dest / "trae" / "hooks.json").is_file())

        proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(tree.is_dir(), "仍有客户端引用时不得删除共享技能树")
        self.assertTrue((dest / "trae" / "commands" / "topicdock.md").is_file())
        self.assertTrue((dest / "trae" / "hooks.json").is_file())
        self.assertFalse((dest / "cursor" / "commands" / "topicdock.md").exists())
        proc = run_install("--detect-installed", "--dest", str(dest))
        self.assertEqual(proc.stdout.split(), ["trae"])

        self.assertEqual(run_install("--client", "trae", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertFalse(tree.exists(), "最后一个客户端卸载后才删除共享技能树")
        self.assertFalse(self._marker(dest, "trae").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "以 root 运行时权限位无效")
    def test_failed_marker_unlink_keeps_marker_and_shared_tree(self):
        """标记移除失败时不得删除共享树：标记/树保持一致并以非 0 状态上报。"""
        dest = self._dest()
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest)).returncode, 0)
        marker = self._marker(dest, "cursor")
        tree = dest / "topicdock"
        self.assertTrue(marker.is_file())
        self.assertTrue(tree.is_dir())

        parent = dest / "cursor"
        os.chmod(parent, 0o555)
        try:
            proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        finally:
            os.chmod(parent, 0o755)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("卸载失败", proc.stderr)
        self.assertTrue(marker.is_file(), "失败的标记移除不得留下已删标记")
        self.assertTrue(tree.is_dir(), "标记仍在时共享技能树必须保留")
        proc = run_install("--detect-installed", "--dest", str(dest))
        self.assertEqual(proc.stdout.split(), ["cursor"], "半态不得造成错误探测")

        # 权限恢复后卸载收敛：标记与共享树一并清理
        proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(tree.exists())


class TestDestVerification(InstallLayoutTestCase):
    """D（install.py 侧）：`--verify --dest` 只对 dest 引擎做 doctor，且完全隔离状态。"""

    def test_verify_with_dest_doctors_dest_clients_only(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        dest = self.tmp_root / "dest verify"
        self.assertEqual(run_install("--client", "trae", "--dest", str(dest)).returncode, 0)
        proc = run_install("--verify", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("自检通过", proc.stdout)
        self.assertIn("trae", proc.stdout)
        self.assertNotIn("claude", proc.stdout)

    def test_verify_dest_does_not_mutate_default_state_watermarks(self):
        """默认解析（无 XDG/水位覆盖）下，doctor 的 GC 也不得触碰预置的真实状态。"""
        dest = self.tmp_root / "dest verify isolation"
        self.assertEqual(run_install("--client", "trae", "--dest", str(dest)).returncode, 0)

        fake_home = self.tmp_root / "fake-real-home"
        state = fake_home / ".local" / "share" / "topicdock"
        watermarks = state / "watermarks"
        watermarks.mkdir(parents=True)
        (state / "managed-hooks.json").write_text("{}", encoding="utf-8")
        (state / "recorder-metrics.json").write_text("{}", encoding="utf-8")
        now = time.time()
        for index in range(205):
            path = watermarks / f"generic-{index:016x}.json"
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (now, now))
        old = watermarks / ("generic-" + "f" * 16 + ".json")
        old.write_text("{}", encoding="utf-8")
        ancient = now - 40 * 24 * 60 * 60
        os.utime(old, (ancient, ancient))

        backup = {key: os.environ.get(key) for key in
                  ("HOME", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR")}
        for key in ("XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR"):
            os.environ.pop(key, None)
        os.environ["HOME"] = str(fake_home)
        try:
            proc = run_install("--verify", "--dest", str(dest))
        finally:
            for key, value in backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(old.exists(), "验证不得删除真实状态中的过期水位")
        self.assertEqual(
            len(list(watermarks.glob("generic-*.json"))), 206,
            "验证不得对真实状态执行水位数量 GC",
        )


class TestInstallHelpExit(InstallLayoutTestCase):
    """E：install.py --help / -h 必须 exit 0。"""

    def test_help_exits_zero(self):
        for flag in ("--help", "-h"):
            proc = run_install(flag)
            self.assertEqual(proc.returncode, 0, (flag, proc.stderr))
            self.assertIn("usage", proc.stdout.lower())


class TestManifestAndDoctor(InstallLayoutTestCase):
    def test_manifest_entry_and_doctor_sync_hook_states(self):
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["v"], 1)
        entry = manifest["hooks"][0]
        hook = self._skill_root("trae") / "scripts" / "topicdock_hook.py"
        self.assertEqual(entry["client"], "trae")
        self.assertEqual(entry["hook_script_path"], str(hook))
        self.assertTrue(os.path.isabs(entry["hook_script_path"]))
        self.assertTrue(hook.is_file())
        self.assertRegex(entry["installed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        store = make_store()
        code, report = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, report)
        self.assertEqual(report["sync_hook"]["status"], "ok")

        self._hooks_path("trae").unlink()
        code, report = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, report)
        self.assertEqual(report["sync_hook"]["status"], "stale")

    def test_missing_hook_script_surfaces_drift_and_uninstall_still_succeeds(self):
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        hook = self._skill_root("trae") / "scripts" / "topicdock_hook.py"
        hook.unlink()
        store = make_store()
        code, report = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, report)
        self.assertEqual(report["sync_hook"]["status"], "drift")

        proc = run_install("--client", "trae", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("trae").exists())
        self.assertFalse(self._hooks_path("trae").exists())
        code, report = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, report)
        self.assertEqual(report["sync_hook"]["status"], "absent")


class TestInstallShellDelegation(TopicDockTestCase):
    """install.sh 纯委托：新 flag 透传 + Bash 侧零硬编码客户端表。"""

    def setUp(self) -> None:
        super().setUp()
        self._sync_env_backup = {
            key: os.environ.get(key)
            for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID",
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR",
                        "GROK_CURSOR_RULES_ENABLED")
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        self.addCleanup(self._restore_sync_env)

    def _restore_sync_env(self) -> None:
        for key, value in self._sync_env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, *args, extra_env=None):
        env = os.environ.copy()
        env["HOME"] = str(self.home_dir)
        env["TOPICDOCK_SRC_DIR"] = str(_REPO_ROOT)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/bash", str(_INSTALL_SH), *args],
            capture_output=True, text=True,
            cwd=str(self.workspace_dir), env=env,
        )

    def _cursor_skill(self) -> Path:
        return self.home_dir / ".cursor" / "skills" / "topicdock"

    def test_list_clients_passthrough(self):
        proc = self._run("--list-clients")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), list(ALL_CLIENTS))
        self.assertFalse(self._cursor_skill().exists())

    def test_comma_clients_passthrough(self):
        proc = self._run("--client", "opencode,trae")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(
            (self.home_dir / ".config" / "opencode" / "skills" / "topicdock" / "SKILL.md").is_file()
        )
        self.assertTrue((self.home_dir / ".trae" / "skills" / "topicdock" / "SKILL.md").is_file())

    def test_detect_installed_passthrough(self):
        self.assertEqual(self._run("--client", "cursor").returncode, 0)
        proc = self._run("--detect-installed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split(), ["cursor"])

    def test_verify_passthrough(self):
        self.assertEqual(self._run("--client", "cursor").returncode, 0)
        proc = self._run("--verify")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("自检通过", proc.stdout)

    def test_dest_first_option_order_installs_and_verifies(self):
        dest = self.tmp_root / "shell dest with spaces"
        proc = self._run("--dest", str(dest), "--client", "trae")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue((dest / "topicdock" / "scripts" / "topicdock_hook.py").is_file())
        self.assertTrue((dest / "rules" / "topicdock.md").is_file())
        self.assertIn("自检通过", proc.stdout)
        self.assertFalse((self.home_dir / ".trae").exists(), "--dest 安装不得写真实 HOME")

    def test_client_first_with_dest_verifies_dest(self):
        dest = self.tmp_root / "shell dest client-first"
        proc = self._run("--client", "trae", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue((dest / "topicdock" / "SKILL.md").is_file())
        self.assertIn("自检通过", proc.stdout)
        self.assertFalse((self.home_dir / ".trae").exists())

    def test_uninstall_post_action_skips_verification(self):
        self.assertEqual(self._run("--client", "cursor").returncode, 0)
        proc = self._run("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertFalse(self._cursor_skill().exists())
        self.assertNotIn("自检通过", proc.stdout, "卸载后不得进入安装自检阶段")
        self.assertNotIn("TopicDock 安装完成", proc.stdout)

    def test_install_sh_has_zero_hardcoded_client_tables(self):
        source = _INSTALL_SH.read_text(encoding="utf-8")
        for needle in ("VALID_CLIENTS", "detect_installed()", "engine_for"):
            self.assertNotIn(needle, source, f"install.sh 不得再含硬编码客户端表: {needle}")
        self.assertIn("--upgrade-only", source)
        self.assertIn("--verify", source)


_QS2_NODE_DRIVER = """\
import assert from "node:assert";
import mod, { appendPointer } from "./plugin/index.js";

// 空 stdout（含纯空白 / 非字符串）→ prompt 原样（QS2：未变化提示词不被改动）
assert.strictEqual(appendPointer("hello", ""), "hello");
assert.strictEqual(appendPointer("hello", " \\n\\t "), "hello");
assert.strictEqual(appendPointer("hello", null), "hello");
// 非空 ≤600 → 追加指针块（钩子自身输出自带 [TopicDock sync] 前缀）
const pointer = "[TopicDock sync] alpha advanced -> td use alpha";
assert.strictEqual(appendPointer("hello", pointer + "\\n"), "hello\\n\\n" + pointer);
// >600（钩子自身会封顶；此处为防御性输入）→ 原样，绝不注入超限字节
assert.strictEqual(appendPointer("p", "x".repeat(601)), "p");
// 600 恰好 → 原样透传，不二次截断
const max = "y".repeat(600);
assert.strictEqual(appendPointer("p", max), "p\\n\\n" + max);
// 默认导出满足宿主契约：唯一非空 id + setup 函数
assert.strictEqual(mod.id, "topicdock-sync");
assert.strictEqual(typeof mod.setup, "function");
console.log("QS2_APPEND_POINTER_OK");
"""

# 钩子级异步时序驱动器（评审 UNTESTED INTERFACE）：桩 ctx 捕获 prompt 处理器，
# 真 pythonBin + 桩探针脚本走完整 execFile 桥；断言（i）钩子 promise 只能在
# event.prompt.text 突变之后 settle（settle 前不得突变、settle 后必须已突变）、
# （ii）空 stdout / 超时 / 非零退出 → prompt 原样、（iii）parentID 子会话不触发探针。
_QS2_HOOK_DRIVER = r"""
import assert from "node:assert";
import { existsSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import mod from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const stage = process.cwd();
const pointer = "[TopicDock sync] alpha advanced -> td use alpha";
const markerPath = join(stage, "marker.txt");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function writeConfig(hookScript) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript }),
  );
}

function makeCtx(session) {
  let handler = null;
  mod.setup({
    session: {
      hook(name, fn) { assert.strictEqual(name, "prompt"); handler = fn; },
      get: async () => session,
    },
  });
  assert.strictEqual(typeof handler, "function", "prompt handler not registered");
  return handler;
}

// (i) 非空 stdout：钩子 promise 只能在突变已生效后 settle
writeConfig(join(stage, "stub_pointer.py"));
let handler = makeCtx({});
let event = { sessionID: "ses-root", prompt: { text: "hello" } };
const pending = handler(event);
await sleep(30); // 桩探针 50ms 后才输出：settle 前不得突变
assert.strictEqual(event.prompt.text, "hello", "hook settle 前不得突变 prompt");
await pending;
assert.strictEqual(event.prompt.text, "hello\n\n" + pointer, "hook settle 后必须已突变");

// 子会话跳过：parentID 存在 → 探针不运行（marker 不出现）且 prompt 不变
writeConfig(join(stage, "stub_marker.py"));
handler = makeCtx({ parentID: "ses-parent" });
event = { sessionID: "ses-child", prompt: { text: "child" } };
await handler(event);
assert.ok(!existsSync(markerPath), "子会话不得触发探针");
assert.strictEqual(event.prompt.text, "child");

// (ii-a) 空 stdout → prompt 原样（settle 后额外一拍仍不得突变）
writeConfig(join(stage, "stub_empty.py"));
handler = makeCtx({});
event = { sessionID: "ses-root", prompt: { text: "keep" } };
await handler(event);
await sleep(50);
assert.strictEqual(event.prompt.text, "keep", "空 stdout 后 prompt 必须保持原样");

// (ii-b) 超时（桩睡 2s > 500ms 上界）→ fail-open，prompt 原样，钩子按上界 settle
writeConfig(join(stage, "stub_slow.py"));
handler = makeCtx({});
event = { sessionID: "ses-root", prompt: { text: "slow" } };
const started = Date.now();
await handler(event);
const elapsed = Date.now() - started;
assert.ok(
  elapsed >= 400 && elapsed < 2000,
  "钩子必须在 500ms 上界附近 settle（实际 " + elapsed + "ms）",
);
assert.strictEqual(event.prompt.text, "slow", "超时后 prompt 必须保持原样");

// (ii-c) 非零退出（error 路径）→ fail-open，prompt 原样
writeConfig(join(stage, "stub_fail.py"));
handler = makeCtx({});
event = { sessionID: "ses-root", prompt: { text: "boom" } };
await handler(event);
assert.strictEqual(event.prompt.text, "boom");

console.log("QS2_HOOK_ASYNC_OK");
"""


class TestOpenCodePlugin(InstallLayoutTestCase):
    """M3：OpenCode V2 薄插件（design M8/C3）安装/卸载对称、manifest、--dest、QS2。"""

    def _plugin_dir(self) -> Path:
        return self.home_dir / ".config" / "opencode" / "plugins" / "topicdock"

    def _plugin_config_path(self) -> Path:
        return self._plugin_dir() / "plugin-config.json"

    def _opencode_jsonc(self) -> Path:
        return self.home_dir / ".config" / "opencode" / "opencode.jsonc"

    def _plugin_source(self, name: str) -> Path:
        return _REPO_ROOT / "adapters" / "opencode_plugin" / name

    def _stage_node_plugin(self):
        """node 驱动测试共用布景：插件 + 桩 node_modules/@opencode/plugin 拷入临时目录。

        桩的 package.json 带 "type": "module"——不依赖 Node ≥22.12 的语法探测。
        返回 (node 可执行文件, 布景目录)；node 缺失时响亮 skipTest。
        """
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用：无法驱动插件 node 测试（响亮跳过）")
        stage = self.tmp_root / "node-stage"
        plugin = stage / "plugin"
        plugin.mkdir(parents=True)
        for name in ("index.js", "package.json"):
            shutil.copyfile(self._plugin_source(name), plugin / name)
        (plugin / "plugin-config.json").write_text(
            json.dumps(
                {
                    "v": 1,
                    "managed_by": "topicdock",
                    "python_bin": "/usr/bin/true",
                    "hook_script": "/tmp/topicdock_hook.py",
                }
            ),
            encoding="utf-8",
        )
        stub_root = stage / "node_modules" / "@opencode" / "plugin"
        stub_root.mkdir(parents=True)
        (stub_root / "package.json").write_text(
            '{"name":"@opencode/plugin","version":"0.0.0","type":"module","main":"index.js"}',
            encoding="utf-8",
        )
        (stub_root / "index.js").write_text(
            "export const Plugin = { define: (definition) => definition };\n",
            encoding="utf-8",
        )
        return node, stage

    def test_registry_marks_opencode_hook_capable(self):
        import adapters

        self.assertTrue(adapters.ADAPTER_REGISTRY["opencode"].supports_hooks)
        self.assertTrue(
            self._plugin_source("index.js").is_file(),
            "插件源码必须随仓库适配器分发",
        )

    def test_plugin_installed_with_opencode(self):
        self.assertFalse(self._opencode_jsonc().exists())
        proc = run_install("--client", "opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plugin = self._plugin_dir()
        for name in ("index.js", "package.json", "plugin-config.json"):
            self.assertTrue((plugin / name).is_file(), f"插件缺 {name}")
        self.assertFalse(
            (plugin / "node_modules").exists(), "插件不得自带 node_modules"
        )
        self.assertEqual(
            (plugin / "index.js").read_text(encoding="utf-8").splitlines()[0],
            "// topicdock:plugin-managed",
        )
        package = json.loads((plugin / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package.get("type"), "module")
        self.assertNotIn("dependencies", package)
        self.assertNotIn("devDependencies", package)
        config = json.loads(self._plugin_config_path().read_text(encoding="utf-8"))
        self.assertEqual(config["managed_by"], "topicdock")
        for key in ("python_bin", "hook_script"):
            self.assertTrue(config[key], key)
            self.assertTrue(os.path.isabs(config[key]), f"{key} 必须是绝对路径")
        self.assertEqual(
            config["hook_script"],
            str(self._skill_root("opencode") / "scripts" / "topicdock_hook.py"),
        )
        # 自动发现无需 opencode.jsonc 条目：宿主配置自始至终不得被创建/编辑
        self.assertFalse(self._opencode_jsonc().exists())
        # 幂等重装仍单份配置
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(len(list(plugin.glob("plugin-config.json"))), 1)

    def test_plugin_manifest_entry_and_uninstall_symmetry(self):
        proc = run_install("--client", "opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entries = [e for e in manifest["hooks"] if e.get("client") == "opencode"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["config_path"], str(self._plugin_config_path()))
        hook = self._skill_root("opencode") / "scripts" / "topicdock_hook.py"
        self.assertEqual(entries[0]["hook_script_path"], str(hook))
        self.assertTrue(os.path.isabs(entries[0]["hook_script_path"]))

        plugin = self._plugin_dir()
        foreign = plugin / "foreign.js"
        foreign.write_text("// not topicdock\n", encoding="utf-8")
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("index.js", "package.json", "plugin-config.json"):
            self.assertFalse((plugin / name).exists(), f"{name} 应随卸载移除")
        self.assertTrue(foreign.is_file(), "外来文件不得被删除")
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [e for e in manifest["hooks"] if e.get("client") == "opencode"], []
        )

    def test_foreign_index_js_blocks_plugin_install(self):
        plugin = self._plugin_dir()
        plugin.mkdir(parents=True)
        (plugin / "index.js").write_text("// foreign plugin\n", encoding="utf-8")
        proc = run_install("--client", "opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("已跳过", proc.stdout)
        self.assertEqual(
            (plugin / "index.js").read_text(encoding="utf-8"),
            "// foreign plugin\n",
            "外来 index.js 不得被覆盖",
        )
        self.assertFalse((plugin / "package.json").exists())
        self.assertFalse(self._plugin_config_path().exists())
        self.assertFalse(self.manifest_path.is_file(), "未接线时不得创建清单")

    def test_no_hooks_skips_plugin(self):
        proc = run_install("--client", "opencode", "--no-hooks")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._plugin_dir().exists())
        self.assertFalse(self.manifest_path.is_file())

    def test_dest_redirects_plugin_and_uninstall_is_symmetric(self):
        dest = self.tmp_root / "plugin dest with spaces"
        proc = run_install("--client", "opencode", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plugin = dest / "opencode" / "plugins" / "topicdock"
        for name in ("index.js", "package.json", "plugin-config.json"):
            self.assertTrue((plugin / name).is_file(), name)
        config = json.loads((plugin / "plugin-config.json").read_text(encoding="utf-8"))
        self.assertTrue(os.path.isabs(config["hook_script"]))
        self.assertEqual(
            config["hook_script"],
            str(dest / "topicdock" / "scripts" / "topicdock_hook.py"),
        )
        manifest = json.loads((dest / "managed-hooks.json").read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "opencode"][0]
        self.assertEqual(entry["config_path"], str(plugin / "plugin-config.json"))
        self.assertFalse(
            (self.home_dir / ".config" / "opencode").exists(),
            "--dest 安装不得写真实 HOME",
        )
        proc = run_install("--client", "opencode", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(plugin.exists())
        remaining = json.loads((dest / "managed-hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [e for e in remaining["hooks"] if e.get("client") == "opencode"], []
        )

    def test_index_js_registers_only_prompt_hook(self):
        text = self._plugin_source("index.js").read_text(encoding="utf-8")
        self.assertIn('ctx.session.hook("prompt"', text)
        self.assertNotIn(
            ".hook(",
            text.replace('ctx.session.hook("prompt"', ""),
            "只允许注册 prompt 钩子",
        )

    def test_append_pointer_semantics_via_node(self):
        node, stage = self._stage_node_plugin()
        driver = stage / "run_qs2.mjs"
        driver.write_text(_QS2_NODE_DRIVER, encoding="utf-8")
        proc = subprocess.run(
            [node, str(driver)],
            cwd=str(stage), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("QS2_APPEND_POINTER_OK", proc.stdout)

    def test_prompt_hook_async_settlement_via_node(self):
        """桩 ctx 驱动完整 prompt 钩子：settle 时序 + fail-open + 子会话跳过。"""
        node, stage = self._stage_node_plugin()
        pointer = "[TopicDock sync] alpha advanced -> td use alpha"
        stubs = {
            "pointer": f"import time; time.sleep(0.05)\nprint({pointer!r})\n",
            "empty": "pass\n",
            "slow": "import time; time.sleep(2)\n",
            "fail": "import sys\nsys.stderr.write('boom')\nsys.exit(1)\n",
            "marker": (
                f"open({str(stage / 'marker.txt')!r}, 'w').write('x')\n"
                f"print({pointer!r})\n"
            ),
        }
        for name, body in stubs.items():
            (stage / f"stub_{name}.py").write_text(body, encoding="utf-8")
        driver = stage / "run_hook.mjs"
        driver.write_text(_QS2_HOOK_DRIVER, encoding="utf-8")
        env = dict(os.environ, TOPICDOCK_TEST_PY=sys.executable)
        proc = subprocess.run(
            [node, str(driver)],
            cwd=str(stage), capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("QS2_HOOK_ASYNC_OK", proc.stdout)


class TestRuleDeliveryPort(InstallLayoutTestCase):
    """RuleDelivery 端口与 ClientAdapter 模板钩子（M1，行为保持重构）。"""

    _CLIENTS = ("claude", "opencode", "codex", "trae", "trae-cn")

    def _ctx(self):
        from adapters import ADAPTER_REGISTRY
        from adapters.base import InstallContext

        dest = self.tmp_root / "rd-dest"
        dest.mkdir(exist_ok=True)
        ctx = InstallContext(
            dest=dest,
            repo_root=_REPO_ROOT,
            skill_md=_SKILL_MD,
            references_dir=_REPO_ROOT / "references",
            engine_path=_REPO_ROOT / "scripts" / "topicdock.py",
            hook_script_source=_REPO_ROOT / "scripts" / "topicdock_hook.py",
            template_path=_TEMPLATE,
            py_bin=sys.executable,
            hook_mode="auto",
            shell="posix",
            notes=[],
            registry=ADAPTER_REGISTRY,
        )
        ctx.state_dir = dest
        ctx.watermark_dir = dest / "watermarks"
        return ctx

    def test_install_uninstall_have_no_name_branches(self):
        import inspect

        from adapters.base import ClientAdapter

        for fn in (ClientAdapter.install, ClientAdapter.uninstall):
            self.assertNotIn("self.name ==", inspect.getsource(fn))

    def test_verify_rules_empty_for_all_clients(self):
        from adapters import ADAPTER_REGISTRY

        ctx = self._ctx()
        for client in self._CLIENTS:
            self.assertEqual(ADAPTER_REGISTRY[client].verify_rules(ctx), [], client)

    def test_global_rule_clients_verify_reports_missing_rule_file(self):
        from adapters import ADAPTER_REGISTRY

        ctx = self._ctx()
        for client, rel in (("cursor", "cursor/rules/topicdock.mdc"),
                            ("grok", "grok/rules/topicdock.md")):
            errors = ADAPTER_REGISTRY[client].verify_rules(ctx)
            self.assertEqual(len(errors), 1, client)
            self.assertIn(str(ctx.dest / rel), errors[0])

    def test_rule_delivery_types(self):
        from adapters import ADAPTER_REGISTRY
        from adapters.base import (
            CURSOR_RULE_FILE,
            GROK_RULE_FILE,
            CursorDedupRuleDelivery,
            GlobalRuleSharingPolicy,
            GrokDedupRuleDelivery,
            OwnedBlockRule,
            SharedGroupBlockRule,
        )

        self.assertIsInstance(ADAPTER_REGISTRY["claude"].rule_delivery(), OwnedBlockRule)
        for client in ("opencode", "codex", "trae", "trae-cn"):
            delivery = ADAPTER_REGISTRY[client].rule_delivery()
            self.assertIsInstance(delivery, SharedGroupBlockRule, client)
            self.assertEqual(
                delivery.group, ADAPTER_REGISTRY[client].shared_rule_group, client
            )
        cursor = ADAPTER_REGISTRY["cursor"].rule_delivery()
        self.assertIsInstance(cursor, CursorDedupRuleDelivery)
        self.assertIs(cursor.inner, CURSOR_RULE_FILE)
        grok = ADAPTER_REGISTRY["grok"].rule_delivery()
        self.assertIsInstance(grok, GrokDedupRuleDelivery)
        self.assertIs(grok.inner, GROK_RULE_FILE)
        self.assertIs(GlobalRuleSharingPolicy.cursor_rule, CURSOR_RULE_FILE)
        self.assertIs(GlobalRuleSharingPolicy.grok_rule, GROK_RULE_FILE)

    def test_uninstall_artifact_failure_skips_rule_delivery(self):
        from unittest import mock

        from adapters import ADAPTER_REGISTRY
        from adapters.base import (
            ClientAdapter,
            ManagedRuleFile,
            OwnedBlockRule,
            SharedGroupBlockRule,
        )

        ctx = self._ctx()
        for client in ("claude", "cursor", "trae", "grok"):
            adapter = ADAPTER_REGISTRY[client]
            with mock.patch.object(
                ClientAdapter, "_remove_install_artifacts",
                side_effect=OSError("boom"),
            ), mock.patch.object(OwnedBlockRule, "uninstall") as owned, \
                    mock.patch.object(SharedGroupBlockRule, "uninstall") as shared, \
                    mock.patch.object(ManagedRuleFile, "uninstall") as managed, \
                    mock.patch.object(ManagedRuleFile, "install") as managed_install:
                with self.assertRaises(OSError):
                    adapter.uninstall(ctx)
            owned.assert_not_called()
            shared.assert_not_called()
            managed.assert_not_called()
            managed_install.assert_not_called()


class _StubRuleAdapter:
    """ManagedRuleFile 只依赖 adapter.skills_root(ctx)。"""

    def __init__(self, skills_root):
        self._skills_root = skills_root

    def skills_root(self, ctx):
        return self._skills_root


def _engine_block(skill_dir) -> str:
    return (
        f"{SENTINEL_BEGIN}\n"
        f"- **Invoke**: `python3 {skill_dir / 'scripts' / 'topicdock.py'}`\n"
        f"{SENTINEL_END}\n"
    )


class TestManagedRuleFile(TopicDockTestCase):
    """C2：ManagedRuleFile 安装/升级/卸载/校验与 symlink_safe_atomic_write（M2）。"""

    def setUp(self) -> None:
        super().setUp()
        import types

        from adapters.base import CURSOR_RULE_FRONTMATTER, ManagedRuleFile

        self.dest = self.tmp_root / "mrf-dest"
        self.dest.mkdir()
        self.skills = self.tmp_root / "mrf-skills"
        self.adapter = _StubRuleAdapter(self.skills)
        self.ctx = types.SimpleNamespace(dest=self.dest, notes=[])
        self.mdc = ManagedRuleFile(
            "cursor", (".cursor", "rules"), "topicdock.mdc", CURSOR_RULE_FRONTMATTER
        )
        self.md = ManagedRuleFile("grok", (".grok", "rules"), "topicdock.md")
        self.block = _engine_block(self.skills / "topicdock")

    def _install(self, rule=None, factory=_engine_block):
        (rule or self.mdc).install(self.adapter, self.ctx, factory)

    def _fresh_mdc_text(self, block=None) -> str:
        from adapters.base import CURSOR_RULE_FRONTMATTER, RULE_MANAGED_SENTINEL

        return f"{CURSOR_RULE_FRONTMATTER}\n{RULE_MANAGED_SENTINEL}\n\n{block or self.block}"

    def _external_target(self, name="dotfile.mdc") -> Path:
        ext = self.tmp_root / "dotfiles"
        ext.mkdir(exist_ok=True)
        return ext / name

    # ----- 常量与路径 -----
    def test_constants(self):
        from adapters.base import CURSOR_RULE_FRONTMATTER, RULE_MANAGED_SENTINEL

        self.assertEqual(RULE_MANAGED_SENTINEL, "<!-- topicdock:rule-managed -->")
        self.assertEqual(
            CURSOR_RULE_FRONTMATTER,
            "---\ndescription: TopicDock cross-client topic memory resident wakeup rules\n"
            "alwaysApply: true\n---",
        )

    def test_path_dest_and_home(self):
        self.assertEqual(
            self.mdc.path(self.ctx), self.dest / "cursor" / "rules" / "topicdock.mdc"
        )
        self.ctx.dest = None
        self.assertEqual(
            self.mdc.path(self.ctx), self.home_dir / ".cursor" / "rules" / "topicdock.mdc"
        )
        self.assertEqual(
            self.md.path(self.ctx), self.home_dir / ".grok" / "rules" / "topicdock.md"
        )

    # ----- 安装 -----
    def test_fresh_mdc_write(self):
        self._install()
        path = self.mdc.path(self.ctx)
        self.assertEqual(path.read_text(encoding="utf-8"), self._fresh_mdc_text())
        self.assertIn(str(self.skills / "topicdock" / "scripts" / "topicdock.py"),
                      path.read_text(encoding="utf-8"))
        self.assertEqual(self.ctx.notes, [])

    def test_fresh_md_write_without_frontmatter_under_home(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        self.ctx.dest = None
        self._install(self.md)
        path = self.home_dir / ".grok" / "rules" / "topicdock.md"
        self.assertEqual(
            path.read_text(encoding="utf-8"), f"{RULE_MANAGED_SENTINEL}\n\n{self.block}"
        )

    def test_idempotent_reinstall(self):
        self._install()
        first = self.mdc.path(self.ctx).read_bytes()
        self._install()
        self.assertEqual(self.mdc.path(self.ctx).read_bytes(), first)
        self.assertEqual(self.ctx.notes, [])

    def test_upgrade_replaces_only_sentinel_slice(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        old_block = f"{SENTINEL_BEGIN}\nold engine /old/topicdock.py\n{SENTINEL_END}"
        before = (
            "---\ndescription: my edited description\nalwaysApply: true\nglobs: '*'\n---\n"
            "<!-- topicdock:rule-managed -->\n\nmy note before\n\n"
        )
        after = "\n\nmy note after\n"
        path.write_text(before + old_block + after, encoding="utf-8")
        self._install()
        self.assertEqual(
            path.read_text(encoding="utf-8"), before + self.block.rstrip("\n") + after
        )

    def test_upgrade_begin_without_end(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        head = "user head\n"
        path.write_text(head + f"{SENTINEL_BEGIN}\ntruncated", encoding="utf-8")
        self._install()
        self.assertEqual(path.read_text(encoding="utf-8"), head + self.block)

    def test_foreign_file_refused(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"---\nalwaysApply: true\n---\nmine\n")
        self._install()
        self.assertEqual(path.read_bytes(), b"---\nalwaysApply: true\n---\nmine\n")
        self.assertEqual(len(self.ctx.notes), 1)
        self.assertTrue(
            self.ctx.notes[0].startswith(f"提示: 拒绝覆盖外来规则文件 {path}"),
            self.ctx.notes[0],
        )

    def test_non_utf8_file_refused(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        raw = b"\xff\xfe" + SENTINEL_BEGIN.encode() + b"\x80"
        path.write_bytes(raw)
        self._install()
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(len(self.ctx.notes), 1)
        self.assertIn(f"拒绝覆盖外来规则文件 {path}", self.ctx.notes[0])

    def test_symlink_install_and_upgrade_keep_link(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self._external_target()
        target.write_text(
            f"user head\n{SENTINEL_BEGIN}\nold\n{SENTINEL_END}\nuser tail\n",
            encoding="utf-8",
        )
        os.symlink(target, path)
        self._install()
        self.assertTrue(os.path.islink(path))
        self.assertEqual(
            target.read_text(encoding="utf-8"), f"user head\n{self.block}user tail\n"
        )
        self._install(factory=lambda d: _engine_block(Path("/new")))
        self.assertTrue(os.path.islink(path))
        self.assertIn("/new/scripts/topicdock.py", target.read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), [target.name])

    def test_dangling_symlink_install_writes_through_link(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self._external_target()
        os.symlink(target, path)
        self._install()
        self.assertTrue(os.path.islink(path))
        self.assertEqual(target.read_text(encoding="utf-8"), self._fresh_mdc_text())

    def test_symlink_loop_raises_oserror(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        other = path.parent / "loop-other"
        os.symlink(other, path)
        os.symlink(path, other)
        with self.assertRaises(OSError):
            self._install()
        self.assertTrue(os.path.islink(path))
        self.assertEqual(os.readlink(path), str(other))

    def test_symlink_missing_target_parent_raises_oserror(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self.tmp_root / "no-such-dir" / "dotfile.mdc"
        os.symlink(target, path)
        with self.assertRaises(OSError):
            self._install()
        self.assertFalse(target.parent.exists())
        self.assertTrue(os.path.islink(path))

    def test_symlink_safe_atomic_write_helper(self):
        from adapters.base import symlink_safe_atomic_write

        plain = self.tmp_root / "plain" / "f.md"
        symlink_safe_atomic_write(plain, "x")
        self.assertEqual(plain.read_text(encoding="utf-8"), "x")
        target = self._external_target("t.md")
        target.write_text("old", encoding="utf-8")
        link = self.tmp_root / "link.md"
        os.symlink(target, link)
        symlink_safe_atomic_write(link, "new")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(target.read_text(encoding="utf-8"), "new")
        loop_a, loop_b = self.tmp_root / "la", self.tmp_root / "lb"
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
        with self.assertRaises(OSError):
            symlink_safe_atomic_write(loop_a, "y")

    def test_install_write_oserror_propagates(self):
        from unittest import mock

        with mock.patch("adapters.base.atomic_write_text", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                self._install()

    # ----- 卸载 -----
    def test_uninstall_unmodified_regular_file_unlinked(self):
        self._install()
        path = self.mdc.path(self.ctx)
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertFalse(path.exists())
        self.assertEqual(self.ctx.notes, [])

    def test_uninstall_unmodified_md_unlinked(self):
        self._install(self.md)
        self.md.uninstall(self.adapter, self.ctx)
        self.assertFalse(self.md.path(self.ctx).exists())

    def test_uninstall_keeps_user_notes(self):
        self._install()
        path = self.mdc.path(self.ctx)
        path.write_text(
            path.read_text(encoding="utf-8") + "\nmy side note\n", encoding="utf-8"
        )
        self.mdc.uninstall(self.adapter, self.ctx)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertNotIn(SENTINEL_END, text)
        self.assertIn("my side note", text)
        self.assertTrue(text.startswith("---\ndescription: TopicDock"))

    def test_uninstall_keeps_user_edited_frontmatter(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        edited = "---\ndescription: mine\nalwaysApply: false\n---"
        path.write_text(f"{edited}\n{RULE_MANAGED_SENTINEL}\n\n{self.block}", encoding="utf-8")
        self.mdc.uninstall(self.adapter, self.ctx)
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(edited))
        self.assertNotIn(SENTINEL_BEGIN, text)

    def test_uninstall_symlink_empty_remainder_removes_link_only(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self._external_target()
        target.write_text(self._fresh_mdc_text(), encoding="utf-8")
        os.symlink(target, path)
        before = target.read_bytes()
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertFalse(os.path.lexists(path))
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(len(self.ctx.notes), 1)
        self.assertIn(str(path), self.ctx.notes[0])
        self.assertIn(str(target), self.ctx.notes[0])

    def test_uninstall_symlink_with_user_notes_keeps_link(self):
        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self._external_target()
        target.write_text(self._fresh_mdc_text() + "\nmy dotfile note\n", encoding="utf-8")
        os.symlink(target, path)
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertTrue(os.path.islink(path))
        text = target.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertIn("my dotfile note", text)
        self.assertEqual(self.ctx.notes, [])

    def test_uninstall_foreign_missing_and_non_utf8_noop(self):
        path = self.mdc.path(self.ctx)
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertFalse(os.path.lexists(path))
        path.parent.mkdir(parents=True)
        for raw in (b"---\nalwaysApply: true\n---\nforeign\n",
                    b"\xff" + SENTINEL_BEGIN.encode() + b"\x80"):
            path.write_bytes(raw)
            self.mdc.uninstall(self.adapter, self.ctx)
            self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(self.ctx.notes, [])

    # ----- 余量保留卸载后的重装（RULE_MANAGED_SENTINEL 视为所有权） -----
    def _install_with_notes_then_uninstall(self) -> Path:
        self._install()
        path = self.mdc.path(self.ctx)
        symlink_target = Path(os.path.realpath(path))
        symlink_target.write_text(
            symlink_target.read_text(encoding="utf-8") + "\nmy side note\n",
            encoding="utf-8",
        )
        self.mdc.uninstall(self.adapter, self.ctx)
        return path

    def test_reinstall_after_note_preserving_uninstall(self):
        from adapters.base import CURSOR_RULE_FRONTMATTER, RULE_MANAGED_SENTINEL

        path = self._install_with_notes_then_uninstall()
        after_uninstall = path.read_bytes()
        self.assertNotIn(SENTINEL_BEGIN.encode(), after_uninstall)
        self._install()
        text = path.read_text(encoding="utf-8")
        self.assertTrue(
            text.startswith(f"{CURSOR_RULE_FRONTMATTER}\n{RULE_MANAGED_SENTINEL}\n\n{SENTINEL_BEGIN}")
        )
        self.assertIn(self.block.rstrip("\n"), text)
        self.assertTrue(text.endswith("my side note\n"))
        self.assertEqual(self.ctx.notes, [])
        self.assertEqual(self.mdc.verify(self.adapter, self.ctx), [])
        reinstalled = path.read_bytes()
        self._install()
        self.assertEqual(path.read_bytes(), reinstalled)
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertEqual(path.read_bytes(), after_uninstall)

    def test_reinstall_marker_only_preserves_user_bytes(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        head = f"---\ndescription: mine\nalwaysApply: false\n---\n{RULE_MANAGED_SENTINEL}\n"
        path.write_text(head + "note right below\n", encoding="utf-8")
        self._install()
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            head + "\n" + self.block + "note right below\n",
        )
        path.write_text(head, encoding="utf-8")
        self._install()
        self.assertEqual(path.read_text(encoding="utf-8"), head + "\n" + self.block)
        self.assertEqual(self.ctx.notes, [])

    def test_reinstall_note_before_block_keeps_end_sentinel_line(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        fm = "---\ndescription: mine\n---"
        path.write_text(
            f"{fm}\n{RULE_MANAGED_SENTINEL}\n\nmy note before\n\n{self.block}",
            encoding="utf-8",
        )
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            f"{fm}\n{RULE_MANAGED_SENTINEL}\n\nmy note before\n",
        )
        self._install()
        text = path.read_text(encoding="utf-8")
        self.assertIn(f"{SENTINEL_END}\n", text)
        self.assertIn("\nmy note before\n", text)
        self.assertTrue(text.startswith(f"{fm}\n{RULE_MANAGED_SENTINEL}\n\n{SENTINEL_BEGIN}"))
        reinstalled = path.read_bytes()
        self._install()
        self.assertEqual(path.read_bytes(), reinstalled)

    def test_reinstall_marker_only_keeps_heading_at_line_start(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        head = f"---\ndescription: mine\n---\n{RULE_MANAGED_SENTINEL}\n"
        path.write_text(head + "\n# User Heading\n", encoding="utf-8")
        self._install()
        text = path.read_text(encoding="utf-8")
        self.assertIn(f"{SENTINEL_END}\n", text)
        self.assertIn("\n# User Heading\n", text)
        self.assertTrue(text.startswith(head + "\n" + SENTINEL_BEGIN))

    def test_reinstall_marker_only_block_without_trailing_newline(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        head = f"{RULE_MANAGED_SENTINEL}\n"
        for rest in ("\nnote a\n", "\n\n\nnote b\n", "note c\n"):
            path.write_text(head + rest, encoding="utf-8")
            self._install(factory=lambda d: _engine_block(d).rstrip("\n"))
            text = path.read_text(encoding="utf-8")
            self.assertIn(f"{SENTINEL_END}\n", text, rest)
            self.assertIn(rest.strip("\n"), text.splitlines(), rest)

    def test_reinstall_marker_only_through_symlink(self):
        from adapters.base import RULE_MANAGED_SENTINEL

        path = self.mdc.path(self.ctx)
        path.parent.mkdir(parents=True)
        target = self._external_target()
        target.write_text(self._fresh_mdc_text() + "\nmy dotfile note\n", encoding="utf-8")
        os.symlink(target, path)
        self.mdc.uninstall(self.adapter, self.ctx)
        after_uninstall = target.read_bytes()
        self.assertIn(RULE_MANAGED_SENTINEL.encode(), after_uninstall)
        self._install()
        self.assertTrue(os.path.islink(path))
        text = target.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn("my dotfile note", text)
        reinstalled = target.read_bytes()
        self._install()
        self.assertTrue(os.path.islink(path))
        self.assertEqual(target.read_bytes(), reinstalled)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), [target.name])

    def test_marker_only_file_uninstall_noop_and_verify_fails(self):
        path = self._install_with_notes_then_uninstall()
        before = path.read_bytes()
        self.mdc.uninstall(self.adapter, self.ctx)
        self.assertEqual(path.read_bytes(), before)
        errors = self.mdc.verify(self.adapter, self.ctx)
        self.assertEqual(len(errors), 1)
        self.assertIn(str(path), errors[0])
        self.assertNotIn("外来", errors[0])

    # ----- 校验 -----
    def test_verify_messages(self):
        path = self.mdc.path(self.ctx)
        missing = self.mdc.verify(self.adapter, self.ctx)
        self.assertEqual(len(missing), 1)
        self.assertIn(str(path), missing[0])
        self._install()
        self.assertEqual(self.mdc.verify(self.adapter, self.ctx), [])
        path.write_text("foreign\n", encoding="utf-8")
        foreign = self.mdc.verify(self.adapter, self.ctx)
        self.assertEqual(len(foreign), 1)
        self.assertIn(str(path), foreign[0])
        self.assertNotEqual(foreign[0].replace(str(path), ""),
                            missing[0].replace(str(path), ""))


def _legacy_block(engine) -> str:
    """旧版安装器写入 <cwd>/AGENTS.md 的守则块形态（Invoke 行指向给定引擎）。"""
    return (
        f"{SENTINEL_BEGIN}\n"
        "## TopicDock Resident Rules (auto-injected by scripts/install.py; do not edit manually)\n"
        "- **TopicDock Read (Mount)**: legacy\n"
        f"- **Invoke**: `python3 {engine} <subcommand> …` (alias `td`); see skill docs.\n"
        "- **Exit codes**: td exit codes: 0=OK\n"
        f"{SENTINEL_END}\n"
    )


class TestGlobalRuleClients(InstallLayoutTestCase):
    """QS1 + D3：cursor/grok 用户级全局规则、零 <cwd>/AGENTS.md 编辑、无钩子。"""

    def test_cursor_and_grok_global_rules_without_agents_md(self):
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self._cursor_rule().read_text(encoding="utf-8")
        self.assertTrue(text.startswith(
            "---\ndescription: TopicDock cross-client topic memory resident wakeup rules\n"
            f"alwaysApply: true\n---\n{RULE_MANAGED_SENTINEL}\n\n{SENTINEL_BEGIN}\n"
        ))
        self._assert_global_rule("cursor")
        self.assertFalse(self._agents_md().exists())

        # 显式关闭兼容加载 → grok 规则独立物化，指向 grok 引擎
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "false"
        proc = run_install("--client", "grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("grok")
        text = self._grok_rule().read_text(encoding="utf-8")
        self.assertTrue(text.startswith(f"{RULE_MANAGED_SENTINEL}\n\n{SENTINEL_BEGIN}\n"))
        self._assert_global_rule("grok")
        self.assertNotIn(self._engine("cursor"), text)
        self.assertFalse(self._agents_md().exists())

    def test_grok_alone_materializes_rule(self):
        proc = run_install("--client", "grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_skill_layout("grok")
        self._assert_global_rule("grok")
        self.assertFalse(self._cursor_rule().exists())
        self.assertFalse((self.home_dir / ".cursor").exists())
        self.assertFalse(self._agents_md().exists())
        self.assertFalse((self.home_dir / ".grok" / "commands").exists(), "grok 无命令模板")

    def test_cursor_and_grok_have_no_hooks(self):
        from adapters import ADAPTER_REGISTRY

        self.assertIs(ADAPTER_REGISTRY["cursor"].supports_hooks, False)
        self.assertIs(ADAPTER_REGISTRY["grok"].supports_hooks, False)
        proc = run_install("--client", "cursor,grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for path in (
            self.home_dir / ".cursor" / "hooks.json",
            self.home_dir / ".grok" / "hooks.json",
            self.home_dir / ".grok" / "hooks",
        ):
            self.assertFalse(path.exists(), f"不得写入钩子: {path}")
        if self.manifest_path.is_file():
            entries = json.loads(self.manifest_path.read_text(encoding="utf-8"))["hooks"]
            self.assertEqual(
                [e for e in entries if e.get("client") in ("cursor", "grok")], []
            )
        self.assertNotIn("--with-hooks", proc.stdout)


class TestCursorGrokDedup(InstallLayoutTestCase):
    """QS2：cursor ↔ grok 去重矩阵（顺序无关、fail-safe 物化、卸载恢复）。"""

    def _grok_config(self, text: str) -> None:
        path = self.home_dir / ".grok" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _assert_single_active_rule(self) -> None:
        self._assert_global_rule("cursor")
        self.assertFalse(self._grok_rule().exists(), "去重后 grok 规则不得存在")
        self._assert_skill_layout("grok")

    def _assert_both_rules(self) -> None:
        self._assert_global_rule("cursor")
        self._assert_global_rule("grok")

    def test_cursor_then_grok(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--client", "grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_single_active_rule()
        self.assertIn(str(self._grok_rule()), proc.stdout)
        self.assertIn("install.py --client grok", proc.stdout, "去重提示须含重跑指引")

    def test_grok_then_cursor_removes_grok_rule(self):
        self.assertEqual(run_install("--client", "grok").returncode, 0)
        self._assert_global_rule("grok")
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_single_active_rule()
        self.assertIn("install.py --client grok", proc.stdout)

    def test_comma_lists_in_both_orders(self):
        for spec in ("cursor,grok", "grok,cursor"):
            proc = run_install("--client", spec)
            self.assertEqual(proc.returncode, 0, (spec, proc.stderr))
            self._assert_single_active_rule()

    def test_client_all_has_exactly_one_active_rule(self):
        proc = run_install("--client", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self._assert_single_active_rule()

    def test_cursor_uninstall_materializes_grok_rule(self):
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_single_active_rule()
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._cursor_rule().exists())
        self.assertFalse(self._skill_root("cursor").exists())
        self._assert_global_rule("grok")
        self.assertNotIn(self._engine("cursor"), self._grok_rule().read_text(encoding="utf-8"))
        self.assertIn(f"已为仍安装的 grok 恢复 {self._grok_rule()}", proc.stdout)

    def test_cursor_uninstall_with_foreign_grok_rule_skips_recovery_note(self):
        foreign = b"# my own grok rule\n"
        self._grok_rule().parent.mkdir(parents=True)
        self._grok_rule().write_bytes(foreign)
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self.assertEqual(self._grok_rule().read_bytes(), foreign)
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._grok_rule().read_bytes(), foreign, "外来 grok 规则必须字节不变")
        self.assertIn(f"拒绝覆盖外来规则文件 {self._grok_rule()}", proc.stdout)
        self.assertNotIn("已为仍安装的 grok 恢复", proc.stdout, "未物化时不得声称已恢复")

    def test_cursor_uninstall_without_grok_does_not_create_grok_rule(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(run_install("--client", "cursor", "--uninstall").returncode, 0)
        self.assertFalse(self._cursor_rule().exists())
        self.assertFalse((self.home_dir / ".grok").exists())

    def test_foreign_mdc_falls_back_to_grok_rule(self):
        foreign = b"---\nalwaysApply: true\n---\nmy own cursor rule\n"
        self._cursor_rule().parent.mkdir(parents=True)
        self._cursor_rule().write_bytes(foreign)
        proc = run_install("--client", "cursor,grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._cursor_rule().read_bytes(), foreign, "外来 .mdc 必须字节不变")
        self.assertIn(f"拒绝覆盖外来规则文件 {self._cursor_rule()}", proc.stdout)
        self._assert_global_rule("grok")
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._cursor_rule().read_bytes(), foreign)
        self._assert_global_rule("grok")

    def test_compat_rules_false_keeps_both(self):
        self._grok_config("[compat.cursor]\nrules = false\n")
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_compat_toggled_off_after_dedup_rerun_grok_materializes(self):
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_single_active_rule()
        self._grok_config("[compat]\ncursor.rules = false\n")
        self.assertEqual(run_install("--client", "grok").returncode, 0)
        self._assert_both_rules()
        # 重新开启（显式 true）后再装 cursor：再次去重
        self._grok_config("compat.cursor.rules = true\n")
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self._assert_single_active_rule()

    def test_malformed_toml_keeps_both(self):
        self._grok_config("[compat.cursor\nrules = = true\n")
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_non_utf8_config_keeps_both(self):
        path = self.home_dir / ".grok" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"[compat.cursor]\nrules = true # \xff\n")
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_inline_table_keeps_both(self):
        self._grok_config("[compat]\ncursor = { rules = true }\n")
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_env_false_keeps_both(self):
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "false"
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_env_unrecognized_value_keeps_both(self):
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "maybe"
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_both_rules()

    def test_env_true_overrides_config_false(self):
        self._grok_config("[compat.cursor]\nrules = false\n")
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "TRUE"
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self._assert_single_active_rule()


class TestDedupPreservesUserNotes(InstallLayoutTestCase):
    """QS3：去重清理保留 grok 规则中的用户备注；cursor 卸载后在备注旁重挂守则块。"""

    def test_dedup_cleanup_then_cursor_uninstall_rematerializes_with_notes(self):
        self.assertEqual(run_install("--client", "grok").returncode, 0)
        rule = self._grok_rule()
        rule.write_text(rule.read_text(encoding="utf-8") + "\nmy grok side note\n",
                        encoding="utf-8")
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertTrue(rule.is_file(), "含用户备注的 grok 规则不得被删除")
        text = rule.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertNotIn(SENTINEL_END, text)
        self.assertIn("my grok side note", text)

        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = rule.read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertIn(self._engine("grok"), text)
        self.assertIn("my grok side note", text)

    def test_symlinked_mdc_stays_symlink_across_install_and_upgrade(self):
        dotfiles = self.tmp_root / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "topicdock.mdc"
        link = self._cursor_rule()
        link.parent.mkdir(parents=True)
        os.symlink(target, link)
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(target))
        self.assertIn(self._engine("cursor"), target.read_text(encoding="utf-8"))
        target.write_text(target.read_text(encoding="utf-8") + "\nmy dotfile note\n",
                          encoding="utf-8")
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(link.is_symlink(), "升级不得把符号链接替换为普通文件")
        text = target.read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertIn("my dotfile note", text)
        self.assertEqual(sorted(p.name for p in dotfiles.iterdir()), ["topicdock.mdc"])


class TestLegacyCursorAgentsMdMigration(InstallLayoutTestCase):
    """C4：遗留 cursor 拥有的 <cwd>/AGENTS.md 块——无同伴则剥离、有同伴则改指向，他人块不动。"""

    USER_TEXT = "# 项目说明\n\n用户自有内容。\n"

    def _seed_legacy(self) -> Path:
        path = self._agents_md()
        path.write_text(self.USER_TEXT + "\n" + _legacy_block(self._engine("cursor")),
                        encoding="utf-8")
        return path

    def test_cursor_only_legacy_block_stripped_on_install(self):
        path = self._seed_legacy()
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertNotIn(self._engine("cursor"), text)
        self.assertIn("用户自有内容。", text)
        self.assertIn(str(path), proc.stdout)
        self._assert_global_rule("cursor")

    def test_cursor_only_legacy_block_stripped_on_uninstall(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        path = self._seed_legacy()
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertIn("用户自有内容。", text)

    def test_legacy_block_rewritten_to_installed_opencode(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        path = self._seed_legacy()
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertIn(self._engine("opencode"), text)
        self.assertNotIn(self._engine("cursor"), text)
        self.assertIn("用户自有内容。", text)
        self.assertIn("opencode", proc.stdout)

    def test_legacy_block_rewritten_to_installed_codex(self):
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        path = self._seed_legacy()
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn(self._engine("codex"), text)
        self.assertNotIn(self._engine("cursor"), text)

    def test_opencode_owned_block_untouched_by_cursor(self):
        self._agents_md().write_text(self.USER_TEXT, encoding="utf-8")
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        before = self._agents_md().read_bytes()
        self.assertIn(self._engine("opencode").encode(), before)
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(self._agents_md().read_bytes(), before)
        self.assertEqual(run_install("--client", "cursor", "--uninstall").returncode, 0)
        self.assertEqual(self._agents_md().read_bytes(), before)

    def test_unrelated_and_unreadable_agents_md_untouched(self):
        path = self._agents_md()
        foreign_engine = self.tmp_root / "elsewhere" / "topicdock.py"
        cases = (
            (self.USER_TEXT + _legacy_block(foreign_engine)).encode("utf-8"),
            # 缺 SENTINEL_END 的残缺块：不构成可判定归属的切片
            (self.USER_TEXT + _legacy_block(self._engine("cursor"))).replace(
                SENTINEL_END, "").encode("utf-8"),
            b"\xff\xfe" + _legacy_block(self._engine("cursor")).encode("utf-8"),
        )
        for raw in cases:
            path.write_bytes(raw)
            self.assertEqual(run_install("--client", "cursor").returncode, 0)
            self.assertEqual(path.read_bytes(), raw)

    def test_dest_install_skips_legacy_migration(self):
        path = self._seed_legacy()
        before = path.read_bytes()
        dest = self.tmp_root / "legacy dest"
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest)).returncode, 0)
        self.assertEqual(run_install("--client", "cursor", "--dest", str(dest),
                                     "--uninstall").returncode, 0)
        self.assertEqual(path.read_bytes(), before, "--dest 模式不得迁移真实 cwd 的 AGENTS.md")


class TestAgentsMdGroupRegression(InstallLayoutTestCase):
    """QS4：agents_md 组收窄为 opencode/codex 后的存量行为。"""

    def test_opencode_uninstall_hands_block_to_codex_not_cursor(self):
        for client in ("opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self._agents_md().read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertIn(self._engine("codex"), text)
        self.assertNotIn(self._engine("opencode"), text)
        self.assertNotIn(self._engine("cursor"), text)
        self._assert_global_rule("cursor")

    def test_opencode_only_lifecycle_unchanged(self):
        self._agents_md().write_text("# 项目说明\n", encoding="utf-8")
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        text = self._agents_md().read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertIn(self._engine("opencode"), text)
        self.assertTrue(self._command_path("opencode").is_file())
        plugin = self.home_dir / ".config" / "opencode" / "plugins" / "topicdock"
        self.assertTrue((plugin / "plugin-config.json").is_file())
        self.assertFalse(self._cursor_rule().exists())
        self.assertFalse((self.home_dir / ".grok").exists())
        self.assertEqual(run_install("--client", "opencode", "--uninstall").returncode, 0)
        text = self._agents_md().read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL_BEGIN, text)
        self.assertIn("# 项目说明", text)
        self.assertFalse(self._command_path("opencode").exists())
        self.assertFalse((plugin / "plugin-config.json").exists())


class TestDestGlobalRules(InstallLayoutTestCase):
    """QS5：`--dest` 下 cursor/grok 规则与 compat 配置全部隔离到 <dest>。"""

    def _dest(self) -> Path:
        return self.tmp_root / "dest global rules"

    def _assert_real_locations_untouched(self) -> None:
        self.assertFalse((self.home_dir / ".cursor").exists())
        self.assertFalse((self.home_dir / ".grok").exists())
        self.assertFalse(self._agents_md().exists())

    def test_all_dest_deduplicates_and_isolates(self):
        dest = self._dest()
        proc = run_install("--client", "all", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cursor_rule = dest / "cursor" / "rules" / "topicdock.mdc"
        text = cursor_rule.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn("alwaysApply: true", text)
        self.assertIn(str(dest / "topicdock" / "scripts" / "topicdock.py"), text)
        self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists())
        self.assertTrue((dest / "grok" / ".topicdock-installed").is_file())
        self._assert_real_locations_untouched()
        proc = run_install("--verify", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._assert_real_locations_untouched()

        proc = run_install("--client", "all", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client_dir in ("cursor", "grok"):
            rules = dest / client_dir / "rules"
            leftovers = sorted(p.name for p in rules.iterdir()) if rules.is_dir() else []
            self.assertEqual(leftovers, [], f"{client_dir} 规则未对称清理")
        self.assertFalse((dest / "topicdock").exists())
        self._assert_real_locations_untouched()

    def test_dest_ignores_host_env(self):
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "false"
        dest = self._dest()
        self.assertEqual(run_install("--client", "all", "--dest", str(dest)).returncode, 0)
        self.assertTrue((dest / "cursor" / "rules" / "topicdock.mdc").is_file())
        self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists(),
                         "--dest 下必须忽略宿主 GROK_CURSOR_RULES_ENABLED")
        self._assert_real_locations_untouched()

    def test_dest_config_toml_is_honored(self):
        dest = self._dest()
        (dest / "grok").mkdir(parents=True)
        (dest / "grok" / "config.toml").write_text(
            "[compat.cursor]\nrules = false\n", encoding="utf-8"
        )
        # 真实（隔离）HOME 的 config 不得影响 --dest
        real_cfg = self.home_dir / ".grok" / "config.toml"
        self.assertEqual(run_install("--client", "cursor,grok", "--dest", str(dest)).returncode, 0)
        grok_rule = dest / "grok" / "rules" / "topicdock.md"
        self.assertIn(SENTINEL_BEGIN, grok_rule.read_text(encoding="utf-8"))
        self.assertTrue((dest / "cursor" / "rules" / "topicdock.mdc").is_file())
        self.assertFalse(real_cfg.exists())
        self._assert_real_locations_untouched()

    def test_dest_selective_cursor_uninstall_materializes_grok(self):
        dest = self._dest()
        self.assertEqual(run_install("--client", "cursor,grok", "--dest", str(dest)).returncode, 0)
        grok_rule = dest / "grok" / "rules" / "topicdock.md"
        self.assertFalse(grok_rule.exists())
        proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((dest / "cursor" / "rules" / "topicdock.mdc").exists())
        text = grok_rule.read_text(encoding="utf-8")
        self.assertIn(str(dest / "topicdock" / "scripts" / "topicdock.py"), text)
        self.assertTrue((dest / "topicdock").is_dir(), "grok 仍装时共享技能树须保留")
        self.assertEqual(run_install("--client", "grok", "--dest", str(dest), "--uninstall").returncode, 0)
        self.assertFalse(grok_rule.exists())
        self._assert_real_locations_untouched()


# QS2 compat 解析矩阵：(config.toml 文本, Grok CLI 兼容加载被确信启用?)
# Grok CLI 2.0.15 默认 ~/.grok/config.toml（逐字；含跨行数组）
_GROK_DEFAULT_CONFIG = (
    '[cli]\n'
    'channel = "unified"\n'
    'installer = "internal"\n'
    '\n'
    '[cli.channels.unified]\n'
    'binary = "agent-host"\n'
    'sources = [\n'
    '    { url = "https://x.ai/cli/unified", auth = "anonymous" },\n'
    '    { url = "https://storage.googleapis.com/grok-build-public-artifacts/cli/unified", auth = "anonymous" },\n'
    ']\n'
)
_GROK_DEFAULT_CONFIG_COMMENTED = _GROK_DEFAULT_CONFIG.replace(
    "sources = [\n",
    "sources = [  # 源列表\n    # 自带注释行\n",
).replace('auth = "anonymous" },\n    {', 'auth = "anonymous" }, # 行尾注释\n    {')

_COMPAT_MATRIX = (
    ("", True),
    ("# only a comment\n\n", True),
    ("[other]\nkey = 'v'\n", True),
    ("[compat.cursor]\nrules = true\n", True),
    ("[compat.cursor]\nrules = false\n", False),
    ("[compat]\ncursor.rules = false\n", False),
    ("[compat]\ncursor.rules = true\n", True),
    ("compat.cursor.rules = false # trailing\n", False),
    ("compat.cursor.rules = true\n", True),
    ("[ compat . cursor ]  # spaced header\n  rules = false\n", False),
    ('"compat".\'cursor\'.rules = false\n', False),
    ("[compat.cursor]\r\nrules = false\r\n", False),
    ("[compat.cursor]\nother = 1\n", True),
    ("[compat]\nunrelated = 'x'\n", True),
    ("[[mcp_servers]]\nname = 'a'\nargs = ['x', \"y\"]\n[compat.cursor]\nrules = false\n", False),
    ("[[mcp_servers]]\nname = 'a'\n[[mcp_servers]]\nname = 'b'\n", True),
    ("[ui]\ntheme = { name = 'dark' }\nwhen = 2024-01-02T03:04:05Z\nn = 1_000\n", True),
    # 基本字符串转义须解码：与字面字符串不同的键共存合法，解码后相同的键即重复
    ("\"a\\tb\" = 1\n'a\\tb' = 2\n", True),
    ("\"compat\".\"cursor\".\"rul\\u0065s\" = false\n", False),
    ("[\"comp\\u0061t\".cursor]\nrules = true\n", True),
    ("\"a\\\"b\" = 1\n'a\"b' = 2\n", False),
    ("[\"a\\\\b\"]\nx = 1\n['a\\b']\ny = 2\n", False),
    ("t = { \"a\\\\b\" = 1, 'a\\b' = 2 }\n", False),
    ("[compat.cursor]\nrules = true\n\"rul\\u0065s\" = true\n", False),
    ("[compat.cursor]\nrules = true\n[\"compat\".\"cur\\u0073or\"]\n", False),
    # 内联表 / 多行值 / 非布尔 / 结构冲突 / 非法 TOML → fail-safe False
    ("[compat]\ncursor = { rules = true }\n", False),
    ("compat = { cursor = { rules = true } }\n", False),
    ("compat.cursor = { rules = true }\n", False),
    ("[compat.cursor]\nrules = \"true\"\n", False),
    ("[compat.cursor]\nrules = 1\n", False),
    ("[compat.cursor.rules]\nx = 1\n", False),
    ("[[compat]]\n", False),
    ("[[compat.cursor]]\nrules = true\n", False),
    ("[compat]\ncursor = 1\n", False),
    ("compat = true\n", False),
    ("[compat.cursor]\nrules = true\nrules = true\n", False),
    ("[compat.cursor]\nrules = true\n[compat.cursor]\n", False),
    ("compat.cursor.rules = true\n[compat]\n", False),
    ("[other]\nlist = [\n  1,\n]\n", True),
    # 跨行数组（Grok CLI 2.0.15 默认配置）放行；仍 fail-safe 的畸形/内联表组合
    (_GROK_DEFAULT_CONFIG, True),
    (_GROK_DEFAULT_CONFIG_COMMENTED, True),
    (_GROK_DEFAULT_CONFIG + "\n[compat.cursor]\nrules = false\n", False),
    (_GROK_DEFAULT_CONFIG + "\n[compat.cursor]\nrules = true\n", True),
    (_GROK_DEFAULT_CONFIG_COMMENTED + "\n[compat.cursor]\nrules = false\n", False),
    ("[other]\nlist = [\n  1,\n", False),
    ("[other]\nlist = [\n  'a,\n]\n", False),
    ("[other]\nlist = [\n  1,\n]]\n", False),
    ("[other]\nlist = [\n  1\n  2\n]\n", False),
    ("[other]\nlist = [\n,\n]\n", False),
    ("[other]\nlist = [\n  1,\r  2,\n]\n", False),
    ('[other]\nlist = [\n  """x""",\n]\n', False),
    ("[compat]\ncursor = [\n {rules = true},\n]\n", False),
    ("[x]\ns = [\n  {u = 1},\n]\n[compat]\ncursor = { rules = true }\n", False),
    ("s = [\n 1,\n]\ncompat = { cursor = { rules = true } }\n", False),
    ('s = [\n 1,\n]\n"compat" = { cursor = { rules = true } }\n', False),
    ("[other]\ndoc = '''\nmulti\n'''\n", False),
    ('[other]\ndoc = """x"""\n', False),
    ("[compat.cursor\nrules = = true\n", False),
    ("[other]\nfoo = bare\n", False),
    ("[other]\nbad = \"\\q\"\n", False),
    ("[other]\nday = 2023-02-30\n", False),
    ("\ufeffcompat.cursor.rules = true\n", False),
    ("a = 1 # \x01\n", False),
    ("[compat.cursor]rules = true\n", False),
)


class TestGlobalRuleSharingPolicy(TopicDockTestCase):
    """C3：compat 判定（环境变量 > config.toml > 默认）与子集/tomllib 解析一致性。"""

    def setUp(self) -> None:
        super().setUp()
        import types
        from unittest import mock

        from adapters import ADAPTER_REGISTRY
        from adapters.base import GlobalRuleSharingPolicy

        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GROK_CURSOR_RULES_ENABLED", None)
        self.policy = GlobalRuleSharingPolicy
        self.ctx = types.SimpleNamespace(dest=None, notes=[], registry=ADAPTER_REGISTRY)
        self.config = self.home_dir / ".grok" / "config.toml"

    def _write_config(self, text: str) -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(text, encoding="utf-8")

    def test_matrix_via_default_parser(self):
        for text, expected in _COMPAT_MATRIX:
            self.assertEqual(self.policy.compat_rules_from_text(text), expected, repr(text))

    def test_matrix_via_forced_subset_parser(self):
        for text, expected in _COMPAT_MATRIX:
            self.assertEqual(
                self.policy.compat_rules_from_text(text, parse=self.policy.parse_with_subset),
                expected, repr(text),
            )

    def test_subset_parser_direct_without_prescan(self):
        for text, expected in (
            ("[compat.cursor]\nrules = false\n", False),
            ("[compat]\ncursor.rules = false\n", False),
            ("compat.cursor.rules = true\n", True),
            ("[compat]\ncursor = { rules = true }\n", False),
            ("[other]\nlist = [\n  1,\n]\n", True),
            ("[other]\ndoc = '''x'''\n", False),
            ("[compat.cursor]\nrules = maybe\n", False),
            ("[x]\n[[y]]\n# c\n\n[compat.cursor]\nrules = true\n", True),
            (_GROK_DEFAULT_CONFIG, True),
            (_GROK_DEFAULT_CONFIG_COMMENTED, True),
            (_GROK_DEFAULT_CONFIG + "\n[compat.cursor]\nrules = false\n", False),
            (_GROK_DEFAULT_CONFIG + "\n[compat.cursor]\nrules = true\n", True),
            ("[other]\nlist = [\n  1\n  2\n]\n", False),
            ("[other]\nlist = [\n,\n]\n", False),
            ("[other]\nlist = [,]\n", False),
            ("[other]\nlist = [1,,2]\n", False),
            ("[other]\nlist = [\n  1,\r  2,\n]\n", False),
            ("[other]\nlist = [\n  1,\n", False),
            ("[other]\nt = { a = [\n 1,\n], b = 2 }\n", True),
            ("[other]\nt = {\n a = 1 }\n", False),
        ):
            self.assertEqual(self.policy.parse_with_subset(text), expected, repr(text))

    @unittest.skipIf(sys.version_info < (3, 11), "tomllib 需要 Python ≥ 3.11")
    def test_tomllib_and_subset_parity(self):
        import random
        import tomllib

        from adapters.base import TomlSubsetError, _TomlSubsetParser

        rng = random.Random(20261211)
        atoms = ("[compat]", "[compat.cursor]", "[[x]]", "[x]", "rules = true",
                 "rules = false", "cursor.rules = false", "compat.cursor.rules = true",
                 "a = 1", "a.b = 'x'", "# c", "", "b = [1, 2]", "c = {d = 1}",
                 "rules = 1", "e = 2023-01-01", "cursor = {rules = true}",
                 "s = [\n  {u = 'x'},\n  # c\n  {u = 'y'},\n]", "t = [\n1,\n]",
                 "t = [ # c\n1, # d\n2\n]", "t = [\n1\n2\n]", "t = [\n,\n]",
                 "t = {a = [\n1,\n], b = 2}", "t = [\n1,", "t = [1,\n  ]")
        inputs = [text for text, _expected in _COMPAT_MATRIX]
        for _ in range(1500):
            lines = [rng.choice(atoms) for _ in range(rng.randint(1, 6))]
            inputs.append("\n".join(lines) + rng.choice(("", "\n")))
        for text in inputs:
            subset = self.policy.compat_rules_from_text(text, parse=self.policy.parse_with_subset)
            native = self.policy.compat_rules_from_text(text, parse=self.policy.parse_with_tomllib)
            self.assertEqual(subset, native, repr(text))
            try:
                _TomlSubsetParser(text).parse()
            except TomlSubsetError:
                continue
            tomllib.loads(text)  # 子集解析器接受的输入 tomllib 必须同样接受

    def test_missing_config_defaults_to_enabled(self):
        self.assertTrue(self.policy.grok_compat_cursor_rules_enabled(self.ctx))

    def test_config_file_drives_decision(self):
        self._write_config("[compat.cursor]\nrules = false\n")
        self.assertFalse(self.policy.grok_compat_cursor_rules_enabled(self.ctx))
        self._write_config("[compat.cursor]\nrules = true\n")
        self.assertTrue(self.policy.grok_compat_cursor_rules_enabled(self.ctx))

    def test_unreadable_or_non_utf8_config_fails_safe(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(b"compat.cursor.rules = true # \xff\n")
        self.assertFalse(self.policy.grok_compat_cursor_rules_enabled(self.ctx))
        self.config.unlink()
        self.config.mkdir()
        self.assertFalse(self.policy.grok_compat_cursor_rules_enabled(self.ctx))

    def test_env_decision_is_final(self):
        self._write_config("[compat.cursor]\nrules = false\n")
        for raw, expected in (("true", True), ("1", True), (" YES ", True),
                              ("false", False), ("0", False), ("no", False),
                              ("maybe", False), (" ", False)):
            os.environ["GROK_CURSOR_RULES_ENABLED"] = raw
            self.assertEqual(
                self.policy.grok_compat_cursor_rules_enabled(self.ctx), expected, repr(raw)
            )
        os.environ["GROK_CURSOR_RULES_ENABLED"] = ""
        self.assertFalse(self.policy.grok_compat_cursor_rules_enabled(self.ctx),
                         "空环境变量视为未设置，回落到 config.toml")
        self.config.unlink()
        self.assertTrue(self.policy.grok_compat_cursor_rules_enabled(self.ctx))

    def test_dest_ignores_env_and_reads_dest_config(self):
        self.ctx.dest = self.tmp_root / "policy-dest"
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "false"
        self._write_config("[compat.cursor]\nrules = false\n")
        self.assertTrue(self.policy.grok_compat_cursor_rules_enabled(self.ctx))
        dest_cfg = self.ctx.dest / "grok" / "config.toml"
        dest_cfg.parent.mkdir(parents=True)
        dest_cfg.write_text("[compat.cursor]\nrules = false\n", encoding="utf-8")
        self.assertFalse(self.policy.grok_compat_cursor_rules_enabled(self.ctx))

    def test_should_suppress_requires_sentinel_in_cursor_rule(self):
        cursor_rule = self.home_dir / ".cursor" / "rules" / "topicdock.mdc"
        self.assertFalse(self.policy.should_suppress_grok_rule(self.ctx))
        cursor_rule.parent.mkdir(parents=True)
        cursor_rule.write_text("foreign rule\n", encoding="utf-8")
        self.assertFalse(self.policy.should_suppress_grok_rule(self.ctx))
        cursor_rule.write_bytes(b"\xff" + SENTINEL_BEGIN.encode())
        self.assertFalse(self.policy.should_suppress_grok_rule(self.ctx))
        cursor_rule.write_text(f"{SENTINEL_BEGIN}\nx\n{SENTINEL_END}\n", encoding="utf-8")
        self.assertTrue(self.policy.should_suppress_grok_rule(self.ctx))
        os.environ["GROK_CURSOR_RULES_ENABLED"] = "no"
        self.assertFalse(self.policy.should_suppress_grok_rule(self.ctx))


class TestGrokDefaultConfigDedup(InstallLayoutTestCase):
    """Grok CLI 2.0.15 默认配置（含跨行数组）不得使 cursor↔grok 去重 fail-safe 失效。"""

    def _write_grok_config(self, text: str) -> None:
        config = self.home_dir / ".grok" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(text, encoding="utf-8")

    def test_default_config_keeps_dedup(self):
        self._write_grok_config(_GROK_DEFAULT_CONFIG)
        proc = run_install("--client", "cursor,grok")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self._cursor_rule().exists())
        self.assertFalse(self._grok_rule().exists())

    def test_default_config_with_cursor_rules_disabled_materializes_grok_rule(self):
        self._write_grok_config(_GROK_DEFAULT_CONFIG + "\n[compat.cursor]\nrules = false\n")
        proc = run_install("--client", "cursor,grok")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self._cursor_rule().exists())
        self.assertTrue(self._grok_rule().exists())


class TestVerifyGlobalRules(InstallLayoutTestCase):
    """M4：`--verify` 在 doctor 之外检查 cursor/grok 全局规则文件（F4）。"""

    def _foreign(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# my own rule\n", encoding="utf-8")

    def _verify(self, *extra: str) -> subprocess.CompletedProcess:
        return run_install("--verify", *extra)

    def test_cursor_install_verifies_ok(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = self._verify()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_cursor_foreign_rule_fails_verify(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self._foreign(self._cursor_rule())
        proc = self._verify()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("cursor:", proc.stderr)
        self.assertIn(str(self._cursor_rule()), proc.stderr)

    def test_cursor_missing_rule_fails_verify(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self._cursor_rule().unlink()
        proc = self._verify()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("cursor:", proc.stderr)

    def test_deduplicated_grok_passes(self):
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        self.assertFalse(self._grok_rule().exists())
        proc = self._verify()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_grok_foreign_rule_fails_verify(self):
        self._foreign(self._grok_rule())
        proc = run_install("--client", "grok")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._grok_rule().read_text(encoding="utf-8"), "# my own rule\n")
        proc = self._verify()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("grok:", proc.stderr)

    def test_grok_config_disabled_after_install_fails_verify(self):
        self.assertEqual(run_install("--client", "cursor,grok").returncode, 0)
        config = self.home_dir / ".grok" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[compat.cursor]\nrules = false\n", encoding="utf-8")
        proc = self._verify()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("grok:", proc.stderr)

    def test_dest_verify_isolated_and_detects_foreign(self):
        dest = self.tmp_root / "verify dest"
        self.assertEqual(run_install("--client", "all", "--dest", str(dest)).returncode, 0)
        proc = self._verify("--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse((self.home_dir / ".cursor" / "rules").exists())
        self.assertFalse((self.home_dir / ".grok").exists())
        self._foreign(dest / "cursor" / "rules" / "topicdock.mdc")
        proc = self._verify("--dest", str(dest))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("cursor:", proc.stderr)
        self.assertFalse((self.home_dir / ".cursor" / "rules").exists())

    def test_project_rule_client_unaffected(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        proc = self._verify()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
