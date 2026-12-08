"""M8/M5 安装测试 —— tests.test_install：六 client 各自独立技能目录（cursor 全局
~/.cursor/skills、codex 项目级 <cwd>/.agents/skills、trae/trae-cn 全局根）、哨兵块
幂等、按记忆文件定义的 uninstall 归属（AGENTS.md 跨 client 探测 / CLAUDE.md 仅
claude / trae_rules 共享规则探测）、引擎执行位、全局库自动初始化、td 链接、自动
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
            )
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT"):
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
        }[client]

    def _memory_file(self, client: str) -> Path:
        return self.workspace_dir / ("CLAUDE.md" if client == "claude" else "AGENTS.md")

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
        self._assert_block("cursor")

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

    def test_install_all_targets_all_six(self):
        proc = run_install("--client", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client in ("claude", "opencode", "cursor", "codex", "trae", "trae-cn"):
            self._assert_skill_layout(client)
        for client in ("claude", "opencode", "cursor", "codex"):
            self._assert_block(client)
        # 6 个独立技能目录：trae/trae-cn 全局根，codex 项目级 <cwd>/.agents/skills
        skill_roots = {
            self._skill_root(client)
            for client in ("claude", "opencode", "cursor", "codex", "trae", "trae-cn")
        }
        self.assertEqual(len(skill_roots), 6, "六客户端技能目录必须彼此独立")
        for client in ("claude", "opencode", "cursor", "codex", "trae", "trae-cn"):
            self.assertTrue(self._skill_root(client).is_dir())
        # 4 个命令模板（claude/opencode/trae/trae-cn），codex 无，cursor 已下线
        for client in ("claude", "opencode", "trae", "trae-cn"):
            self.assertTrue(self._command_path(client).is_file())
        self.assertFalse(self._command_path("cursor").exists())
        self.assertFalse((self.workspace_dir / ".codex").exists())
        self.assertFalse((self.home_dir / ".codex").exists())
        # opencode/cursor/codex 共注后 <cwd>/AGENTS.md 恰有一个哨兵块
        agents_text = (self.workspace_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(agents_text.count(SENTINEL_BEGIN), 1)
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
        """三客户端顺序安装共注同一 <cwd>/AGENTS.md：哨兵块恰为一个。"""
        for client in ("opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        text = (self.workspace_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(text.count(SENTINEL_BEGIN), 1)
        self.assertEqual(text.count(SENTINEL_END), 1)

    def test_block_content_update_replaces_in_place(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        memory = self._memory_file("cursor")
        text = memory.read_text(encoding="utf-8")
        # 模拟旧版本块内容：人为改写块内调用提示后再装，块内容被替换回标准形态
        corrupted = text.replace("scripts/topicdock.py", "stale/old-engine.py")
        memory.write_text(corrupted, encoding="utf-8")
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        updated = memory.read_text(encoding="utf-8")
        self.assertEqual(updated.count(SENTINEL_BEGIN), 1)
        self.assertNotIn("stale/old-engine.py", updated)
        self.assertIn("- **TopicDock Read (Mount)**", updated)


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
            text = self._memory_file(client).read_text(encoding="utf-8")
            self.assertNotIn(SENTINEL_BEGIN, text)
            self.assertNotIn(SENTINEL_END, text)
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
        """卸 codex：删自己的 <cwd>/.agents/skills 技能目录；cursor 全局技能目录保留
        （命令模板已下线不再生成）；AGENTS.md 因 cursor 仍装而保留块并提示。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        proc = run_install("--client", "codex", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("codex").exists())
        self.assertTrue(self._skill_root("cursor").is_dir(), "codex 卸载不得移除 cursor 技能目录")
        self.assertFalse(self._command_path("cursor").exists(), "cursor 命令模板已下线，安装不再生成")
        text = self._memory_file("codex").read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text, "cursor 仍装时 AGENTS.md 守则块应保留")
        self.assertIn("保留", proc.stdout)
        self.assertIn("cursor", proc.stdout)

    def test_uninstall_cursor_removes_own_products_and_command(self):
        """卸 cursor：删自己的 ~/.cursor/skills 与预置的哨兵遗留命令文件（静默清理）；
        codex 仍在，AGENTS.md 守则块保留并提示。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertEqual(run_install("--client", "codex").returncode, 0)
        legacy = self._command_path("cursor")
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(f"{COMMAND_SENTINEL}\n# 遗留命令模板\n", encoding="utf-8")
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("cursor").exists())
        self.assertFalse(legacy.exists(), "cursor 卸载应清理预置的哨兵遗留命令文件")
        self.assertTrue(self._skill_root("codex").is_dir(), "cursor 卸载不得移除 codex 技能目录")
        text = self._memory_file("cursor").read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text, "codex 仍装时 AGENTS.md 守则块应保留")
        self.assertIn("保留", proc.stdout)
        self.assertIn("codex", proc.stdout)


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

    def test_opencode_uninstall_keeps_block_while_cursor_installed(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--client", "opencode", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._skill_root("opencode").exists())
        self.assertTrue(self._skill_root("cursor").is_dir())
        text = self._memory_file("opencode").read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text, "仍有客户端安装时 AGENTS.md 块应保留")
        self.assertIn("保留", proc.stdout)
        self.assertIn("cursor", proc.stdout)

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
        redirected = dest / "rules" / "AGENTS.md"
        self.assertTrue(redirected.is_file(), "--dest 模式守则应落在 <dest>/rules/")
        self.assertIn(SENTINEL_BEGIN, redirected.read_text(encoding="utf-8"))
        self.assertFalse((self.workspace_dir / "AGENTS.md").exists(),
                         "--dest 模式不得写真实 cwd 守则文件")
        # 预置另一客户端全局技能目录：--dest 探测只看 dest 标记，不应保留规则
        other = self.home_dir / ".config" / "opencode" / "skills" / "topicdock"
        other.mkdir(parents=True)
        proc = run_install("--client", "cursor", "--dest", str(dest), "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(other.is_dir())
        text = redirected.read_text(encoding="utf-8") if redirected.is_file() else ""
        self.assertNotIn(SENTINEL_BEGIN, text, "--dest 卸载应移除重定向守则块")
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

    def test_cursor_uninstall_treats_legacy_dir_as_codex(self):
        legacy = self._seed_legacy_dir()
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(legacy.is_dir(), "旧版产物不得被自动删除")
        self.assertIn(
            SENTINEL_BEGIN, self._memory_file("cursor").read_text(encoding="utf-8"),
            "探测到 <cwd>/.agents/skills/topicdock 时应按 codex 仍装保留守则块",
        )
        self.assertIn("保留", proc.stdout)
        self.assertIn("codex", proc.stdout)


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
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR")
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT"):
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
        技能目录已删、守则块被移除（cursor 为唯一守则注入方时），且再次卸载同样
        退出码 0（重跑收敛钉）。"""
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        path = self._legacy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = b"\xff\xfe\x00binary-not-utf8"
        path.write_bytes(raw)
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_bytes(), raw, "卸载不得动不可读（非 UTF-8）文件")
        self.assertFalse(self._skill_root("cursor").exists(), "cursor 技能目录应被删除")
        self.assertNotIn(
            SENTINEL_BEGIN, self._memory_file("cursor").read_text(encoding="utf-8"),
            "cursor 为唯一 AGENTS.md 守则注入方时，卸载应移除守则块",
        )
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

    def test_registry_has_six_entries_and_groups(self):
        import adapters

        self.assertEqual(
            list(adapters.ADAPTER_REGISTRY),
            ["claude", "opencode", "cursor", "codex", "trae", "trae-cn"],
        )
        expected = {
            "claude": None,
            "opencode": "agents_md",
            "cursor": "agents_md",
            "codex": "agents_md",
            "trae": "trae_rules",
            "trae-cn": "trae_rules",
        }
        for name, group in expected.items():
            self.assertEqual(adapters.ADAPTER_REGISTRY[name].shared_rule_group, group)

    def test_install_script_imports_adapters_via_sys_path(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_contract_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn(str(_REPO_ROOT), sys.path)
        self.assertEqual(
            list(mod.ADAPTER_REGISTRY),
            ["claude", "opencode", "cursor", "codex", "trae", "trae-cn"],
        )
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


class TestSixAdapterInstallUninstall(InstallLayoutTestCase):
    def test_each_adapter_install_uninstall_symmetric(self):
        for client in ("claude", "opencode", "cursor", "codex", "trae", "trae-cn"):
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
            proc = run_install("--client", client, "--uninstall")
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            self.assertFalse(root.exists(), f"{client} 技能目录应被删除")
            if client in ("trae", "trae-cn"):
                self.assertFalse(self._hooks_path(client).exists(), f"{client} hooks.json 应被清理")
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
        for client in ("opencode", "cursor"):
            self.assertEqual(run_install("--client", client).returncode, 0)
        agents = self.workspace_dir / "AGENTS.md"
        self.assertIn(
            str(self._skill_root("cursor") / "scripts" / "topicdock.py"),
            agents.read_text(encoding="utf-8"),
        )
        proc = run_install("--client", "cursor", "--uninstall")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = agents.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, text)
        self.assertIn(
            str(self._skill_root("opencode") / "scripts" / "topicdock.py"), text,
            "agents_md 共享守则必须改指向存活同伴 opencode 的引擎",
        )
        self.assertNotIn(
            str(self._skill_root("cursor") / "scripts" / "topicdock.py"), text,
        )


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
        self.assertEqual(
            proc.stdout.split(),
            ["claude", "opencode", "cursor", "codex", "trae", "trae-cn"],
        )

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
        for path in (claude_rule, agents_rule, trae_rule):
            self.assertTrue(path.is_file(), f"重定向规则缺失: {path}")
            self.assertIn(SENTINEL_BEGIN, path.read_text(encoding="utf-8"))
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

        # agents_md 依次减员：中间成员卸载后守则保留，最后一人移除块
        for client in ("opencode", "cursor"):
            self.assertEqual(run_install("--client", client, "--dest", str(dest), "--uninstall").returncode, 0)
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
        for absent in ("claude", "opencode", "codex", "trae-cn"):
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
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR")
        }
        for key in ("OPENCODE_SESSION_ID", "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT"):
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
        self.assertEqual(
            proc.stdout.split(),
            ["claude", "opencode", "cursor", "codex", "trae", "trae-cn"],
        )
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


if __name__ == "__main__":
    unittest.main()
