"""M8/M5 安装测试 —— tests.test_install：七 client 各自独立技能目录（cursor 全局
~/.cursor/skills、grok 全局 ~/.grok/skills、codex 项目级 <cwd>/.agents/skills、
trae/trae-cn 全局根）、哨兵块幂等、按记忆文件定义的 uninstall 归属（AGENTS.md 由
opencode/codex 跨 client 探测 / CLAUDE.md 仅 claude / trae_rules 共享规则探测 /
cursor、grok 用户级全局规则文件 + cursor↔grok 去重）、引擎执行位、全局库自动初始化、topicdock 链接、自动
build、/topicdock 命令模板（claude/opencode/trae/trae-cn；cursor 已下线，含哨兵的
遗留文件在安装/卸载时自动清理，codex 无）、TRAE hooks.json 幂等合并、
managed-hooks.json 清单与注册表驱动的多客户端 flag、OpenCode V2 薄插件
（plugins/topicdock/：index.js + package.json + plugin-config.json）。"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import topicdock

from tests.td.util import TopicDockTestCase, make_store, run_cli_json

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_INSTALL = _REPO_ROOT / "scripts" / "install.py"
_INSTALL_SH = _REPO_ROOT / "scripts" / "install.sh"
_SKILL_MD = _REPO_ROOT / "tools" / "topicdock" / "SKILL.md"
_TEMPLATE = _REPO_ROOT / "tools" / "topicdock" / "templates" / "topicdock-command.md"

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

KD_SENTINEL_BEGIN = "<!-- knowledgedock:begin -->"
KD_SENTINEL_END = "<!-- knowledgedock:end -->"
KD_COMMAND_SENTINEL = "<!-- knowledgedock:command-managed -->"
KD_RULE_MANAGED_SENTINEL = "<!-- knowledgedock:rule-managed -->"
KD_SKILL_DIR_FILES = (
    "SKILL.md",
    "references/kd-cli-contract.md",
    "references/legacy-topicdock-format.md",
    "scripts/knowledgedock.py",
)

ED_SENTINEL_BEGIN = "<!-- experiencedock:begin -->"
ED_SENTINEL_END = "<!-- experiencedock:end -->"
ED_COMMAND_SENTINEL = "<!-- experiencedock:command-managed -->"
ED_RULE_MANAGED_SENTINEL = "<!-- experiencedock:rule-managed -->"
ED_PLUGIN_SENTINEL = "// experiencedock:plugin-managed"
ED_MAP_SENTINEL = "<!-- experiencedock:map-managed -->"
ED_SKILL_DIR_FILES = (
    "SKILL.md",
    "references/ed-cli-contract.md",
    "scripts/experiencedock.py",
    "scripts/experiencedock_hook.py",
)
ED_TEMPLATE = (
    _REPO_ROOT / "tools" / "experiencedock" / "templates" / "experiencedock-command.md"
)
ED_MAP_REGISTRY = "experiencedock-managed-maps.json"
ED_HOOKS_MANIFEST = "experiencedock-managed-hooks.json"
# D2：`ed` 短名在本机与 /bin/ed 冲突被拒——ed 资产全程使用全称 `experiencedock`。
# 模式钉死两类调用形态：`ed <子命令字母>`（词边界 + 空格）与裸别名 `` `ed` ``。
# 合法词（red/used/based 等字母前缀）与路径片段（ed-cli-contract.md、.ed/）不匹配。
ED_SHORT_NAME_INVOKE_RE = re.compile(r"(?<![a-z0-9-])ed (?=[a-z])")
ED_SHORT_NAME_ALIAS_RE = re.compile(r"`ed`")
ED_REFERENCE_BASENAME = "ed-cli-contract.md"


def _snapshot_tree(root: Path, dest: Path | None = None) -> dict:
    """递归捕获目录内全部普通文件字节与符号链接目标（可归一化 dest 路径）。"""
    if root is None or not root.exists() or not root.is_dir():
        return {}
    dest_bytes = str(dest).encode() if dest is not None else None
    snapshot = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            target = os.readlink(path)
            if dest is not None:
                target = target.replace(str(dest), "<DEST>")
            snapshot[rel] = ("symlink", target)
        elif path.is_file():
            data = path.read_bytes()
            if dest_bytes is not None:
                data = data.replace(dest_bytes, b"<DEST>")
            snapshot[rel] = ("file", data)
    return snapshot


def _extract_block(text: str, begin: str, end: str):
    start = text.find(begin)
    if start == -1:
        return None
    stop = text.find(end, start)
    if stop == -1:
        return None
    return text[start:stop + len(end)]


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
                "CURSOR_AGENT",
                "CURSOR_CONVERSATION_ID",
                "TOPICDOCK_SESSION_ID",
                "TOPICDOCK_CLIENT",
                "XDG_STATE_HOME",
                "TOPICDOCK_WATERMARK_DIR",
                "TOPICDOCK_STOP_GUARD_DIR",
                "GROK_CURSOR_RULES_ENABLED",
            )
        }
        for key in ("OPENCODE_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID",
                    "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.stop_guard_home = self.tmp_root / "stop-guards"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        self.stop_guard_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        os.environ["TOPICDOCK_STOP_GUARD_DIR"] = str(self.stop_guard_home)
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
        self.assertIn("topicdock exit codes: 0=OK", text)
        self.assertIn("- **Invoke**: `python3", text)
        self.assertIn("- **Exit codes**: topicdock exit codes:", text)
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
                set(hooks["hooks"]),
                {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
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
        self.assertTrue((self.home_dir / ".local" / "bin" / "topicdock").is_symlink())
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertEqual(run_install("--client", client, "--uninstall").returncode, 0)
        for client in ("claude", "opencode", "cursor", "codex"):
            self.assertFalse(self._skill_root(client).exists())
        for client in ("claude", "opencode", "codex"):
            text = self._memory_file(client).read_text(encoding="utf-8")
            self.assertNotIn(SENTINEL_BEGIN, text)
            self.assertNotIn(SENTINEL_END, text)
        self.assertFalse(self._cursor_rule().exists(), "未改动的 cursor 规则文件卸载后应删除")
        self.assertFalse((self.home_dir / ".local" / "bin" / "topicdock").exists())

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
        link = self.home_dir / ".local" / "bin" / "topicdock"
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
        self.assertIn("alias topicdock=", proc.stdout)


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

    def test_fresh_clone_check_fails_and_install_rebuilds_both_artifacts(self):
        """AC4：fresh clone（缺少 gitignored 钩子产物）→ build --check exit 1；
        install 自动重建双产物（引擎 + 钩子）并 exit 0。"""
        engine = _REPO_ROOT / "scripts" / "topicdock.py"
        hook = _REPO_ROOT / "scripts" / "topicdock_hook.py"
        build_script = _REPO_ROOT / "scripts" / "build.py"
        if not hook.is_file():
            subprocess.run(
                [sys.executable, str(build_script), "--tool", "topicdock"],
                check=True, capture_output=True,
            )
        backup = hook.read_bytes()

        def _restore():
            if not hook.is_file():
                hook.write_bytes(backup)
            if not engine.is_file():
                subprocess.run(
                    [sys.executable, str(build_script), "--tool", "topicdock"],
                    check=True, capture_output=True,
                )

        self.addCleanup(_restore)

        hook.unlink()
        self.assertFalse(hook.is_file())
        check = subprocess.run(
            [sys.executable, str(build_script), "--tool", "all", "--check"],
            capture_output=True, text=True,
        )
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)

        dest = self.tmp_root / "ac4-dual-build"
        proc = run_install(
            "--tool", "topicdock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(engine.is_file(), "install 应重建引擎产物")
        self.assertTrue(hook.is_file(), "install 应重建独立钩子产物")
        self.assertGreater(hook.stat().st_size, 0)
        self.assertTrue(
            (dest / "topicdock" / "scripts" / "topicdock_hook.py").is_file()
        )

    def test_missing_non_built_ed_hook_names_hook_file(self):
        """非构建管理的钩子（experiencedock 受管源码）缺失时，错误直接点名
        钩子文件，绝不误报为引擎构建失败。"""
        import dataclasses
        import importlib.util

        from adapters.product import PRODUCT_SPECS

        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_ac4_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        missing_hook = self.tmp_root / "scripts" / "experiencedock_hook.py"
        broken = dataclasses.replace(
            PRODUCT_SPECS["experiencedock"],
            engine_path=_REPO_ROOT / "scripts" / "experiencedock.py",
            hook_script_source=missing_hook,
        )
        with self.assertRaises(SystemExit) as ctx:
            mod._ensure_engine(broken)
        message = str(ctx.exception)
        self.assertIn(str(missing_hook), message)
        self.assertNotIn("生成失败", message)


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
        self.assertIn("topicdock use", text)
        self.assertIn("序号 | 标题 | id | 更新时间", text)
        self.assertIn("删 <序号>", text)
        # 合并零提及
        self.assertNotIn("merge", text)
        self.assertNotIn("合并", text)

    def test_command_template_knowledge_subspace_stripped(self):
        """/topicdock 命令模板：知识子空间分支已随知识维剥离；仅保留主题挂载与无参引导。"""
        text = self.TEMPLATE_TEXT
        for needle in (
            "knowledge-subspace branches",
            "topicdock k list",
            "topicdock k use",
            "topicdock k view",
            "topicdock k match",
            "topicdock k delete",
            "`看 <序号>`",
            "`聊 <序号>`",
            "知识库共 N 篇常青教程",
            "go directly into the matching knowledge flow",
        ):
            self.assertNotIn(needle, text)
        # 主题分支仍在
        self.assertIn("`topicdock use <id|序号> --trace auto`", text)
        self.assertIn("Call `topicdock use` (without arguments)", text)
        self.assertIn("序号 | 标题 | id | 更新时间", text)
        self.assertIn("删 <序号>", text)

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
        corrupted = path.read_text(encoding="utf-8").replace("topicdock use", "stale/old-flow")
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
    """SKILL.md 知识维已剥离；3 行常驻守则锚点前缀逐字节保持且恰好各一处。"""

    def test_knowledge_dimension_stripped_and_anchors_intact(self):
        text = _SKILL_MD.read_text(encoding="utf-8")
        for needle in (
            "topicdock k",
            "bound_knowledge",
            "Knowledge dimension",
            "Knowledge-dimension",
            "14 top-level",
            "7 `topicdock k`",
            "Integral coherent reading iron rule",
            "Section-patch role provenance",
            "Term/Acronym (English full name",
            "⚓ TopicDock-K:",
        ):
            self.assertNotIn(needle, text)
        self.assertIn("13 top-level subcommands", text)
        # 常驻守则 3 行锚点恰好各一处（install.py:_wakeup_rules 的机械提取面）
        self.assertEqual(text.count("- **TopicDock Read (Mount)**:"), 1)
        self.assertEqual(text.count("- **TopicDock Trace (Lineage)**:"), 1)
        self.assertEqual(text.count("- **TopicDock Write (Distill)**:"), 1)
        rules = [
            line for line in text.splitlines()
            if line.startswith((
                "- **TopicDock Read (Mount)**:",
                "- **TopicDock Trace (Lineage)**:",
                "- **TopicDock Write (Distill)**:",
            ))
        ]
        self.assertEqual(len(rules), 3)
        joined = "\n".join(rules).lower()
        self.assertNotIn("knowledge", joined)
        self.assertNotIn("知识维", joined)

    def test_resident_rules_extract_three_lines_via_install_helper(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("topicdock_install_rules_under_test", _INSTALL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rules = mod._wakeup_rules()
        self.assertEqual(len(rules), 3)
        for prefix in (
            "- **TopicDock Read (Mount)**:",
            "- **TopicDock Trace (Lineage)**:",
            "- **TopicDock Write (Distill)**:",
        ):
            self.assertEqual(sum(1 for rule in rules if rule.startswith(prefix)), 1)
        block = mod._guideline_block(Path("/tmp/td/scripts/topicdock.py"))
        self.assertIn("13 top-level subcommands", block)
        self.assertNotIn("topicdock k", block)
        self.assertNotIn("14 top-level", block)


class TestEngineExecutable(InstallLayoutTestCase):
    def test_installed_engine_copy_is_executable(self):
        """技能目录内引擎副本必须保留执行位（否则 ~/.local/bin/td 会 permission denied）。"""
        proc = run_install("--client", "claude")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        engine = self._skill_root("claude") / "scripts" / "topicdock.py"
        self.assertTrue(os.access(engine, os.X_OK), f"{engine} 应保留执行位")


class TestGlobalStoreInit(InstallLayoutTestCase):
    """无 --dest 安装后自动 topicdock init --scope global；--dest 跳过；卸载不删库。"""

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
            for key in ("OPENCODE_SESSION_ID", "CURSOR_AGENT",
                        "CURSOR_CONVERSATION_ID", "TOPICDOCK_SESSION_ID",
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR",
                        "TOPICDOCK_STOP_GUARD_DIR",
                        "GROK_CURSOR_RULES_ENABLED")
        }
        for key in ("OPENCODE_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID",
                    "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.stop_guard_home = self.tmp_root / "stop-guards"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        self.stop_guard_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        os.environ["TOPICDOCK_STOP_GUARD_DIR"] = str(self.stop_guard_home)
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

    def test_standalone_import_with_dummy_tools_package_shadowed(self):
        """AC10：dummy `tools` 包在 sys.path 更靠前时 standalone import 仍成功
        （协议切片按精确文件路径加载，绝不 bare import `tools`）。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dummy_root = Path(tmp.name) / "dummy-shadow"
        tools_dir = dummy_root / "tools"
        tools_dir.mkdir(parents=True)
        (tools_dir / "__init__.py").write_text(
            "raise RuntimeError('dummy tools package must not be imported')\n",
            encoding="utf-8",
        )
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_ac10_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        saved_path = list(sys.path)
        if str(_REPO_ROOT) not in sys.path:
            sys.path.append(str(_REPO_ROOT))
        sys.path.insert(0, str(dummy_root))
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path[:] = saved_path
            sys.modules.pop("tools", None)
        self.assertEqual(list(mod.ADAPTER_REGISTRY), list(ALL_CLIENTS))
        self.assertEqual(
            tuple(mod._SESSION_ENV_SCRUB_KEYS),
            (
                "OPENCODE_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID",
                "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
            ),
        )

    def test_doctor_engine_env_scrub_clears_all_seven_keys(self):
        """AC10/C7：_doctor_engine 的隔离 env 清空全部 7 个会话/产品目录键。"""
        from types import SimpleNamespace
        from unittest import mock

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_scrub_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        scrub_keys = (
            "OPENCODE_SESSION_ID",
            "CURSOR_AGENT",
            "CURSOR_CONVERSATION_ID",
            "TOPICDOCK_SESSION_ID",
            "TOPICDOCK_CLIENT",
            "KNOWLEDGEDOCK_DIR",
            "EXPERIENCEDOCK_DIR",
        )
        seeded = {key: f"seed-{key.lower()}" for key in scrub_keys}
        captured_envs = []

        def fake_run(argv, **kwargs):
            captured_envs.append(dict(kwargs.get("env") or {}))
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        with mock.patch.dict(os.environ, seeded, clear=False):
            with mock.patch("subprocess.run", side_effect=fake_run) as patched:
                result = mod._doctor_engine(
                    Path(tmp.name) / "fake-engine.py", Path(tmp.name) / "dest"
                )
        self.assertEqual(result.returncode, 0)
        self.assertGreaterEqual(patched.call_count, 2)
        self.assertEqual(len(captured_envs), 2)
        for env in captured_envs:
            for key in scrub_keys:
                self.assertNotIn(key, env, f"{key} 必须从隔离 env 清除")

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
        self.assertTrue(cmd.startswith("{ "))
        self.assertTrue(cmd.endswith(" || true ; }"))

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

    @staticmethod
    def _group_managed_by(group, product: str) -> bool:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            return False
        marker = "--managed-by " + product
        return any(
            isinstance(item, dict)
            and isinstance(item.get("command"), str)
            and marker in item["command"]
            for item in group["hooks"]
        )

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
        # 外来组（含 matcher/timeout）+ 每产品各自的新组；旧扁平受管项已迁移移除
        self.assertGreaterEqual(len(session), 2)
        self.assertEqual(session[0], self._FOREIGN_SESSION)
        td_groups = [g for g in session if self._group_managed_by(g, "topicdock")]
        ed_groups = [g for g in session if self._group_managed_by(g, "experiencedock")]
        self.assertEqual(len(td_groups), 1)
        self.assertEqual(len(ed_groups), 1)
        self.assertEqual(len(session), len(td_groups) + len(ed_groups) + 1)
        managed = self._managed_commands(session)
        self.assertEqual(len(managed), 1)
        self.assertIn("session-start", managed[0])
        self.assertIn("--stdin", managed[0],
                      "已装 SessionStart 命令必须自带 session-id 来源 --stdin")
        self.assertIn(str(self._skill_root("trae") / "scripts" / "topicdock_hook.py"),
                      managed[0])
        self.assertTrue(managed[0].endswith(" || true ; }"))

        prompt = data["hooks"]["UserPromptSubmit"]
        self._assert_group_schema(prompt)
        prompt_td = [g for g in prompt if self._group_managed_by(g, "topicdock")]
        prompt_ed = [g for g in prompt if self._group_managed_by(g, "experiencedock")]
        # 精确分解：种子为空列表 → 只有 topicdock + ed 各一组，绝无外来/多余组
        self.assertEqual(len(prompt), len(prompt_td) + len(prompt_ed) + 0)
        self.assertEqual(len(prompt_td), 1)
        self.assertEqual(len(prompt_ed), 1)
        prompt_managed = self._managed_commands(prompt)
        self.assertEqual(len(prompt_managed), 1)
        self.assertIn("prompt-submit", prompt_managed[0])
        self.assertIn("--stdin", prompt_managed[0],
                      "已装 UserPromptSubmit 命令必须自带 session-id 来源 --stdin")
        self.assertEqual(data["hooks"]["OtherEvent"], [self._FOREIGN_OTHER])

        self.assertEqual(run_install("--client", "trae").returncode, 0)
        again = json.loads(path.read_text(encoding="utf-8"))
        self._assert_group_schema(again["hooks"]["SessionStart"])
        self.assertEqual(len(self._managed_commands(again["hooks"]["SessionStart"])), 1)
        again_prompt = again["hooks"]["UserPromptSubmit"]
        # 精确分解（幂等重装后同样只 topicdock + ed 各一组）
        again_prompt_td = [
            g for g in again_prompt if self._group_managed_by(g, "topicdock")
        ]
        again_prompt_ed = [
            g for g in again_prompt if self._group_managed_by(g, "experiencedock")
        ]
        self.assertEqual(
            len(again_prompt), len(again_prompt_td) + len(again_prompt_ed) + 0
        )
        self.assertEqual(len(again_prompt_td), 1)
        self.assertEqual(len(again_prompt_ed), 1)
        self.assertEqual(len(self._managed_commands(again_prompt)), 1)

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
            self.assertEqual(
                set(data["hooks"]),
                {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
            )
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
                self.assertTrue(command.endswith(" || true ; }"))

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
        self.assertTrue(managed[0].endswith(" || true ; }"))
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


# ---------- M5：停止守卫（stop-guard）安装矩阵 ----------

_TD_SETTINGS = "settings.json"


class TestStopGuardTraeHooks(InstallLayoutTestCase):
    """TRAE stop-guard 两事件（M5/B）：默认接线、opt-out 精准移除、ed 零停止事件。"""

    _assert_group_schema = TestTraeHooksJson._assert_group_schema
    _managed_commands = TestTraeHooksJson._managed_commands
    _inner_items = staticmethod(TestTraeHooksJson._inner_items)

    def _stop_events(self, client="trae"):
        return json.loads(
            self._hooks_path(client).read_text(encoding="utf-8")
        )["hooks"]

    def test_stop_guard_events_wired_by_default(self):
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        hooks = self._stop_events()
        self.assertEqual(
            set(hooks),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
        )
        post_groups = hooks["PostToolUse"]
        self._assert_group_schema(post_groups)
        self.assertEqual(len(post_groups), 1)
        self.assertEqual(post_groups[0]["matcher"], "Write|Edit|RunCommand")
        post_cmd = post_groups[0]["hooks"][0]["command"]
        self.assertIn("post-tool-use", post_cmd)
        self.assertIn("--client trae", post_cmd)
        self.assertIn("--stdin", post_cmd)
        stop_groups = hooks["Stop"]
        self._assert_group_schema(stop_groups)
        self.assertEqual(len(stop_groups), 1)
        self.assertNotIn("matcher", stop_groups[0])
        self.assertEqual(stop_groups[0]["loop_limit"], 2,
                         "loop_limit 属于 hook 组层级（TRAE 官方文档形态）")
        stop_item = stop_groups[0]["hooks"][0]
        self.assertNotIn("loop_limit", stop_item, "hook item 不携带 loop_limit")
        self.assertIn("stop-check", stop_item["command"])
        self.assertIn("--client trae", stop_item["command"])

    def test_no_stop_guard_removes_exactly_the_two_managed_events(self):
        path = self._hooks_path("trae")
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        # 预置外来 PostToolUse/Stop 组与其他键：opt-out 只准移除受管项
        data = json.loads(path.read_text(encoding="utf-8"))
        foreign_post = {"matcher": "*", "hooks": [
            {"type": "command", "command": "echo foreign-post"}]}
        foreign_stop = {"hooks": [
            {"type": "command", "command": "echo foreign-stop"}]}
        data["hooks"]["PostToolUse"].append(foreign_post)
        data["hooks"]["Stop"].append(foreign_stop)
        data["extra"] = True
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")

        self.assertEqual(
            run_install("--client", "trae", "--no-stop-guard").returncode, 0)
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(after["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
            "SessionStart/UserPromptSubmit 必须保留；外来组所在事件键不剪除",
        )
        self.assertEqual(after["hooks"]["PostToolUse"], [foreign_post])
        self.assertEqual(after["hooks"]["Stop"], [foreign_stop])
        self.assertTrue(after["extra"])
        self.assertEqual(len(self._managed_commands(after["hooks"]["SessionStart"])), 1)
        self.assertEqual(
            len(self._managed_commands(after["hooks"]["UserPromptSubmit"])), 1)
        # 幂等：再次 opt-out 不再变化
        self.assertEqual(
            run_install("--client", "trae", "--no-stop-guard").returncode, 0)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8"))["hooks"]["PostToolUse"],
            [foreign_post],
        )

    def test_experiencedock_installs_zero_trae_stop_events(self):
        self.assertEqual(
            run_install("--tool", "experiencedock", "--client", "trae").returncode, 0)
        hooks = json.loads(
            self._hooks_path("trae").read_text(encoding="utf-8"))
        text = json.dumps(hooks, ensure_ascii=False)
        self.assertIn("--managed-by experiencedock", text)
        self.assertNotIn("stop-check", text, "ed 不得接线 stop-check")
        self.assertNotIn("post-tool-use", text, "ed 不得接线 post-tool-use")
        self.assertEqual(
            set(hooks["hooks"]), {"SessionStart", "UserPromptSubmit"})


class TestClaudeHooksSettings(InstallLayoutTestCase):
    """Claude settings.json 钩子（M5/C）：四事件、无 version、opt-out 精准移除、
    外来键原样、卸载不 unlink、Windows POSIX 引号、ed/kd 零写入。"""

    def _settings_path(self):
        return self.home_dir / ".claude" / "settings.json"

    def _seed_foreign(self):
        path = self._settings_path()
        path.parent.mkdir(parents=True)
        data = {
            "model": "opus",
            "hooks": {
                "SessionStart": [{
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": "echo foreign"}],
                }],
                "PreToolUse": [{"hooks": [
                    {"type": "command", "command": "echo foreign-tool"}]}],
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return data

    def test_default_install_wires_four_events_without_version(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        data = json.loads(self._settings_path().read_text(encoding="utf-8"))
        self.assertNotIn("version", data, "settings 家族绝不写 version 键")
        self.assertEqual(
            set(data["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
        )
        post_group = data["hooks"]["PostToolUse"][0]
        self.assertEqual(
            post_group["matcher"],
            "Edit|Write|MultiEdit|NotebookEdit|Bash",
        )
        post_cmd = post_group["hooks"][0]["command"]
        self.assertIn("post-tool-use", post_cmd)
        self.assertIn("--client claude", post_cmd)
        self.assertIn("--stdin", post_cmd)
        self.assertTrue(post_cmd.endswith(" || true ; }"))
        stop_cmd = data["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertIn("stop-check", stop_cmd)
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "claude"][0]
        self.assertIs(entry["stop_guard"], True)

    def test_no_stop_guard_removes_managed_stop_events_keeps_foreign(self):
        self._seed_foreign()
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        self.assertEqual(
            run_install("--client", "claude", "--no-stop-guard").returncode, 0)
        data = json.loads(self._settings_path().read_text(encoding="utf-8"))
        self.assertEqual(
            set(data["hooks"]), {"SessionStart", "UserPromptSubmit", "PreToolUse"})
        self.assertEqual(data["model"], "opus")
        self.assertEqual(data["hooks"]["PreToolUse"], [{"hooks": [
            {"type": "command", "command": "echo foreign-tool"}]}])
        session = data["hooks"]["SessionStart"]
        self.assertEqual(len(session), 2, "外来组 + 受管组共存")
        self.assertEqual(session[0]["matcher"], "*")
        self.assertEqual(
            [item["command"] for item in session[0]["hooks"]],
            ["echo foreign"],
        )
        managed = [item["command"] for item in session[1]["hooks"]
                   if "--managed-by topicdock" in item["command"]]
        self.assertEqual(len(managed), 1, "SessionStart 受管项必须保留")
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "claude"][0]
        self.assertIs(entry["stop_guard"], False, "opt-out 必须持久化 stop_guard")

    def test_uninstall_never_unlinks_settings_json(self):
        self.assertEqual(run_install("--client", "claude").returncode, 0)
        self.assertTrue(self._settings_path().is_file())
        self.assertEqual(
            run_install("--client", "claude", "--uninstall").returncode, 0)
        self.assertTrue(self._settings_path().is_file(),
                        "settings 家族卸载绝不 unlink 文件")
        data = json.loads(self._settings_path().read_text(encoding="utf-8"))
        self.assertEqual(data["hooks"], {})

    def test_windows_ctx_still_emits_posix_quoted_commands(self):
        """Claude Code 命令钩子默认跑 Git Bash：powershell ctx 也必须 POSIX 引号。"""
        from adapters.base import InstallContext
        from adapters.claude import ClaudeAdapter
        from adapters.product import PRODUCT_SPECS

        settings_dir = self.home_dir / ".claude"
        settings_dir.mkdir(parents=True)
        ctx = InstallContext(
            dest=None, repo_root=str(_REPO_ROOT), skill_md="/x/SKILL.md",
            references_dir="/x/ref", engine_path="/x/engine.py",
            hook_script_source="/x/hook.py", template_path="/x/t.md",
            py_bin="/Applications/Python 3.13/bin/python3",
            hook_mode="force", shell="powershell",
            notes=[], registry={},
            spec=PRODUCT_SPECS["topicdock"],
        )
        adapter = ClaudeAdapter()
        skill_dir = self.home_dir / ".claude" / "skills" / "topicdock"
        self.assertTrue(adapter.install_hooks(ctx, skill_dir))
        data = json.loads(self._settings_path().read_text(encoding="utf-8"))
        command = data["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        # 钉死 POSIX 引号命令串：空格解释器路径被 shlex 单引号包裹；脚本路径
        # 无特殊字符保持裸写；绝无 PowerShell 形态。
        self.assertIn(
            "'/Applications/Python 3.13/bin/python3' "
            f"{skill_dir / 'scripts' / 'topicdock_hook.py'} "
            "session-start --client claude --stdin --managed-by topicdock || true ; }",
            command,
        )
        self.assertNotIn("& '", command)
        self.assertNotIn("'--managed-by'", command)

    def test_ed_and_kd_write_zero_claude_settings(self):
        for tool in ("experiencedock", "knowledgedock"):
            proc = run_install("--tool", tool, "--client", "claude")
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertFalse(
                self._settings_path().exists(),
                f"{tool} 不得写 ~/.claude/settings.json",
            )


class TestCursorHooksFlat(InstallLayoutTestCase):
    """Cursor hooks.json flat 五事件包（M5/D）：默认接线、opt-out 一体移除但保留
    清单条目 stop_guard: false、外来项原样、符号链接安全、ed 零钩子。"""

    def _hooks_path(self):
        return self.home_dir / ".cursor" / "hooks.json"

    def test_default_install_wires_five_flat_events(self):
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        data = json.loads(self._hooks_path().read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(
            set(data["hooks"]),
            {"sessionStart", "beforeSubmitPrompt", "postToolUse",
             "afterAgentResponse", "stop"},
        )
        for event, array in data["hooks"].items():
            self.assertEqual(len(array), 1, event)
            item = array[0]
            self.assertNotIn("hooks", item, "flat 家族不得引入组嵌套")
            self.assertEqual(item["type"], "command")
        post = data["hooks"]["postToolUse"][0]
        self.assertEqual(post["matcher"], "Write|StrReplace|EditNotebook|Shell")
        self.assertIn("post-tool-use", post["command"])
        self.assertIn("--client cursor", post["command"])
        self.assertIn("--stdin", post["command"])
        self.assertIsNone(data["hooks"]["stop"][0]["loop_limit"])
        self.assertIn("stop-check", data["hooks"]["stop"][0]["command"])
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "cursor"][0]
        self.assertIs(entry["stop_guard"], True)

    def test_no_stop_guard_removes_all_managed_but_retains_manifest_entry(self):
        path = self._hooks_path()
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        data = json.loads(path.read_text(encoding="utf-8"))
        foreign = {"type": "command", "command": "echo foreign"}
        data["hooks"]["preToolUse"] = [dict(foreign)]
        data["custom"] = {"keep": True}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        self.assertEqual(
            run_install("--client", "cursor", "--no-stop-guard").returncode, 0)
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(after["hooks"]), {"preToolUse"},
            "五个受管事件一体移除；外来事件键保留",
        )
        self.assertEqual(after["hooks"]["preToolUse"], [foreign])
        self.assertEqual(after["custom"], {"keep": True})
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "cursor"]
        self.assertEqual(len(entry), 1, "opt-out 后清单条目必须保留")
        self.assertIs(entry[0]["stop_guard"], False)

    def test_symlinked_hooks_json_survives_opt_out(self):
        target = self.home_dir / "real-hooks.json"
        target.write_text(json.dumps({"version": 1, "hooks": {}}),
                          encoding="utf-8")
        link = self._hooks_path()
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertEqual(run_install("--client", "cursor").returncode, 0)
        self.assertTrue(link.is_symlink(), "安装不得替换符号链接")
        self.assertEqual(
            run_install("--client", "cursor", "--no-stop-guard").returncode, 0)
        self.assertTrue(link.is_symlink(), "opt-out 移除不得删符号链接本身")
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {"version": 1, "hooks": {}},
            "写穿链接清空真实目标的受管项",
        )

    def test_fresh_install_no_stop_guard_wires_nothing_but_keeps_entry(self):
        proc = run_install("--client", "cursor", "--no-stop-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._hooks_path().exists(), "新装 opt-out 不写 hooks.json")
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "cursor"]
        self.assertEqual(len(entry), 1, "客户端保持 hook-managed 清单口径")
        self.assertIs(entry[0]["stop_guard"], False)

    def test_ed_installs_zero_cursor_hooks(self):
        proc = run_install("--tool", "experiencedock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._hooks_path().exists())


class TestHookMatcherRegexes(TopicDockTestCase):
    """停止守卫 matcher 必须是可编译的正则交替：从各适配器实际产出的钩子条目
    取 matcher 字符串，用 re 验证真实工具名逐一命中（钉死 `\|` 反斜杠转义
    ——`\|` 是字面竖线，任何工具名都不匹配——不得回潮）。"""

    def _built_matchers(self):
        from adapters.base import InstallContext
        from adapters.claude import ClaudeAdapter
        from adapters.cursor import CursorAdapter
        from adapters.product import PRODUCT_SPECS
        from adapters.trae import _TraeBase

        spec = PRODUCT_SPECS["topicdock"]
        ctx = InstallContext(
            dest=None, repo_root=str(_REPO_ROOT), skill_md="/x/SKILL.md",
            references_dir="/x/ref", engine_path="/x/engine.py",
            hook_script_source="/x/hook.py", template_path="/x/t.md",
            py_bin="/py", hook_mode="force", shell="posix",
            notes=[], registry={}, spec=spec,
        )
        skill_dir = Path("/x/skills/topicdock")
        return {
            "claude": ClaudeAdapter()._entries(
                ctx, skill_dir)["PostToolUse"][0]["matcher"],
            "trae": _TraeBase()._entries(
                ctx, skill_dir)["PostToolUse"][0]["matcher"],
            "cursor": CursorAdapter()._entries(
                ctx, skill_dir)["postToolUse"][0]["matcher"],
        }

    def test_matchers_regex_match_real_tool_names(self):
        matchers = self._built_matchers()
        for client, tool_names in (
            ("claude", ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")),
            ("trae", ("Write", "Edit", "RunCommand")),
            ("cursor", ("Write", "StrReplace", "EditNotebook", "Shell")),
        ):
            matcher = matchers[client]
            self.assertFalse(
                "\\" in matcher, f"{client} matcher 不得含反斜杠: {matcher!r}")
            for name in tool_names:
                self.assertIsNotNone(
                    re.fullmatch(matcher, name),
                    f"{client} matcher {matcher!r} 未命中工具名 {name}",
                )
        # 负例：cursor 的两路交替不得命中非成员工具名。
        self.assertIsNone(re.fullmatch(matchers["cursor"], "Edit"))
        self.assertIsNone(re.fullmatch(matchers["cursor"], "RunCommand"))


class TestOpenCodeStopGuardConfig(InstallLayoutTestCase):
    """OpenCode plugin-config stop_guard（M5/E）：td 写布尔；ed 字节形态 0 干扰。"""

    def _config_path(self):
        return (self.home_dir / ".config" / "opencode" / "plugins" / "topicdock"
                / "plugin-config.json")

    def test_plugin_config_carries_stop_guard_true_by_default(self):
        self.assertEqual(run_install("--client", "opencode").returncode, 0)
        config = json.loads(self._config_path().read_text(encoding="utf-8"))
        self.assertIs(config["stop_guard"], True)

    def test_plugin_config_stop_guard_false_under_opt_out(self):
        self.assertEqual(
            run_install("--client", "opencode", "--no-stop-guard").returncode, 0)
        config = json.loads(self._config_path().read_text(encoding="utf-8"))
        self.assertIs(config["stop_guard"], False)
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entry = [e for e in manifest["hooks"] if e["client"] == "opencode"][0]
        self.assertIs(entry["stop_guard"], False)

    def test_ed_plugin_config_stays_byte_unchanged(self):
        """0-干扰 pin：ed 的 plugin-config.json 不得新增 stop_guard 键。"""
        self.assertEqual(
            run_install("--tool", "experiencedock", "--client", "opencode")
            .returncode, 0)
        path = (self.home_dir / ".config" / "opencode" / "plugins"
                / "experiencedock" / "plugin-config.json")
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            set(config),
            {"v", "managed_by", "python_bin", "hook_script"},
            "ed plugin-config 键集合必须与 M5 之前完全一致",
        )
        self.assertNotIn("stop_guard", config)


class TestStickyStopGuardChain(InstallLayoutTestCase):
    """AC6 粘性链（M5/F）：默认四客户端 → opt-out 粘滞 → 裸升级保持 →
    --with-stop-guard 重接（含 cursor 强制重接）。"""

    _CLIENTS = "claude,opencode,cursor,trae"

    def _manifest_entries(self):
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        return {e["client"]: e for e in manifest["hooks"]}

    def _cursor_hooks(self):
        return self.home_dir / ".cursor" / "hooks.json"

    def _trae_hooks(self):
        return self.home_dir / ".trae" / "hooks.json"

    def _settings_path(self):
        return self.home_dir / ".claude" / "settings.json"

    def _plugin_config(self):
        return (self.home_dir / ".config" / "opencode" / "plugins" / "topicdock"
                / "plugin-config.json")

    def test_sticky_opt_out_and_with_stop_guard_rewire_chain(self):
        # 1) 默认安装：四客户端全接线，stop_guard: true
        self.assertEqual(run_install("--client", self._CLIENTS).returncode, 0)
        entries = self._manifest_entries()
        self.assertEqual(sorted(entries), ["claude", "cursor", "opencode", "trae"])
        self.assertTrue(all(e["stop_guard"] is True for e in entries.values()))
        self.assertIn("PostToolUse", json.loads(
            self._settings_path().read_text(encoding="utf-8"))["hooks"])
        self.assertIn("stop", json.loads(
            self._cursor_hooks().read_text(encoding="utf-8"))["hooks"])

        # 2) --no-stop-guard：主动移除 + stop_guard: false 粘滞持久化
        self.assertEqual(
            run_install("--client", self._CLIENTS, "--no-stop-guard").returncode, 0)
        entries = self._manifest_entries()
        self.assertTrue(all(e["stop_guard"] is False for e in entries.values()))
        self.assertEqual(
            set(json.loads(
                self._settings_path().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})
        # cursor opt-out：全部受管项移除；纯受管文件按 flat 家族契约可整档 unlink，
        # 有外来项时保留——两种形态下受管项都必须为 0。
        cursor_path = self._cursor_hooks()
        if cursor_path.is_file():
            self.assertEqual(
                json.loads(cursor_path.read_text(encoding="utf-8"))["hooks"], {})
        self.assertIs(self._manifest_entries()["cursor"]["stop_guard"], False)
        trae_data = json.loads(self._trae_hooks().read_text(encoding="utf-8"))
        self.assertEqual(
            set(trae_data["hooks"]), {"SessionStart", "UserPromptSubmit"})
        self.assertIs(
            json.loads(self._plugin_config().read_text(encoding="utf-8"))[
                "stop_guard"],
            False)

        # 3) 裸 --upgrade-only：保持 opt-out 到处不变
        proc = run_install("--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = self._manifest_entries()
        self.assertTrue(all(e["stop_guard"] is False for e in entries.values()))
        self.assertEqual(
            set(json.loads(
                self._settings_path().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})
        if self._cursor_hooks().is_file():
            self.assertEqual(
                json.loads(
                    self._cursor_hooks().read_text(encoding="utf-8"))["hooks"],
                {})

        # 4) --upgrade-only --with-stop-guard：四客户端全部重接（含 cursor）
        proc = run_install("--upgrade-only", "--with-stop-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        entries = self._manifest_entries()
        self.assertTrue(all(e["stop_guard"] is True for e in entries.values()))
        self.assertEqual(
            set(json.loads(
                self._settings_path().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"})
        self.assertEqual(
            set(json.loads(
                self._cursor_hooks().read_text(encoding="utf-8"))["hooks"]),
            {"sessionStart", "beforeSubmitPrompt", "postToolUse",
             "afterAgentResponse", "stop"},
            "cursor 经 force 覆盖重接五事件包")

    def test_upgrade_with_stop_guard_leaves_entryless_clients_untouched(self):
        """真未接线（无清单条目）的安装 --with-stop-guard 升级不得静默接线。"""
        self.assertEqual(
            run_install("--client", self._CLIENTS, "--no-hooks").returncode, 0)
        self.assertFalse(self.manifest_path.is_file(), "未接线不得创建清单")
        proc = run_install("--upgrade-only", "--with-stop-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self._trae_hooks().exists())
        self.assertFalse(self._cursor_hooks().exists())
        self.assertFalse(self._settings_path().exists())
        self.assertFalse(self._plugin_config().exists())
        self.assertFalse(self.manifest_path.is_file())

    def test_upgrade_with_stop_guard_respects_no_hooks(self):
        """`--no-hooks` 是硬否决：off 模式不得被 `--with-stop-guard` 的
        force 提升覆盖——已有清单条目的客户端也不得写入宿主钩子配置。"""
        self.assertEqual(
            run_install("--client", self._CLIENTS, "--no-stop-guard").returncode, 0)
        self.assertTrue(all(
            e["stop_guard"] is False for e in self._manifest_entries().values()))
        proc = run_install(
            "--upgrade-only", "--with-stop-guard", "--no-hooks")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            set(json.loads(
                self._settings_path().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"},
            "claude 停止两事件不得被重新接线",
        )
        self.assertNotIn("PostToolUse", json.loads(
            self._trae_hooks().read_text(encoding="utf-8"))["hooks"])
        self.assertNotIn("Stop", json.loads(
            self._trae_hooks().read_text(encoding="utf-8"))["hooks"])
        cursor_path = self._cursor_hooks()
        if cursor_path.is_file():
            self.assertEqual(
                json.loads(cursor_path.read_text(encoding="utf-8"))["hooks"],
                {}, "cursor 五事件包不得被重接")
        self.assertIs(
            json.loads(self._plugin_config().read_text(encoding="utf-8"))[
                "stop_guard"],
            False)
        entries = self._manifest_entries()
        self.assertTrue(all(e["stop_guard"] is False for e in entries.values()))

    def test_fresh_install_no_stop_guard_persists_false_from_start(self):
        self.assertEqual(
            run_install("--client", self._CLIENTS, "--no-stop-guard").returncode, 0)
        entries = self._manifest_entries()
        self.assertEqual(sorted(entries), ["claude", "cursor", "opencode", "trae"])
        self.assertTrue(all(e["stop_guard"] is False for e in entries.values()))
        self.assertEqual(
            set(json.loads(
                self._settings_path().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})

    def test_m7_sticky_chain_under_dest_redirection(self):
        """AC6 补全：同一粘性 opt-out 链在 `--dest` 全重定向下逐字节等价成立。"""
        dest = self.tmp_root / "m7 dest chain"
        clients = "claude,opencode,cursor,trae"

        def d_settings():
            return dest / "claude" / "settings.json"

        def d_cursor():
            return dest / "cursor" / "hooks.json"

        def d_trae():
            return dest / "trae" / "hooks.json"

        def d_plugin_config():
            return (dest / "opencode" / "plugins" / "topicdock"
                    / "plugin-config.json")

        def entries():
            manifest = json.loads(
                (dest / "managed-hooks.json").read_text(encoding="utf-8"))
            return {e["client"]: e for e in manifest["hooks"]}

        # 1) 默认安装：四客户端全接线，stop_guard: true
        proc = run_install("--client", clients, "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(entries()),
                         ["claude", "cursor", "opencode", "trae"])
        self.assertTrue(all(e["stop_guard"] is True for e in entries().values()))
        self.assertEqual(
            set(json.loads(d_settings().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"})
        self.assertEqual(
            set(json.loads(d_cursor().read_text(encoding="utf-8"))["hooks"]),
            {"sessionStart", "beforeSubmitPrompt", "postToolUse",
             "afterAgentResponse", "stop"})
        self.assertIs(
            json.loads(d_plugin_config().read_text(encoding="utf-8"))["stop_guard"],
            True)

        # 2) --no-stop-guard：主动移除 + stop_guard: false 粘滞持久化（dest 清单）
        proc = run_install("--client", clients, "--dest", str(dest),
                           "--no-stop-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(all(e["stop_guard"] is False for e in entries().values()))
        self.assertEqual(
            set(json.loads(d_settings().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})
        # cursor 纯受管文件按 flat 家族契约可整档 unlink；在场时受管项必须为 0
        if d_cursor().is_file():
            self.assertEqual(
                json.loads(d_cursor().read_text(encoding="utf-8"))["hooks"], {})
        self.assertEqual(
            set(json.loads(d_trae().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})
        self.assertIs(
            json.loads(d_plugin_config().read_text(encoding="utf-8"))["stop_guard"],
            False)

        # 3) 裸 --upgrade-only：保持 opt-out 到处不变
        proc = run_install("--upgrade-only", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(all(e["stop_guard"] is False for e in entries().values()))
        self.assertEqual(
            set(json.loads(d_settings().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit"})
        if d_cursor().is_file():
            self.assertEqual(
                json.loads(d_cursor().read_text(encoding="utf-8"))["hooks"], {})

        # 4) --upgrade-only --with-stop-guard：四客户端全部重接（含 cursor）
        proc = run_install("--upgrade-only", "--with-stop-guard", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(all(e["stop_guard"] is True for e in entries().values()))
        self.assertEqual(
            set(json.loads(d_settings().read_text(encoding="utf-8"))["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"})
        self.assertEqual(
            set(json.loads(d_cursor().read_text(encoding="utf-8"))["hooks"]),
            {"sessionStart", "beforeSubmitPrompt", "postToolUse",
             "afterAgentResponse", "stop"})
        self.assertIs(
            json.loads(d_plugin_config().read_text(encoding="utf-8"))["stop_guard"],
            True)

    def test_m7_dest_with_stop_guard_leaves_entryless_clients_untouched(self):
        """AC6 补全：--dest 下真未接线（无清单条目）的安装不被 --with-stop-guard
        静默接线。"""
        dest = self.tmp_root / "m7 dest entryless"
        proc = run_install("--client", "claude,opencode,cursor,trae",
                           "--dest", str(dest), "--no-hooks")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((dest / "managed-hooks.json").is_file(),
                         "未接线不得创建清单")
        proc = run_install("--upgrade-only", "--with-stop-guard", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((dest / "trae" / "hooks.json").exists())
        self.assertFalse((dest / "cursor" / "hooks.json").exists())
        self.assertFalse((dest / "claude" / "settings.json").exists())
        self.assertFalse((dest / "opencode" / "plugins" / "topicdock").exists())
        self.assertFalse((dest / "managed-hooks.json").is_file())


class TestM7ExperienceDockZeroInterference(InstallLayoutTestCase):
    """M_7/矩阵 7 收口：ed 安装在四个守卫客户端零接线，且
    experiencedock_hook.py 源文件字节不变（分发只拷贝，不加工）。"""

    def test_ed_install_leaves_experiencedock_hook_source_untouched(self):
        hook_source = _REPO_ROOT / "scripts" / "experiencedock_hook.py"
        before = hook_source.read_bytes()
        proc = run_install("--tool", "experiencedock",
                           "--client", "claude,cursor,trae,opencode")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            hook_source.read_bytes(), before,
            "ed 安装不得改写仓库内 scripts/experiencedock_hook.py",
        )
        installed = (self.home_dir / ".trae" / "skills" / "experiencedock"
                     / "scripts" / "experiencedock_hook.py")
        self.assertTrue(installed.is_file())
        self.assertEqual(installed.read_bytes(), before)
        # 零接线：四个客户端不出现 ed 的 stop/post 遥测命令
        self.assertFalse((self.home_dir / ".cursor" / "hooks.json").exists())
        self.assertFalse((self.home_dir / ".claude" / "settings.json").exists())
        trae_text = (self.home_dir / ".trae" / "hooks.json").read_text(
            encoding="utf-8")
        self.assertNotIn("stop-check", trae_text)
        self.assertNotIn("post-tool-use", trae_text)


class TestStopGuardFlagsAndNotes(InstallLayoutTestCase):
    """M5/F flag 冲突、升级重接提示与升级提示能力过滤。"""

    def test_conflicting_stop_guard_flags_exit_2(self):
        proc = run_install("--client", "trae",
                           "--no-stop-guard", "--with-stop-guard")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("--no-stop-guard", proc.stderr)
        self.assertIn("--with-stop-guard", proc.stderr)

    def test_rewired_upgrade_prints_both_opt_outs(self):
        self.assertEqual(run_install("--client", "trae").returncode, 0)
        self.assertEqual(
            run_install("--client", "trae", "--no-stop-guard").returncode, 0)
        proc = run_install("--upgrade-only", "--with-stop-guard")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TOPICDOCK_STOP_GUARD=0", proc.stdout)
        self.assertIn("--no-stop-guard", proc.stdout)

    def test_upgrade_hint_lists_addable_clients_per_product(self):
        # topicdock：claude 未接线（无清单条目）→ 保留式升级提示列出 claude
        self.assertEqual(
            run_install("--client", "claude", "--no-hooks").returncode, 0)
        proc = run_install("--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("claude", proc.stdout)
        self.assertIn("--with-hooks", proc.stdout)

    def test_ed_upgrade_hint_never_lists_claude_or_cursor(self):
        self.assertEqual(
            run_install("--tool", "experiencedock", "--client", "claude",
                        "--no-hooks").returncode, 0)
        proc = run_install("--tool", "experiencedock", "--upgrade-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("保留式升级", proc.stdout,
                         "ed 的 claude/cursor 槽位未激活，不得列为可接线")


class TestStopGuardGcIsolation(InstallLayoutTestCase):
    """stop-guard GC（M5/F4/F5）：--dest 定向 <dest>/stop-guard 忽略环境变量；
    环境变量指向的真实目录在 --dest 安装与 --verify 下逐字节幸存。"""

    @staticmethod
    def _eligible_old_files(root):
        root.mkdir(parents=True, exist_ok=True)
        ancient = time.time() - 40 * 24 * 60 * 60
        names = []
        for index in range(3):
            path = root / f"generic-{index:016x}.json"
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (ancient, ancient))
            names.append(path.name)
        return names

    @staticmethod
    def _snapshot(root):
        if not root.is_dir():
            return None
        return sorted(
            (p.name, p.stat().st_mtime_ns, p.read_bytes())
            for p in root.iterdir() if p.is_file()
        )

    def test_dest_install_targets_dest_stop_guard_and_env_dir_survives(self):
        env_dir = self.stop_guard_home / "real-stop-guard-state"
        self._eligible_old_files(env_dir)
        before = self._snapshot(env_dir)

        dest = self.tmp_root / "gc-dest"
        self._eligible_old_files(dest / "stop-guard")
        proc = run_install("--client", "trae", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._snapshot(env_dir), before,
            "环境变量 TOPICDOCK_STOP_GUARD_DIR 指向的真实状态不得被 --dest 安装触碰")
        self.assertEqual(
            [p.name for p in (dest / "stop-guard").iterdir() if p.is_file()],
            [],
            "安装 GC 必须定向 <dest>/stop-guard 清理同白名单过期文件")

        proc = run_install("--verify", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            self._snapshot(env_dir), before,
            "--verify 的 doctor GC 同样不得触碰真实 stop-guard 状态")

    def test_harness_scrubs_stop_guard_env(self):
        self.assertEqual(
            os.environ.get("TOPICDOCK_STOP_GUARD_DIR"),
            str(self.stop_guard_home),
        )


# ---------- 宿主钩子配置合并器单测（C5(2)(3)(4)） ----------

from adapters.base import (
    merge_flat_hooks,
    merge_managed_hooks,
    merge_settings_hooks,
    remove_flat_hooks,
    remove_managed_hooks,
    remove_settings_hooks,
)


def _hook_item(command, **extra):
    item = {"type": "command", "command": command}
    item.update(extra)
    return item


def _hook_group(command, matcher=None):
    group = {"hooks": [_hook_item(command)]}
    if matcher is not None:
        group["matcher"] = matcher
    return group


def _flatten_hook_commands(entries):
    """事件数组中全部命令字符串（组内 items 与扁平 items，按出现顺序）。"""
    commands = []
    for element in entries:
        if not isinstance(element, dict):
            continue
        if isinstance(element.get("hooks"), list):
            commands.extend(
                item.get("command") for item in element["hooks"]
                if isinstance(item, dict)
            )
        else:
            commands.append(element.get("command"))
    return commands


def _managed_command_count(entries, marker):
    """按双形态托管标记（POSIX 明文 + PowerShell 引号）统计受管命令数。"""
    from adapters.base import _managed_marker_forms

    forms = _managed_marker_forms(marker)
    return sum(
        1 for command in _flatten_hook_commands(entries)
        if isinstance(command, str) and any(form in command for form in forms)
    )


_TD_MARKER = "--managed-by topicdock"


class TestManagedMarkerForms(unittest.TestCase):
    """托管标记双形态匹配（C5(4)，AF3 修复）：POSIX 明文 + PowerShell 引号形态。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="td-marker-forms-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_posix_and_powershell_forms_match_for_all_three_products(self):
        from adapters.base import _is_managed_hook_item, build_hook_command
        from adapters.product import PRODUCT_SPECS

        self.assertEqual(len(PRODUCT_SPECS), 3)
        for spec in PRODUCT_SPECS.values():
            marker = "--managed-by " + spec.managed_by
            posix_cmd = build_hook_command(
                "python3", "/hooks/hook.py", ["probe"], managed_by=spec.managed_by
            )
            ps_cmd = build_hook_command(
                "python3", r"C:\hooks\hook.py", ["probe"],
                shell="powershell", managed_by=spec.managed_by,
            )
            self.assertIn(marker, posix_cmd, spec.managed_by)
            self.assertIn(
                "'--managed-by' '{}'".format(spec.managed_by), ps_cmd, spec.managed_by
            )
            self.assertTrue(
                _is_managed_hook_item(_hook_item(posix_cmd), marker), spec.managed_by
            )
            self.assertTrue(
                _is_managed_hook_item(_hook_item(ps_cmd), marker), spec.managed_by
            )
            self.assertFalse(
                _is_managed_hook_item(_hook_item("echo foreign"), marker),
                spec.managed_by,
            )
            other = [
                other for other in PRODUCT_SPECS.values()
                if other.managed_by != spec.managed_by
            ]
            other_cmd = build_hook_command(
                "python3", "/hooks/hook.py", ["probe"],
                managed_by=other[0].managed_by,
            )
            self.assertFalse(
                _is_managed_hook_item(_hook_item(other_cmd), marker),
                spec.managed_by,
            )

    def test_powershell_marker_doubles_embedded_single_quotes(self):
        from adapters.base import _is_managed_hook_item, build_hook_command

        marker = "--managed-by o'brien"
        ps_cmd = build_hook_command(
            "python3", r"C:\Users\o'brien\hook.py", ["probe"],
            shell="powershell", managed_by="o'brien",
        )
        self.assertIn("'--managed-by' 'o''brien'", ps_cmd)
        self.assertTrue(_is_managed_hook_item(_hook_item(ps_cmd), marker))
        self.assertFalse(_is_managed_hook_item(_hook_item(ps_cmd), "--managed-by other"))

    def test_ps_quoted_managed_item_replaced_and_removed_in_nested_family(self):
        from adapters.base import (
            build_hook_command, merge_managed_hooks, remove_managed_hooks,
        )

        path = self.tmp / "hooks.json"
        ps_cmd = build_hook_command(
            "python3", r"C:\hooks\hook.py", ["probe"],
            shell="powershell", managed_by="topicdock",
        )
        foreign_group = {"matcher": "*", "hooks": [_hook_item("echo foreign")]}
        data = {
            "version": 1,
            "extra": True,
            "hooks": {
                "SessionStart": [
                    _hook_group(ps_cmd, matcher="x"),
                    foreign_group,
                ],
            },
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        new_cmd = "python3 /new/hooks/topicdock_hook.py probe --managed-by topicdock ; exit 0"
        self.assertTrue(
            merge_managed_hooks(path, {"SessionStart": [_hook_group(new_cmd)]})
        )
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 1)
        self.assertIn(foreign_group, entries)
        self.assertTrue(remove_managed_hooks(path))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 0)
        self.assertEqual(entries, [foreign_group])

    def test_ps_quoted_managed_item_replaced_and_removed_in_settings_family(self):
        from adapters.base import (
            build_hook_command, merge_settings_hooks, remove_settings_hooks,
        )

        path = self.tmp / "settings.json"
        ps_cmd = build_hook_command(
            "python3", r"C:\hooks\hook.py", ["probe"],
            shell="powershell", managed_by="topicdock",
        )
        foreign_group = {"matcher": "*", "hooks": [_hook_item("echo foreign")]}
        data = {
            "env": {"FOO": "1"},
            "hooks": {"SessionStart": [_hook_group(ps_cmd), foreign_group]},
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        new_cmd = "python3 /new/hooks/topicdock_hook.py probe --managed-by topicdock ; exit 0"
        self.assertTrue(
            merge_settings_hooks(path, {"SessionStart": [_hook_group(new_cmd)]})
        )
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("version", parsed, "settings 家族绝不写 version 键")
        entries = parsed["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 1)
        self.assertIn(foreign_group, entries)
        self.assertTrue(remove_settings_hooks(path))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        entries = parsed["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 0)
        self.assertEqual(entries, [foreign_group])

    def test_ps_quoted_managed_item_replaced_and_removed_in_flat_family(self):
        from adapters.base import build_hook_command, merge_flat_hooks, remove_flat_hooks

        path = self.tmp / "hooks.json"
        ps_cmd = build_hook_command(
            "python3", r"C:\hooks\hook.py", ["probe"],
            shell="powershell", managed_by="topicdock",
        )
        foreign_item = _hook_item("echo foreign", matcher="*")
        data = {
            "version": 1,
            "hooks": {"SessionStart": [_hook_item(ps_cmd), foreign_item]},
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        new_item = _hook_item(
            "python3 /new/hooks/topicdock_hook.py probe --managed-by topicdock ; exit 0",
            timeout=10,
        )
        self.assertTrue(merge_flat_hooks(path, {"SessionStart": [new_item]}))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 1)
        self.assertIn(foreign_item, entries)
        for element in entries:
            self.assertNotIn("hooks", element, "扁平家族不得引入组嵌套")
        self.assertTrue(remove_flat_hooks(path))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 0)
        self.assertEqual(entries, [foreign_item])


class TestSettingsHooksFamily(unittest.TestCase):
    """Claude settings.json 家族（C5(2)）：组形态、绝不写 version、模式逐位保留
    （含 0o600）、写穿符号链接、非法 JSON fail-safe、绝不 unlink、事件域卸载。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="td-settings-hooks-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def _managed_group(tag):
        return _hook_group(
            "python3 /hooks/{}.py --managed-by topicdock ; exit 0".format(tag)
        )

    def test_existing_file_mode_preserved_exactly_after_merge_and_remove(self):
        path = self.tmp / "settings.json"
        path.write_text(json.dumps({"env": {"A": "1"}}), encoding="utf-8")
        for mode in (0o600, 0o640):
            os.chmod(path, mode)
            self.assertTrue(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
            self.assertEqual(os.stat(path).st_mode & 0o777, mode,
                             "合并后权限位必须逐位保留（umask 不得改变）")
            self.assertTrue(remove_settings_hooks(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, mode,
                             "卸载后权限位必须逐位保留")

    def test_new_file_created_with_conservative_0o600(self):
        path = self.tmp / "settings.json"
        self.assertTrue(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600,
                         "可能携带环境机密的 settings 文件新建须 0o600")
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("version", parsed)

    def test_symlinked_settings_target_updated_link_inode_preserved(self):
        target = self.tmp / "real-settings.json"
        target.write_text(json.dumps({"model": "opus", "hooks": {}}), encoding="utf-8")
        os.chmod(target, 0o600)
        link = self.tmp / "settings.json"
        os.symlink(target.name, link)
        inode_before = os.lstat(link).st_ino
        self.assertTrue(merge_settings_hooks(link, {"SessionStart": [self._managed_group("s")]}))
        self.assertTrue(link.is_symlink(), "符号链接本身绝不替换")
        self.assertEqual(os.lstat(link).st_ino, inode_before)
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(_managed_command_count(parsed["hooks"]["SessionStart"], _TD_MARKER), 1)
        self.assertEqual(parsed["model"], "opus")
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
        self.assertTrue(remove_settings_hooks(link))
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.lstat(link).st_ino, inode_before)
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertNotIn("SessionStart", parsed["hooks"], "剪空的事件键一并移除")
        self.assertEqual(parsed["model"], "opus")
        self.assertTrue(link.is_symlink())

    def test_foreign_top_level_keys_and_groups_preserved_verbatim(self):
        path = self.tmp / "settings.json"
        env = {"FOO": "bar"}
        model = "opus"
        permissions = {"allow": ["Bash(ls:*)"]}
        foreign_group = {"matcher": "*", "hooks": [_hook_item("echo foreign", timeout=5)]}
        data = {
            "env": env,
            "model": model,
            "permissions": permissions,
            "hooks": {"SessionStart": [foreign_group], "Stop": []},
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["env"], env)
        self.assertEqual(parsed["model"], model)
        self.assertEqual(parsed["permissions"], permissions)
        self.assertEqual(parsed["hooks"]["SessionStart"][0], foreign_group)
        self.assertEqual(parsed["hooks"]["Stop"], [])

    def test_invalid_json_and_non_object_failsafe_bytes_untouched(self):
        path = self.tmp / "settings.json"
        raw = "{definitely not json"
        path.write_text(raw, encoding="utf-8")
        self.assertFalse(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        self.assertEqual(path.read_text(encoding="utf-8"), raw)
        self.assertFalse(remove_settings_hooks(path))
        self.assertEqual(path.read_text(encoding="utf-8"), raw)
        path.write_text("[1, 2]", encoding="utf-8")
        self.assertFalse(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        self.assertEqual(path.read_text(encoding="utf-8"), "[1, 2]")

    def test_double_merge_is_idempotent(self):
        path = self.tmp / "settings.json"
        foreign_group = {"hooks": [_hook_item("echo foreign")]}
        path.write_text(json.dumps({"hooks": {"SessionStart": [foreign_group]}}),
                        encoding="utf-8")
        self.assertTrue(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        self.assertTrue(merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]}))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 1)
        self.assertEqual(entries, [foreign_group, self._managed_group("s")])

    def test_remove_never_unlinks_even_when_hooks_become_empty(self):
        path = self.tmp / "settings.json"
        path.write_text(json.dumps({"hooks": {"SessionStart": [self._managed_group("s")]}}),
                        encoding="utf-8")
        self.assertTrue(remove_settings_hooks(path))
        self.assertTrue(path.is_file(), "settings 家族卸载绝不 unlink 文件")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"hooks": {}})
        self.assertFalse(remove_settings_hooks(path), "已无受管项时返回 False")

    def test_event_scoped_removal_only_touches_named_events(self):
        path = self.tmp / "settings.json"
        foreign_session = {"matcher": "*", "hooks": [_hook_item("echo foreign")]}
        foreign_tool = _hook_item("echo tool")
        managed_session = self._managed_group("session")
        managed_stop = self._managed_group("stop")
        data = {
            "env": {"K": "v"},
            "hooks": {
                "SessionStart": [managed_session, foreign_session],
                "Stop": [managed_stop],
                "PreToolUse": [foreign_tool],
            },
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(remove_settings_hooks(path, events=["SessionStart"]))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(_managed_command_count(parsed["hooks"]["SessionStart"], _TD_MARKER), 0)
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["Stop"], [managed_stop])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])
        self.assertEqual(parsed["env"], {"K": "v"})
        self.assertTrue(remove_settings_hooks(path), "缺省（无 events）移除全部受管项")
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(path.is_file())
        self.assertNotIn("Stop", parsed["hooks"], "剪空的事件键一并移除")
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])

    def test_remove_preserves_pre_existing_empty_foreign_event_key(self):
        """审查 repro 1：先前就为空的外来事件键绝不被卸载删除（settings 家族）。"""
        path = self.tmp / "settings.json"
        path.write_text(json.dumps({
            "hooks": {
                "SessionStart": [self._managed_group("s")],
                "Stop": [],
            },
        }), encoding="utf-8")
        self.assertTrue(remove_settings_hooks(path))
        self.assertTrue(path.is_file())
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"hooks": {"Stop": []}},
                         "先前就为空的外来事件键必须原样保留")

    def test_merge_preserves_pre_existing_empty_foreign_group(self):
        """审查 repro 3：先前就为空的外来组在合并后逐字节保留（settings 家族）。"""
        path = self.tmp / "settings.json"
        empty_foreign_group = {"matcher": "*", "hooks": []}
        path.write_text(
            json.dumps({"hooks": {"SessionStart": [dict(empty_foreign_group)]}}),
            encoding="utf-8",
        )
        self.assertTrue(
            merge_settings_hooks(path, {"SessionStart": [self._managed_group("s")]})
        )
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed["hooks"]["SessionStart"],
            [empty_foreign_group, self._managed_group("s")],
            "先前就为空的外来组不得被合并剪除",
        )

    def test_scoped_removal_without_managed_items_is_noop(self):
        path = self.tmp / "settings.json"
        foreign_session = {"hooks": [_hook_item("echo foreign")]}
        path.write_text(json.dumps({"hooks": {"SessionStart": [foreign_session]}}),
                        encoding="utf-8")
        before = path.read_bytes()
        self.assertFalse(remove_settings_hooks(path, events=["SessionStart"]))
        self.assertFalse(remove_settings_hooks(path, events=["Nonexistent"]))
        self.assertEqual(path.read_bytes(), before)


class TestFlatHooksFamily(unittest.TestCase):
    """Cursor hooks.json 家族（C5(3)）：扁平 items、version: 1 setdefault 维护、
    模式保留（新建 0o644）、写穿符号链接、非法 JSON fail-safe、空骨架才 unlink、
    事件域卸载、幂等。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="td-flat-hooks-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def _managed_item(tag):
        return _hook_item(
            "python3 /hooks/{}.py --managed-by topicdock ; exit 0".format(tag)
        )

    def test_version_maintained_on_new_file_and_preserved_in_existing(self):
        fresh = self.tmp / "fresh.json"
        self.assertTrue(merge_flat_hooks(fresh, {"SessionStart": [self._managed_item("s")]}))
        parsed = json.loads(fresh.read_text(encoding="utf-8"))
        self.assertEqual(parsed["version"], 1)
        existing = self.tmp / "existing.json"
        existing.write_text(json.dumps({"version": 2, "hooks": {}}), encoding="utf-8")
        self.assertTrue(merge_flat_hooks(existing, {"SessionStart": [self._managed_item("s")]}))
        parsed = json.loads(existing.read_text(encoding="utf-8"))
        self.assertEqual(parsed["version"], 2, "setdefault 绝不改写既有 version")

    def test_written_shape_is_flat_array_without_group_nesting(self):
        path = self.tmp / "hooks.json"
        self.assertTrue(merge_flat_hooks(path, {"SessionStart": [self._managed_item("s")]}))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertTrue(entries)
        for element in entries:
            self.assertIsInstance(element, dict)
            self.assertIn("command", element)
            self.assertNotIn("hooks", element, "扁平家族不得引入组嵌套")

    def test_mode_default_0o644_and_existing_mode_preserved(self):
        fresh = self.tmp / "fresh.json"
        self.assertTrue(merge_flat_hooks(fresh, {"SessionStart": [self._managed_item("s")]}))
        self.assertEqual(os.stat(fresh).st_mode & 0o777, 0o644,
                         "新建扁平 hooks.json 与 atomic_write_text 约定一致")
        existing = self.tmp / "existing.json"
        existing.write_text(json.dumps({
            "version": 1,
            "hooks": {"PreToolUse": [_hook_item("echo foreign")]},
        }), encoding="utf-8")
        os.chmod(existing, 0o600)
        self.assertTrue(merge_flat_hooks(existing, {"SessionStart": [self._managed_item("s")]}))
        self.assertEqual(os.stat(existing).st_mode & 0o777, 0o600)
        self.assertTrue(remove_flat_hooks(existing))
        self.assertEqual(os.stat(existing).st_mode & 0o777, 0o600)

    def test_symlinked_hooks_target_updated_link_inode_preserved(self):
        target = self.tmp / "real-hooks.json"
        target.write_text(json.dumps({"version": 1, "hooks": {}}), encoding="utf-8")
        link = self.tmp / "hooks.json"
        os.symlink(target.name, link)
        inode_before = os.lstat(link).st_ino
        self.assertTrue(merge_flat_hooks(link, {"SessionStart": [self._managed_item("s")]}))
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.lstat(link).st_ino, inode_before)
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(_managed_command_count(parsed["hooks"]["SessionStart"], _TD_MARKER), 1)
        self.assertTrue(remove_flat_hooks(link))
        self.assertTrue(link.is_symlink(), "空骨架规则对符号链接绝不移除链接本身")
        self.assertEqual(os.lstat(link).st_ino, inode_before)
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"version": 1, "hooks": {}})

    def test_invalid_json_failsafe_bytes_untouched(self):
        path = self.tmp / "hooks.json"
        raw = "{not json"
        path.write_text(raw, encoding="utf-8")
        self.assertFalse(merge_flat_hooks(path, {"SessionStart": [self._managed_item("s")]}))
        self.assertEqual(path.read_text(encoding="utf-8"), raw)
        self.assertFalse(remove_flat_hooks(path))
        self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_unlink_only_for_exact_empty_skeleton(self):
        skeleton = self.tmp / "skeleton.json"
        skeleton.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [self._managed_item("s")]},
        }), encoding="utf-8")
        self.assertTrue(remove_flat_hooks(skeleton))
        self.assertFalse(skeleton.exists(), "恰为 {version, hooks} 空骨架时应删除文件")

        extra_key = self.tmp / "extra-key.json"
        extra_key.write_text(json.dumps({
            "version": 1,
            "extra": True,
            "hooks": {"SessionStart": [self._managed_item("s")]},
        }), encoding="utf-8")
        self.assertTrue(remove_flat_hooks(extra_key))
        self.assertTrue(extra_key.exists(), "有其余顶层键时文件必须保留")
        parsed = json.loads(extra_key.read_text(encoding="utf-8"))
        self.assertTrue(parsed["extra"])
        self.assertEqual(parsed["hooks"], {})

        foreign = self.tmp / "foreign.json"
        foreign_item = _hook_item("echo foreign")
        foreign.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [self._managed_item("s"), foreign_item]},
        }), encoding="utf-8")
        self.assertTrue(remove_flat_hooks(foreign))
        self.assertTrue(foreign.exists(), "有外来项时文件必须保留")
        parsed = json.loads(foreign.read_text(encoding="utf-8"))
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_item])

    def test_event_scoped_removal_only_touches_named_events(self):
        path = self.tmp / "hooks.json"
        foreign_session = _hook_item("echo foreign", matcher="*")
        foreign_tool = _hook_item("echo tool")
        managed_session = self._managed_item("session")
        managed_stop = self._managed_item("stop")
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [managed_session, foreign_session],
                "Stop": [managed_stop],
                "PreToolUse": [foreign_tool],
            },
        }), encoding="utf-8")
        self.assertTrue(remove_flat_hooks(path, events=["SessionStart"]))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(_managed_command_count(parsed["hooks"]["SessionStart"], _TD_MARKER), 0)
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["Stop"], [managed_stop])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])
        self.assertTrue(remove_flat_hooks(path), "缺省（无 events）移除全部受管项")
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])
        self.assertNotIn("Stop", parsed["hooks"])

    def test_double_merge_is_idempotent_and_keeps_foreign_items(self):
        path = self.tmp / "hooks.json"
        foreign_item = _hook_item("echo foreign")
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [foreign_item]},
        }), encoding="utf-8")
        for _ in range(2):
            self.assertTrue(merge_flat_hooks(path, {"SessionStart": [self._managed_item("s")]}))
        entries = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(_managed_command_count(entries, _TD_MARKER), 1)
        self.assertEqual(entries, [foreign_item, self._managed_item("s")])

    def test_remove_preserves_empty_foreign_event_key_and_never_unlinks(self):
        """审查 repro 2：外来空事件键保留，且卸载不得 unlink 文件（flat 家族）。"""
        path = self.tmp / "hooks.json"
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {"sessionStart": [self._managed_item("s")], "Stop": []},
        }), encoding="utf-8")
        self.assertTrue(remove_flat_hooks(path))
        self.assertTrue(path.is_file(), "存在外来键时空骨架 unlink 规则不得触发")
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"version": 1, "hooks": {"Stop": []}})

    def test_merge_preserves_pre_existing_empty_foreign_group(self):
        """先前就为空的外来组在合并后逐字节保留（flat 家族，与 settings 同约定）。"""
        path = self.tmp / "hooks.json"
        empty_foreign_group = {"matcher": "*", "hooks": []}
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [dict(empty_foreign_group)]},
        }), encoding="utf-8")
        self.assertTrue(merge_flat_hooks(path, {"SessionStart": [self._managed_item("s")]}))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed["hooks"]["SessionStart"],
            [empty_foreign_group, self._managed_item("s")],
            "先前就为空的外来组不得被合并剪除",
        )

    def test_scoped_removal_without_managed_items_is_noop(self):
        path = self.tmp / "hooks.json"
        foreign_item = _hook_item("echo foreign")
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [foreign_item]},
        }), encoding="utf-8")
        before = path.read_bytes()
        self.assertFalse(remove_flat_hooks(path, events=["SessionStart"]))
        self.assertFalse(remove_flat_hooks(path, events=["Nonexistent"]))
        self.assertEqual(path.read_bytes(), before)


class TestNestedFamilyEventScopedRemoval(unittest.TestCase):
    """嵌套（TRAE）家族事件域卸载（C5 既有家族扩展）：events 给定只动命名事件，
    events=None 保持既有全量移除 + 空骨架 unlink 语义。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="td-nested-events-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def _managed_group(tag):
        return _hook_group(
            "python3 /hooks/{}.py --managed-by topicdock ; exit 0".format(tag)
        )

    def test_event_scoped_removal_only_touches_named_events(self):
        path = self.tmp / "hooks.json"
        foreign_session = {"matcher": "*", "hooks": [_hook_item("echo foreign")]}
        foreign_tool = _hook_item("echo tool")
        managed_session = self._managed_group("session")
        managed_stop = self._managed_group("stop")
        path.write_text(json.dumps({
            "version": 1,
            "extra": True,
            "hooks": {
                "SessionStart": [managed_session, foreign_session],
                "Stop": [managed_stop],
                "PreToolUse": [foreign_tool],
            },
        }), encoding="utf-8")
        self.assertTrue(remove_managed_hooks(path, events=["SessionStart"]))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(_managed_command_count(parsed["hooks"]["SessionStart"], _TD_MARKER), 0)
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["Stop"], [managed_stop])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])
        self.assertTrue(parsed["extra"])
        self.assertTrue(remove_managed_hooks(path), "events=None 仍移除全部受管项")
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("Stop", parsed["hooks"], "剪空的事件键一并移除")
        self.assertEqual(parsed["hooks"]["SessionStart"], [foreign_session])
        self.assertEqual(parsed["hooks"]["PreToolUse"], [foreign_tool])

    def test_events_none_removes_all_and_unlinks_skeleton(self):
        path = self.tmp / "hooks.json"
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [self._managed_group("session")],
                "Stop": [self._managed_group("stop")],
            },
        }), encoding="utf-8")
        self.assertTrue(remove_managed_hooks(path))
        self.assertFalse(path.exists(), "恰为 {version, hooks} 空骨架时应删除文件")

    def test_scoped_removal_without_managed_items_is_noop(self):
        path = self.tmp / "hooks.json"
        foreign_session = {"hooks": [_hook_item("echo foreign")]}
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {"SessionStart": [foreign_session]},
        }), encoding="utf-8")
        before = path.read_bytes()
        self.assertFalse(remove_managed_hooks(path, events=["SessionStart"]))
        self.assertFalse(remove_managed_hooks(path, events=["Nonexistent"]))
        self.assertEqual(path.read_bytes(), before)

    def test_nested_family_still_prunes_empty_groups_and_event_keys(self):
        """嵌套家族既有契约钉（审查要求）：空组与空事件键一律剪除——即使从未
        含受管项（与 settings/flat 家族的保留语义相反），行为保持不变。"""
        path = self.tmp / "hooks.json"
        empty_foreign_group = {"matcher": "*", "hooks": []}
        foreign_tool = _hook_item("echo tool")
        path.write_text(json.dumps({
            "version": 1,
            "hooks": {
                "SessionStart": [dict(empty_foreign_group)],
                "Stop": [],
                "PreToolUse": [foreign_tool],
            },
        }), encoding="utf-8")
        self.assertTrue(
            merge_managed_hooks(path, {"SessionStart": [self._managed_group("m")]})
        )
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed["hooks"]["SessionStart"],
            [self._managed_group("m")],
            "嵌套家族合并剪除先前就为空的组",
        )
        self.assertEqual(parsed["hooks"].get("Stop"), [],
                         "合并只触及目标事件，空事件键此时原样保留")
        self.assertTrue(remove_managed_hooks(path))
        parsed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["hooks"], {"PreToolUse": [foreign_tool]},
                         "嵌套家族卸载剪除空事件键（Stop 被剪，其余键保留）")
        self.assertTrue(path.exists())


class TestInstallContextStopGuard(unittest.TestCase):
    """InstallContext.stop_guard_enabled 尾随关键字字段：默认 True，可覆盖。"""

    @staticmethod
    def _ctx(**overrides):
        from adapters.base import InstallContext

        kwargs = dict(
            dest=None, repo_root="/repo", skill_md="/repo/SKILL.md",
            references_dir="/repo/references", engine_path="/repo/engine.py",
            hook_script_source="/repo/hook.py", template_path="/repo/t.md",
            py_bin="python3", hook_mode="auto", shell="posix",
            notes=[], registry={},
        )
        kwargs.update(overrides)
        return InstallContext(**kwargs)

    def test_defaults_to_true(self):
        self.assertTrue(self._ctx().stop_guard_enabled)

    def test_settable_via_trailing_keyword(self):
        self.assertFalse(self._ctx(stop_guard_enabled=False).stop_guard_enabled)
        self.assertTrue(self._ctx(stop_guard_enabled=True).stop_guard_enabled)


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
        self.assertIn(" || true ; }", command)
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
            for key in ("OPENCODE_SESSION_ID", "CURSOR_AGENT",
                        "CURSOR_CONVERSATION_ID", "TOPICDOCK_SESSION_ID",
                        "TOPICDOCK_CLIENT", "XDG_STATE_HOME", "TOPICDOCK_WATERMARK_DIR",
                        "TOPICDOCK_STOP_GUARD_DIR",
                        "GROK_CURSOR_RULES_ENABLED")
        }
        for key in ("OPENCODE_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID",
                    "TOPICDOCK_SESSION_ID", "TOPICDOCK_CLIENT",
                    "GROK_CURSOR_RULES_ENABLED"):
            os.environ.pop(key, None)
        self.state_home = self.tmp_root / "xdg-state"
        self.watermark_home = self.tmp_root / "watermarks"
        self.stop_guard_home = self.tmp_root / "stop-guards"
        self.state_home.mkdir()
        self.watermark_home.mkdir()
        self.stop_guard_home.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_home)
        os.environ["TOPICDOCK_STOP_GUARD_DIR"] = str(self.stop_guard_home)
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
const pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha";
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
const pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha";
const markerPath = join(stage, "marker.txt");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function writeConfig(hookScript) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript }),
  );
}

function makeCtx(session) {
  const handlers = {};
  mod.setup({
    session: {
      hook(name, fn) { handlers[name] = fn; },
      get: async () => session,
      context: async () => [],
      synthetic: async () => {},
    },
    event: {
      subscribe: () => ({
        [Symbol.asyncIterator]: () => ({ next: () => new Promise(() => {}) }),
      }),
    },
  });
  assert.strictEqual(typeof handlers.prompt, "function", "prompt handler not registered");
  return handlers.prompt;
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


_M3_POINTER = "[TopicDock sync] alpha advanced -> topicdock use alpha"
_M3_NUDGE = "[TopicDock stop-guard] No topic is mounted in this session yet."
_M3_TURN_STAMP = 1700000002.5


def _write_m3_stub(
    stage, name, probe_stdout="", stop_stdout="", stop_sleep=0.0, stop_exit=0
):
    """写 M3 桩钩子脚本（probe/stop-check 合体）：

    argv 追加记录到 calls.log；stop-check stdin 记录到 stdin.log；probe 与
    stop-check 分别按参数输出（sleep/exit 用于超时/失败路径）。
    """
    calls_log = str(stage / "calls.log")
    stdin_log = str(stage / "stdin.log")
    lines = [
        "import json, sys, time",
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''",
        "with open(%r, 'a', encoding='utf-8') as fh:" % calls_log,
        "    fh.write(json.dumps({'cmd': cmd, 'argv': sys.argv[1:]}) + '\\n')",
        "if cmd == 'probe':",
        "    sys.stdout.write(%r)" % (probe_stdout,),
        "else:",
        "    raw = sys.stdin.read()",
        "    with open(%r, 'a', encoding='utf-8') as fh:" % stdin_log,
        "        fh.write(raw.strip() + '\\n')",
    ]
    if stop_sleep:
        lines.append("    time.sleep(%r)" % (stop_sleep,))
    if stop_exit:
        lines.append("    sys.exit(%d)" % stop_exit)
    if stop_stdout:
        lines.append("    sys.stdout.write(%r)" % (stop_stdout,))
    (stage / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


_M3_DELIVERY_DRIVER = r"""
import assert from "node:assert";
import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import mod, {
  appendPointer,
  appendLegacyDelivery,
  attachDeliveryToMessages,
  normalizeBlock,
  parseVersion,
  supportsMetadataDelivery,
  stopGuardDisabledByEnv,
} from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const stage = process.cwd();
const callsLog = join(stage, "calls.log");
const pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha";
const nudge = "[TopicDock stop-guard] No topic is mounted in this session yet.";

function writeConfig(hookScript) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript }),
  );
}
function clearCalls() { try { unlinkSync(callsLog); } catch {} }
function readCalls() {
  if (!existsSync(callsLog)) return [];
  return readFileSync(callsLog, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}
function makeCtx(opts = {}) {
  const handlers = {};
  const calls = { synthetic: [], subscribe: 0 };
  const ctx = {
    app: opts.app,
    location: opts.location,
    session: {
      hook(name, fn) { handlers[name] = fn; },
      async get() { return opts.session || {}; },
      async context() { return []; },
      async synthetic(payload) { calls.synthetic.push(payload); },
    },
    event: {
      subscribe() {
        calls.subscribe += 1;
        return { [Symbol.asyncIterator]: () => ({ next: () => new Promise(() => {}) }) };
      },
    },
  };
  mod.setup(ctx);
  return { ctx, handlers, calls };
}

// ---- pure helpers ----
assert.deepStrictEqual(parseVersion("2.4.4"), [2, 4, 4]);
assert.deepStrictEqual(parseVersion("v2.3.0"), [2, 3, 0]);
assert.strictEqual(parseVersion("abc"), null);
assert.strictEqual(parseVersion("2.x"), null);
assert.strictEqual(parseVersion(undefined), null);
assert.strictEqual(supportsMetadataDelivery("2.3.0"), true);
assert.strictEqual(supportsMetadataDelivery("v2.3.0"), true);
assert.strictEqual(supportsMetadataDelivery("2.4.4"), true);
assert.strictEqual(supportsMetadataDelivery("10.0.0"), true);
assert.strictEqual(supportsMetadataDelivery("2.2.9"), false);
assert.strictEqual(supportsMetadataDelivery("1.9.9"), false);
assert.strictEqual(supportsMetadataDelivery(undefined), false);
assert.strictEqual(supportsMetadataDelivery("abc"), false);
assert.strictEqual(supportsMetadataDelivery("2.x"), false);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "0" }), true);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: " FALSE " }), true);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "off" }), true);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "no" }), true);
assert.strictEqual(stopGuardDisabledByEnv({}), false);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "1" }), false);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "yes" }), false);
assert.strictEqual(stopGuardDisabledByEnv({ TOPICDOCK_STOP_GUARD: "enabled" }), false);
assert.strictEqual(appendLegacyDelivery("p", "ptr", "ndg"), "p\n\nndg\n\nptr");
assert.strictEqual(appendLegacyDelivery("p", "", "ndg"), "p\n\nndg");
assert.strictEqual(appendLegacyDelivery("p", "ptr", ""), "p\n\nptr");
assert.strictEqual(appendLegacyDelivery("p", "x".repeat(601), ""), "p");
assert.strictEqual(appendLegacyDelivery("p", "", "n".repeat(601)), "p");
assert.strictEqual(normalizeBlock("  x  "), "x");
assert.strictEqual(normalizeBlock("x".repeat(600)), "x".repeat(600));
assert.strictEqual(normalizeBlock("x".repeat(601)), "");
assert.strictEqual(normalizeBlock("   "), "");
assert.strictEqual(appendPointer("hello", ""), "hello");

// (a) semver >= 2.3.0 -> metadata-only delivery, prompt.text byte-identical
writeConfig(join(stage, "stub_hook_both.py"));
clearCalls();
let env = makeCtx({ app: { version: "2.4.4" }, location: { directory: "/proj" } });
let event = { sessionID: "ses-a", prompt: { text: "hello" }, metadata: { keep: 1 } };
const promptObj = event.prompt;
await env.handlers.prompt(event);
assert.strictEqual(event.prompt, promptObj);
assert.strictEqual(event.prompt.text, "hello");
assert.strictEqual(event.metadata.keep, 1);
assert.strictEqual(event.metadata.topicdock_pointer, pointer);
assert.strictEqual(event.metadata.topicdock_nudge, nudge);
let calls = readCalls();
assert.strictEqual(calls.length, 1);
assert.strictEqual(calls[0].cmd, "probe");
assert.deepStrictEqual(calls[0].argv, [
  "probe", "--session-id", "ses-a", "--client", "opencode",
  "--stamp-turn", "--format", "json",
]);

// "v2.3.0" (leading v) also metadata path; pointer-only probe omits nudge key
writeConfig(join(stage, "stub_hook_pointer.py"));
clearCalls();
env = makeCtx({ app: { version: "v2.3.0" } });
event = { sessionID: "ses-b", prompt: { text: "hi" } };
await env.handlers.prompt(event);
assert.strictEqual(event.prompt.text, "hi");
assert.strictEqual(event.metadata.topicdock_pointer, pointer);
assert.strictEqual("topicdock_nudge" in event.metadata, false);
assert.deepStrictEqual(readCalls()[0].argv, [
  "probe", "--session-id", "ses-b", "--client", "opencode",
  "--stamp-turn", "--format", "json",
]);

// (b) < 2.3.0 / missing ctx.app / unparseable version -> legacy prompt.text append
for (const version of ["2.2.7", null, "abc", "2.x"]) {
  writeConfig(join(stage, "stub_hook_both.py"));
  clearCalls();
  const app = version === null ? undefined : { version };
  const legacyEnv = makeCtx({ app });
  const legacyEvent = { sessionID: "ses-legacy", prompt: { text: "hello" } };
  await legacyEnv.handlers.prompt(legacyEvent);
  assert.strictEqual(
    legacyEvent.prompt.text,
    "hello\n\n" + nudge + "\n\n" + pointer,
    "legacy append for version " + String(version),
  );
  assert.strictEqual(
    legacyEvent.metadata,
    undefined,
    "legacy path must not write metadata: " + String(version),
  );
  assert.deepStrictEqual(readCalls()[0].argv, [
    "probe", "--session-id", "ses-legacy", "--client", "opencode",
    "--stamp-turn", "--format", "json",
  ]);
}

// legacy raw (non-JSON) probe stdout tolerance vs metadata-path strict JSON
writeConfig(join(stage, "stub_hook_raw.py"));
env = makeCtx({ app: { version: "2.2.7" } });
event = { sessionID: "ses-raw", prompt: { text: "hello" } };
await env.handlers.prompt(event);
assert.strictEqual(event.prompt.text, "hello\n\n" + pointer);
env = makeCtx({ app: { version: "2.4.4" } });
event = { sessionID: "ses-raw2", prompt: { text: "hello" } };
await env.handlers.prompt(event);
assert.strictEqual(event.prompt.text, "hello");
assert.strictEqual(event.metadata, undefined);

// empty probe stdout -> event untouched
writeConfig(join(stage, "stub_hook_empty.py"));
env = makeCtx({ app: { version: "2.4.4" } });
event = { sessionID: "ses-empty", prompt: { text: "keep" }, metadata: { a: 1 } };
await env.handlers.prompt(event);
assert.strictEqual(event.prompt.text, "keep");
assert.deepStrictEqual(event.metadata, { a: 1 });

// subagent skip on metadata path (no probe, no metadata, no prompt mutation)
clearCalls();
env = makeCtx({ app: { version: "2.4.4" }, session: { parentID: "ses-parent" } });
event = { sessionID: "ses-sub", prompt: { text: "sub" } };
await env.handlers.prompt(event);
assert.strictEqual(readCalls().length, 0);
assert.strictEqual(event.prompt.text, "sub");
assert.strictEqual(event.metadata, undefined);

// context hook: shallow copies, all three content forms, exact full-value dedup
writeConfig(join(stage, "stub_hook_both.py"));
env = makeCtx({ app: { version: "2.4.4" } });
clearCalls();
const srcStringContent = {
  role: "user",
  content: "hi",
  metadata: { topicdock_pointer: pointer, topicdock_nudge: nudge },
};
const srcArrayContent = {
  role: "user",
  content: [{ type: "text", text: "hi" }],
  metadata: { topicdock_pointer: pointer },
};
const srcArrayParts = {
  role: "user",
  parts: [{ type: "text", text: "hi" }],
  metadata: { topicdock_pointer: pointer },
};
const srcDedupFull = {
  role: "user",
  content: "hi\n\n" + pointer,
  metadata: { topicdock_pointer: pointer, topicdock_nudge: nudge },
};
const srcPartial = {
  role: "user",
  content: "I quoted [TopicDock sync] before",
  metadata: { topicdock_pointer: pointer },
};
const srcOversized = {
  role: "user",
  content: "hi",
  metadata: { topicdock_pointer: "z".repeat(601) },
};
const srcAssistant = {
  role: "assistant",
  content: "hi",
  metadata: { topicdock_pointer: pointer },
};
const srcArrayDedup = {
  role: "user",
  content: [{ type: "text", text: pointer }],
  metadata: { topicdock_pointer: pointer, topicdock_nudge: nudge },
};
const messages = [
  srcStringContent,
  srcArrayContent,
  srcArrayParts,
  srcDedupFull,
  srcPartial,
  srcOversized,
  srcAssistant,
  srcArrayDedup,
];
const originalArray = messages.slice();
const contextEvent = { messages };
await env.handlers.context(contextEvent);
const out = contextEvent.messages;
assert.notStrictEqual(out, messages);
assert.strictEqual(readCalls().length, 0, "context hook must not spawn a subprocess");
assert.deepStrictEqual(messages, originalArray, "source array must not be mutated");
assert.strictEqual(srcArrayContent.content.length, 1);
assert.strictEqual(srcArrayParts.parts.length, 1);
assert.strictEqual(srcStringContent.content, "hi");
assert.strictEqual(srcDedupFull.content, "hi\n\n" + pointer);
assert.strictEqual(srcStringContent.metadata.topicdock_pointer, pointer);
assert.strictEqual(out[0].content, "hi\n\n" + pointer + "\n\n" + nudge);
assert.notStrictEqual(out[0], srcStringContent);
assert.deepStrictEqual(out[1].content, [
  { type: "text", text: "hi" },
  { type: "text", text: "\n\n" + pointer },
]);
assert.notStrictEqual(out[1].content, srcArrayContent.content);
assert.deepStrictEqual(out[2].parts, [
  { type: "text", text: "hi" },
  { type: "text", text: "\n\n" + pointer },
]);
assert.notStrictEqual(out[2].parts, srcArrayParts.parts);
assert.strictEqual(out[3].content, "hi\n\n" + pointer + "\n\n" + nudge);
assert.strictEqual(out[4].content, "I quoted [TopicDock sync] before\n\n" + pointer);
assert.strictEqual(out[5], srcOversized);
assert.strictEqual(out[6], srcAssistant);
assert.deepStrictEqual(out[7].content, [
  { type: "text", text: pointer },
  { type: "text", text: "\n\n" + nudge },
]);

// pure helper: unchanged messages return same reference; non-array passthrough
const unchangedMessages = [
  { role: "user", content: "x\n\n" + pointer, metadata: { topicdock_pointer: pointer } },
  { role: "assistant", content: "y" },
];
assert.strictEqual(attachDeliveryToMessages(unchangedMessages), unchangedMessages);
assert.strictEqual(attachDeliveryToMessages("not-array"), "not-array");

// integration: metadata written by prompt hook feeds the context attach
const integEnv = makeCtx({ app: { version: "2.4.4" } });
const promptEv = { sessionID: "ses-integ", prompt: { text: "do it" } };
await integEnv.handlers.prompt(promptEv);
const userMsg = { role: "user", content: "do it", metadata: { ...promptEv.metadata } };
const contextEv = { messages: [userMsg] };
await integEnv.handlers.context(contextEv);
assert.strictEqual(contextEv.messages[0].content, "do it\n\n" + pointer + "\n\n" + nudge);
assert.strictEqual(userMsg.content, "do it");

console.log("M3_DELIVERY_OK");
"""

_M3_STOP_GUARD_DRIVER = r"""
import assert from "node:assert";
import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import mod from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const stage = process.cwd();
const callsLog = join(stage, "calls.log");
const stdinLog = join(stage, "stdin.log");
const pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(predicate, timeoutMs = 3000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (predicate()) return true;
    await sleep(20);
  }
  return predicate();
}

function writeConfig(hookScript, extra = {}) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript, ...extra }),
  );
}
function clearLogs() {
  for (const p of [callsLog, stdinLog]) { try { unlinkSync(p); } catch {} }
}
function readLines(path) {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8").split("\n").filter((line) => line.trim() !== "");
}
function readCalls() { return readLines(callsLog).map((line) => JSON.parse(line)); }
function readStdinPayloads() { return readLines(stdinLog).map((line) => JSON.parse(line)); }
function stopCalls() { return readCalls().filter((c) => c.cmd === "stop-check"); }
function probeCalls() { return readCalls().filter((c) => c.cmd === "probe"); }

function makeSubscription() {
  const queue = [];
  let pending = null;
  let closed = false;
  const iterable = {
    [Symbol.asyncIterator]() {
      return {
        next() {
          if (queue.length) return Promise.resolve({ value: queue.shift(), done: false });
          if (closed) return Promise.resolve({ value: undefined, done: true });
          return new Promise((resolve) => { pending = resolve; });
        },
        return() {
          closed = true;
          if (pending) {
            const r = pending;
            pending = null;
            r({ value: undefined, done: true });
          }
          return Promise.resolve({ value: undefined, done: true });
        },
      };
    },
  };
  return {
    iterable,
    push(event) {
      if (closed) return;
      if (pending) {
        const r = pending;
        pending = null;
        r({ value: event, done: false });
      } else {
        queue.push(event);
      }
    },
  };
}

function makeCtx(opts = {}) {
  const handlers = {};
  const calls = {
    hookNames: [],
    synthetic: [],
    syntheticAt: [],
    subscribeArgs: [],
    contextCalls: 0,
    getCalls: 0,
  };
  let sub = null;
  const session = opts.session || {};
  const sessionApi = {
    hook(name, fn) {
      calls.hookNames.push(name);
      if (opts.throwOn === name) throw new Error("hook unsupported: " + name);
      handlers[name] = fn;
    },
    async context() {
      calls.contextCalls += 1;
      return typeof opts.messages === "function" ? opts.messages() : (opts.messages || []);
    },
    async synthetic(payload) {
      calls.syntheticAt.push(Date.now());
      if (opts.syntheticThrows) throw new Error("synthetic failed");
      calls.synthetic.push(payload);
    },
  };
  if (opts.getMode !== "missing") {
    sessionApi.get = async () => {
      calls.getCalls += 1;
      if (opts.getMode === "reject") throw new Error("session lookup failed");
      if (opts.getMode === "null") return null;
      if (opts.getMode === "undefined") return undefined;
      return session;
    };
  }
  const ctx = {
    app: opts.app === undefined ? { version: "2.4.4" } : opts.app,
    location: opts.location,
    session: sessionApi,
    event: {
      subscribe(args) {
        calls.subscribeArgs.push(args);
        sub = makeSubscription();
        return sub.iterable;
      },
    },
  };
  const cleanup = mod.setup(ctx);
  return {
    ctx, handlers, calls, cleanup,
    pushEvent(event) {
      assert.ok(sub, "event.subscribe was not registered");
      sub.push(event);
    },
  };
}

// Surface B: Session.Message.Info records (type discriminator, assistant
// parts in `content`, snapshot.files). Mirrors production session.context().
function userMsg(id, text, metadata) {
  return { type: "user", id, content: text, metadata: metadata || {} };
}
function syntheticMsg(id, text, metadata) {
  return {
    type: "synthetic",
    id,
    content: text,
    metadata: metadata || { topicdock_stop_guard: true },
  };
}
function assistantMsg(id, text, opts = {}) {
  const content = [];
  if (text) content.push({ type: "text", text });
  if (opts.reasoning) content.push({ type: "reasoning", text: opts.reasoning });
  for (let i = 0; i < (opts.tools || 0); i += 1) content.push({ type: "tool", name: "bash" });
  return { type: "assistant", id, content, snapshot: { files: opts.files || [] } };
}

// S1: dual registration + dual fire dedup + synthetic payload + follow-up new key
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
let messages = [
  userMsg("u1", "do work"),
  assistantMsg("a1", "done", { reasoning: "thinking", tools: 2, files: ["a.js", "b.js"] }),
];
let env = makeCtx({ location: { directory: "/proj" }, messages: () => messages });
assert.deepStrictEqual(env.calls.hookNames, ["prompt", "context", "experimental.idle"]);
assert.strictEqual(env.calls.subscribeArgs.length, 1);
assert.deepStrictEqual(env.calls.subscribeArgs[0].types, ["session.execution.succeeded"]);
assert.strictEqual(typeof env.calls.subscribeArgs[0].signal.aborted, "boolean");
assert.strictEqual(env.calls.subscribeArgs[0].signal.aborted, false);
assert.strictEqual(typeof env.cleanup, "function");

let promptEv = { sessionID: "ses-1", prompt: { text: "do work" } };
await env.handlers.prompt(promptEv);
assert.strictEqual(promptEv.prompt.text, "do work");
assert.strictEqual(promptEv.metadata.topicdock_pointer, pointer);
clearLogs();

await env.handlers["experimental.idle"]({ sessionID: "ses-1" });
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(env.calls.synthetic.length, 1);
const syn = env.calls.synthetic[0];
assert.strictEqual(syn.sessionID, "ses-1");
assert.strictEqual(syn.resume, true);
assert.strictEqual(syn.metadata.topicdock_stop_guard, true);
assert.strictEqual(syn.description, "TopicDock: 检查是否需要保存本轮进展");
assert.ok(syn.text.includes("[TopicDock stop-guard]"));
assert.match(syn.id, /^topicdock-stop-guard-[0-9a-f]{24}$/);
const firstSyntheticId = syn.id;
assert.deepStrictEqual(stopCalls()[0].argv, [
  "stop-check", "--session-id", "ses-1", "--client", "opencode", "--stdin",
]);
const s1Payload = readStdinPayloads()[0];
assert.strictEqual(s1Payload.stop_hook_active, false);
assert.strictEqual(s1Payload.turn_files_changed, 2);
assert.strictEqual(s1Payload.turn_tool_calls, 2);
assert.ok(s1Payload.last_assistant_message.includes("done"));
assert.ok(s1Payload.last_assistant_message.includes("thinking"));
assert.strictEqual(s1Payload.turn_started_at, 1700000002.5);
assert.strictEqual(s1Payload.session_id, "ses-1");
assert.ok(!("background_tasks" in s1Payload));

// idle again, same assistant message -> dedup
await env.handlers["experimental.idle"]({ sessionID: "ses-1" });
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(env.calls.synthetic.length, 1);

// succeeded same assistant message -> dedup (dual-path -> one stop-check + one synthetic)
env.pushEvent({ id: "evt_1", sessionID: "ses-1", location: { directory: "/proj" } });
await sleep(300);
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(env.calls.synthetic.length, 1);

// follow-up turn with NEW lastAssistantMessageID -> stop-check runs AGAIN
messages = [
  userMsg("u1", "do work"),
  assistantMsg("a1", "done", { reasoning: "thinking", tools: 2, files: ["a.js", "b.js"] }),
  syntheticMsg("u-syn", syn.text),
  assistantMsg("a2", "saved", { tools: 0, files: [] }),
];
clearLogs();
await env.handlers["experimental.idle"]({ sessionID: "ses-1" });
assert.strictEqual(stopCalls().length, 1, "follow-up turn must re-run stop-check");
assert.strictEqual(env.calls.synthetic.length, 2);
const followPayload = readStdinPayloads()[0];
assert.strictEqual(followPayload.stop_hook_active, true);
assert.strictEqual(followPayload.last_assistant_message, "saved");
assert.strictEqual(followPayload.turn_files_changed, 0);
assert.strictEqual(followPayload.turn_tool_calls, 0);
assert.notStrictEqual(env.calls.synthetic[1].id, firstSyntheticId);
assert.match(env.calls.synthetic[1].id, /^topicdock-stop-guard-[0-9a-f]{24}$/);

// S1b: multi-assistant-record turn aggregation (tools summed, files unioned,
// last_assistant_message from the FINAL assistant record only)
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const aggMessages = [
  userMsg("u1", "refactor"),
  assistantMsg("m1", "step 1", { tools: 1, files: ["a.js", "b.js"] }),
  assistantMsg("m2", "step 2", { tools: 2, files: { "b.js": true, "c.js": true } }),
  assistantMsg("m3", "done", {}),
];
env = makeCtx({ messages: () => aggMessages });
await env.handlers.prompt({ sessionID: "ses-agg", prompt: { text: "refactor" } });
clearLogs();
await env.handlers["experimental.idle"]({ sessionID: "ses-agg" });
assert.strictEqual(stopCalls().length, 1);
const aggPayload = readStdinPayloads()[0];
assert.strictEqual(aggPayload.turn_tool_calls, 3, "tool calls must sum across assistant steps");
assert.strictEqual(aggPayload.turn_files_changed, 3, "snapshot.files must union across assistant steps");
assert.strictEqual(aggPayload.last_assistant_message, "done");
assert.strictEqual(aggPayload.stop_hook_active, false);

// S1c: tolerant legacy role/parts fallback when `type`/`content` are absent
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const legacyRoleMessages = [
  { role: "user", id: "l-u1", content: "hi", metadata: {} },
  {
    role: "assistant",
    id: "l-a1",
    parts: [{ type: "tool" }, { type: "text", text: "legacy done" }],
    snapshot: { files: ["legacy.js"] },
  },
];
env = makeCtx({ messages: () => legacyRoleMessages });
await env.handlers.prompt({ sessionID: "ses-legacy", prompt: { text: "hi" } });
clearLogs();
await env.handlers["experimental.idle"]({ sessionID: "ses-legacy" });
assert.strictEqual(stopCalls().length, 1);
const legacyPayload = readStdinPayloads()[0];
assert.strictEqual(legacyPayload.turn_tool_calls, 1);
assert.strictEqual(legacyPayload.turn_files_changed, 1);
assert.strictEqual(legacyPayload.last_assistant_message, "legacy done");
assert.strictEqual(legacyPayload.stop_hook_active, false);
clearLogs();
const legacyMarkerMessages = [
  { role: "user", id: "l-u2", content: "[TopicDock stop-guard]", metadata: { topicdock_stop_guard: true } },
  { role: "assistant", id: "l-a2", parts: [{ type: "text", text: "ok" }], snapshot: { files: [] } },
];
env = makeCtx({ messages: () => legacyMarkerMessages });
await env.handlers["experimental.idle"]({ sessionID: "ses-legacy2" });
assert.strictEqual(readStdinPayloads()[0].stop_hook_active, true);

// synthetic id is deterministic across plugin instances for the same dedup key
writeConfig(join(stage, "stub_hook_resume.py"));
const detMessages = [userMsg("u1", "hi"), assistantMsg("a1", "done")];
const det1 = makeCtx({ messages: () => detMessages });
await det1.handlers.prompt({ sessionID: "ses-det", prompt: { text: "hi" } });
await det1.handlers["experimental.idle"]({ sessionID: "ses-det" });
const det2 = makeCtx({ messages: () => detMessages });
await det2.handlers.prompt({ sessionID: "ses-det", prompt: { text: "hi" } });
await det2.handlers["experimental.idle"]({ sessionID: "ses-det" });
assert.strictEqual(det1.calls.synthetic.length, 1);
assert.strictEqual(det2.calls.synthetic.length, 1, "state must be per plugin instance");
assert.strictEqual(det1.calls.synthetic[0].id, det2.calls.synthetic[0].id);

// S2: only-succeeded fallback + ~150ms yield + idle-after-succeeded dedup
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const s2Messages = [userMsg("u1", "hi"), assistantMsg("b1", "done", { tools: 1, files: ["x.js"] })];
env = makeCtx({ location: { directory: "/proj" }, messages: () => s2Messages });
await env.handlers.prompt({ sessionID: "ses-2", prompt: { text: "hi" } });
clearLogs();
const t0 = Date.now();
env.pushEvent({ id: "evt_2", sessionID: "ses-2", location: { directory: "/proj" } });
assert.ok(await waitFor(() => env.calls.synthetic.length === 1), "succeeded-only fallback must fire");
assert.strictEqual(stopCalls().length, 1);
const yieldElapsed = env.calls.syntheticAt[0] - t0;
assert.ok(yieldElapsed >= 140, "150ms yield must elapse before stop-check (actual " + yieldElapsed + "ms)");
assert.strictEqual(env.calls.synthetic[0].sessionID, "ses-2");
await sleep(120);
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(env.calls.synthetic.length, 1);
await env.handlers["experimental.idle"]({ sessionID: "ses-2" });
assert.strictEqual(stopCalls().length, 1, "idle after succeeded must dedup");
assert.strictEqual(env.calls.synthetic.length, 1);

// S3: experimental.idle registration throwing leaves the plugin functional
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const s3Messages = [userMsg("u1", "hi"), assistantMsg("c1", "done", {})];
env = makeCtx({ throwOn: "experimental.idle", location: { directory: "/proj" }, messages: () => s3Messages });
assert.strictEqual(env.handlers["experimental.idle"], undefined);
assert.strictEqual(typeof env.handlers.prompt, "function");
assert.strictEqual(typeof env.handlers.context, "function");
assert.strictEqual(env.calls.subscribeArgs.length, 1);
const p3 = { sessionID: "ses-3", prompt: { text: "hi" } };
await env.handlers.prompt(p3);
assert.strictEqual(p3.metadata.topicdock_pointer, pointer);
clearLogs();
env.pushEvent({ id: "evt_3", sessionID: "ses-3", location: { directory: "/proj" } });
assert.ok(await waitFor(() => env.calls.synthetic.length === 1));
assert.strictEqual(stopCalls().length, 1);

// S4: cleanup aborts the subscription and leaves both handlers inert
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
env = makeCtx({ location: { directory: "/proj" }, messages: () => s3Messages });
const signal4 = env.calls.subscribeArgs[0].signal;
assert.strictEqual(signal4.aborted, false);
env.cleanup();
assert.strictEqual(signal4.aborted, true, "cleanup must abort the subscription controller");
clearLogs();
env.pushEvent({ id: "evt_4", sessionID: "ses-4", location: { directory: "/proj" } });
await sleep(350);
await env.handlers["experimental.idle"]({ sessionID: "ses-4" });
assert.strictEqual(stopCalls().length, 0, "cleanup must leave both handlers inert");
assert.strictEqual(env.calls.synthetic.length, 0);

// S5: location mismatch skips; missing location on either side matches
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
env = makeCtx({ location: { directory: "/proj-a" }, messages: () => s3Messages });
env.pushEvent({ id: "evt_5", sessionID: "ses-5", location: { directory: "/proj-b" } });
await sleep(300);
assert.strictEqual(stopCalls().length, 0, "location mismatch must skip stop-check");
assert.strictEqual(env.calls.synthetic.length, 0);
env = makeCtx({ location: undefined, messages: () => s3Messages });
clearLogs();
env.pushEvent({ id: "evt_5b", sessionID: "ses-5b", location: { directory: "/proj-b" } });
assert.ok(await waitFor(() => stopCalls().length === 1));
env = makeCtx({ location: { directory: "/proj-a" }, messages: () => s3Messages });
clearLogs();
env.pushEvent({ id: "evt_5c", sessionID: "ses-5c" });
assert.ok(await waitFor(() => stopCalls().length === 1));

// S6: newer-user-message race after the 150ms yield cancels stop-check
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
let raceMessages = [userMsg("u1", "hi"), assistantMsg("r1", "done", {})];
env = makeCtx({ location: { directory: "/proj" }, messages: () => raceMessages });
env.pushEvent({ id: "evt_6", sessionID: "ses-6", location: { directory: "/proj" } });
await sleep(50);
raceMessages = [
  userMsg("u1", "hi"),
  assistantMsg("r1", "done", {}),
  userMsg("u2", "newer prompt", {}),
];
await sleep(350);
assert.strictEqual(stopCalls().length, 0, "newer user message must cancel stop-check");
assert.strictEqual(env.calls.synthetic.length, 0);

// trailing synthetic record after assistant does NOT count as a race
const synthAfterMessages = [
  userMsg("u1", "hi"),
  assistantMsg("r2", "done", {}),
  syntheticMsg("u-syn", "[TopicDock stop-guard] ..."),
];
env = makeCtx({ location: { directory: "/proj" }, messages: () => synthAfterMessages });
clearLogs();
env.pushEvent({ id: "evt_6b", sessionID: "ses-6b", location: { directory: "/proj" } });
assert.ok(await waitFor(() => env.calls.synthetic.length === 1));
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(readStdinPayloads()[0].stop_hook_active, true);

// S7: action none / empty / unparsable / fail / slow -> no synthetic, key marked handled
for (const [stub, label] of [
  ["stub_hook_none.py", "none"],
  ["stub_hook_empty.py", "empty"],
  ["stub_hook_badjson.py", "badjson"],
  ["stub_hook_fail.py", "fail"],
  ["stub_hook_slow.py", "slow"],
]) {
  writeConfig(join(stage, stub));
  clearLogs();
  const stubMessages = [userMsg("u1", "hi"), assistantMsg("n-" + label, "done", {})];
  env = makeCtx({ messages: () => stubMessages });
  const started = Date.now();
  await env.handlers["experimental.idle"]({ sessionID: "ses-" + label });
  const elapsed = Date.now() - started;
  assert.strictEqual(stopCalls().length, 1, label + " must invoke stop-check once");
  assert.strictEqual(env.calls.synthetic.length, 0, label + " must not emit synthetic");
  if (label === "slow") {
    assert.ok(elapsed >= 400 && elapsed < 1800, "slow stop-check must bound near 500ms (actual " + elapsed + "ms)");
  }
  await env.handlers["experimental.idle"]({ sessionID: "ses-" + label });
  assert.strictEqual(stopCalls().length, 1, label + " dedup key must be marked handled");
}

// S8: synthetic failure never throws out of the handler
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
env = makeCtx({
  syntheticThrows: true,
  messages: () => [userMsg("u1", "hi"), assistantMsg("sf1", "done", {})],
});
await env.handlers["experimental.idle"]({ sessionID: "ses-sf" });
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(env.calls.syntheticAt.length, 1);
assert.strictEqual(env.calls.synthetic.length, 0);

// S9: subagent skip on both paths
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
env = makeCtx({
  session: { parentID: "ses-parent" },
  messages: () => [userMsg("u1", "hi"), assistantMsg("sa1", "done", {})],
});
await env.handlers["experimental.idle"]({ sessionID: "ses-sub" });
assert.strictEqual(stopCalls().length, 0);
assert.strictEqual(env.calls.synthetic.length, 0);
env.pushEvent({ id: "evt_9", sessionID: "ses-sub", location: { directory: "/proj" } });
await sleep(300);
assert.strictEqual(stopCalls().length, 0);

// S10: idle payload tolerates event.data.sessionID and passes background/busy flag through
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
env = makeCtx({ messages: () => [userMsg("u1", "hi"), assistantMsg("bg1", "done", {})] });
await env.handlers["experimental.idle"]({ data: { sessionID: "ses-bg", busy: true } });
assert.strictEqual(stopCalls().length, 1);
assert.strictEqual(readStdinPayloads()[0].background_tasks, true);

// S12: unknown parentage (get rejects / resolves null/undefined / absent) fails
// open on BOTH the prompt and turn-end paths
for (const mode of ["reject", "null", "undefined", "missing"]) {
  writeConfig(join(stage, "stub_hook_resume.py"));
  clearLogs();
  env = makeCtx({
    getMode: mode,
    location: { directory: "/proj" },
    messages: () => [userMsg("u1", "hi"), assistantMsg("g1", "done", {})],
  });
  const promptEv2 = { sessionID: "ses-get-" + mode, prompt: { text: "untouched" } };
  await env.handlers.prompt(promptEv2);
  assert.strictEqual(probeCalls().length, 0, mode + ": prompt must skip on unknown parentage");
  assert.strictEqual(promptEv2.prompt.text, "untouched");
  assert.strictEqual(promptEv2.metadata, undefined);
  await env.handlers["experimental.idle"]({ sessionID: "ses-get-" + mode });
  env.pushEvent({ id: "evt_get_" + mode, sessionID: "ses-get-" + mode, location: { directory: "/proj" } });
  await sleep(300);
  assert.strictEqual(stopCalls().length, 0, mode + ": no turn-end stop-check on unknown parentage");
  assert.strictEqual(env.calls.synthetic.length, 0);
  assert.strictEqual(env.calls.contextCalls, 0, "no context read before parentage is proven");
}

// S11: TOPICDOCK_STOP_GUARD=0 -> no --stamp-turn, no turn-end stop-check; sync pointer still delivered
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const prevKill = process.env.TOPICDOCK_STOP_GUARD;
process.env.TOPICDOCK_STOP_GUARD = "0";
env = makeCtx({
  location: { directory: "/proj" },
  messages: () => [userMsg("u1", "hi"), assistantMsg("ks1", "done", {})],
});
const ksPrompt = { sessionID: "ses-ks", prompt: { text: "hi" } };
await env.handlers.prompt(ksPrompt);
assert.strictEqual(ksPrompt.prompt.text, "hi");
assert.strictEqual(ksPrompt.metadata.topicdock_pointer, pointer);
assert.strictEqual(ksPrompt.metadata.topicdock_nudge, "[TopicDock stop-guard] No topic is mounted in this session yet.");
assert.deepStrictEqual(probeCalls()[0].argv, [
  "probe", "--session-id", "ses-ks", "--client", "opencode", "--format", "json",
]);
clearLogs();
await env.handlers["experimental.idle"]({ sessionID: "ses-ks" });
env.pushEvent({ id: "evt_ks", sessionID: "ses-ks", location: { directory: "/proj" } });
await sleep(300);
assert.strictEqual(stopCalls().length, 0);
assert.strictEqual(env.calls.synthetic.length, 0);
if (prevKill === undefined) delete process.env.TOPICDOCK_STOP_GUARD;
else process.env.TOPICDOCK_STOP_GUARD = prevKill;

console.log("M3_STOP_GUARD_OK");
"""

_M3_CONFIG_FALSE_DRIVER = r"""
import assert from "node:assert";
import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import mod from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const stage = process.cwd();
const callsLog = join(stage, "calls.log");
const pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha";
const nudge = "[TopicDock stop-guard] No topic is mounted in this session yet.";

function writeConfig(hookScript, extra = {}) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript, ...extra }),
  );
}
function clearCalls() { try { unlinkSync(callsLog); } catch {} }
function readCalls() {
  if (!existsSync(callsLog)) return [];
  return readFileSync(callsLog, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}
function makeCtx() {
  const handlers = {};
  const calls = { hookNames: [], synthetic: [], subscribeArgs: [] };
  const ctx = {
    app: { version: "2.4.4" },
    location: { directory: "/proj" },
    session: {
      hook(name, fn) { calls.hookNames.push(name); handlers[name] = fn; },
      async get() { return {}; },
      async context() { return []; },
      async synthetic(payload) { calls.synthetic.push(payload); },
    },
    event: {
      subscribe(args) {
        calls.subscribeArgs.push(args);
        return { [Symbol.asyncIterator]: () => ({ next: () => new Promise(() => {}) }) };
      },
    },
  };
  const cleanup = mod.setup(ctx);
  return { ctx, handlers, calls, cleanup };
}

// plugin-config.json stop_guard: false -> no turn-end registration, no --stamp-turn
writeConfig(join(stage, "stub_hook_both.py"), { stop_guard: false });
clearCalls();
let env = makeCtx();
assert.deepStrictEqual(env.calls.hookNames, ["prompt", "context"]);
assert.strictEqual(env.calls.subscribeArgs.length, 0, "stop_guard=false must not subscribe");
assert.strictEqual(typeof env.cleanup, "function");
env.cleanup();
let event = { sessionID: "ses-cfg", prompt: { text: "hi" } };
await env.handlers.prompt(event);
assert.strictEqual(event.prompt.text, "hi");
assert.strictEqual(event.metadata.topicdock_pointer, pointer);
assert.strictEqual(event.metadata.topicdock_nudge, nudge);
assert.deepStrictEqual(readCalls()[0].argv, [
  "probe", "--session-id", "ses-cfg", "--client", "opencode", "--format", "json",
]);

// tolerant read: ONLY literal boolean false disables; string "false" keeps guard on
writeConfig(join(stage, "stub_hook_both.py"), { stop_guard: "false" });
clearCalls();
env = makeCtx();
assert.ok(env.calls.hookNames.includes("experimental.idle"));
assert.strictEqual(env.calls.subscribeArgs.length, 1);
event = { sessionID: "ses-cfg2", prompt: { text: "hi" } };
await env.handlers.prompt(event);
assert.deepStrictEqual(readCalls()[0].argv, [
  "probe", "--session-id", "ses-cfg2", "--client", "opencode", "--stamp-turn", "--format", "json",
]);

console.log("M3_CONFIG_FALSE_OK");
"""

_M1_TELEMETRY_DRIVER = r"""
import assert from "node:assert";
import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import mod from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const stage = process.cwd();
const callsLog = join(stage, "calls.log");
const stdinLog = join(stage, "stdin.log");

function writeConfig(hookScript, extra = {}) {
  writeFileSync(
    join(stage, "plugin", "plugin-config.json"),
    JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript, ...extra }),
  );
}
function clearLogs() {
  for (const p of [callsLog, stdinLog]) { try { unlinkSync(p); } catch {} }
}
function readLines(path) {
  if (!existsSync(path)) return [];
  return readFileSync(path, "utf8").split("\n").filter((line) => line.trim() !== "");
}
function readStdinPayloads() { return readLines(stdinLog).map((line) => JSON.parse(line)); }

function makeCtx(opts = {}) {
  const handlers = {};
  const calls = { synthetic: [] };
  const ctx = {
    app: { version: "2.4.4" },
    location: opts.location,
    session: {
      hook(name, fn) { handlers[name] = fn; },
      async get() { return {}; },
      async context() {
        return typeof opts.messages === "function" ? opts.messages() : (opts.messages || []);
      },
      async synthetic(payload) { calls.synthetic.push(payload); },
    },
    event: {
      subscribe() {
        return { [Symbol.asyncIterator]: () => ({ next: () => new Promise(() => {}) }) };
      },
    },
  };
  mod.setup(ctx);
  return { handlers, calls };
}

// Surface B helpers: explicit-metadata synthetic + edit tool parts.
function userMsg(id, text, metadata) {
  return { type: "user", id, content: text, metadata: metadata || {} };
}
function syntheticMsg(id, text, metadata) {
  return { type: "synthetic", id, content: text, metadata: metadata || {} };
}
function namedTool(name) {
  return { type: "tool", name, state: { status: "completed", input: {} } };
}
function assistantMsg(id, text, opts = {}) {
  const content = [];
  if (text) content.push({ type: "text", text });
  for (let i = 0; i < (opts.tools || 0); i += 1) {
    content.push({ type: "tool", name: "bash" });
  }
  for (const spec of opts.editParts || []) {
    content.push({
      type: "tool",
      name: spec.name || "edit",
      state: {
        status: spec.status === undefined ? "pending" : spec.status,
        input: spec.patchText
          ? { patchText: spec.patchText }
          : (spec.input || { path: spec.path }),
      },
    });
  }
  if (opts.rawParts) content.push(...opts.rawParts);
  return { type: "assistant", id, content, snapshot: { files: opts.files || [] } };
}

const PROJ_LOCATION = {
  directory: "/proj",
  project: { id: "p", directory: "/proj", canonical: "/proj" },
};

// S-B1 (AC1): a non-guard subagent synthetic must NOT truncate the turn.
writeConfig(join(stage, "stub_hook_resume.py"));
clearLogs();
const sb1Messages = [
  userMsg("u1", "do work"),
  assistantMsg("a1", "working", { tools: 7, editParts: [{ path: "/ext/a.md" }] }),
  syntheticMsg("s-sub", "subagent completed", {
    source: "subagent", childID: "ses-x", agent: "build", state: "completed",
  }),
  assistantMsg("a2", "more work", { tools: 2, editParts: [{ path: "/ext/b.md" }] }),
];
let env = makeCtx({ location: PROJ_LOCATION, messages: () => sb1Messages });
await env.handlers["experimental.idle"]({ sessionID: "sb1" });
let payloads = readStdinPayloads();
assert.strictEqual(payloads.length, 1);
assert.strictEqual(
  payloads[0].turn_tool_calls, 11,
  "S-B1: tool calls must span records past the subagent synthetic",
);
assert.strictEqual(
  payloads[0].turn_files_changed, 2,
  "S-B1: out-of-snapshot edit parts must count",
);
assert.strictEqual(payloads[0].stop_hook_active, false, "S-B1: no rescue in progress");

// S-B2 (AC2a/2b/2d): same-path dedup, error/failed skip, non-edit tools +0.
clearLogs();
const sb2Messages = [
  userMsg("u2", "edit same file twice"),
  assistantMsg("b1", "editing", {
    editParts: [
      { path: "/ext/dup.md" },
      { path: "/ext/dup.md" },
      { path: "/ext/err.md", status: "error" },
      { path: "/ext/fail.md", status: "failed" },
    ],
    rawParts: [
      namedTool("bash"), namedTool("shell"),
      namedTool("read"), namedTool("execute"),
      { type: "tool" },
    ],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb2Messages });
await env.handlers["experimental.idle"]({ sessionID: "sb2" });
payloads = readStdinPayloads();
assert.strictEqual(payloads.length, 1);
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B2: same path dedups to one key; error/failed parts add zero",
);
assert.strictEqual(
  payloads[0].turn_tool_calls, 9,
  "S-B2: all tool parts (incl. nameless) still counted",
);

// S-B3 (AC2): absolute edit under the project anchor dedups with snapshot key.
clearLogs();
const sb3Messages = [
  userMsg("u3", "root session"),
  assistantMsg("c1", "edited", {
    files: ["src/a.js"],
    editParts: [{ path: "/proj/src/a.js" }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb3Messages });
await env.handlers["experimental.idle"]({ sessionID: "sb3" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B3: absolute edit under anchor dedups with snapshot key",
);

// S-B3 subdir: relative edit resolves against the session dir, then anchors.
const subdirLocation = { directory: "/repo/sub", project: { directory: "/repo" } };
for (const [label, raw] of [["plain", "a.js"], ["dot-slash", "./a.js"]]) {
  clearLogs();
  const messages = () => [
    userMsg("u3b", "subdir session"),
    assistantMsg("c2", "edited", {
      files: ["sub/a.js"],
      editParts: [{ input: { path: raw } }],
    }),
  ];
  env = makeCtx({ location: subdirLocation, messages });
  await env.handlers["experimental.idle"]({ sessionID: "sb3-" + label });
  payloads = readStdinPayloads();
  assert.strictEqual(
    payloads[0].turn_files_changed, 1,
    "S-B3/" + label + ": relative edit must anchor to the project root",
  );
}

// S-B4 (AC2e patch): headers parse, dedup, anchor, zero-inflate, error skip.
const patchSame = "*** Begin Patch\n*** Update File: /ext/patched.md\n+line\n*** End Patch";
clearLogs();
const sb4aMessages = [
  userMsg("u4a", "patch twice"),
  assistantMsg("p1", "patching", {
    editParts: [
      { name: "patch", patchText: patchSame },
      { name: "patch", patchText: patchSame },
    ],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb4aMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb4a" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B4a: two identical patch parts dedup to one file",
);

clearLogs();
const patchMulti = [
  "*** Begin Patch",
  "*** Update File: a.md",
  "@@",
  "*** Move to: b.md",
  "*** Add File: c.md",
  "+content",
  "*** End Patch",
].join("\n");
const sb4bMessages = [
  userMsg("u4b", "multi patch"),
  assistantMsg("p2", "patching", {
    editParts: [{ name: "patch", patchText: patchMulti }],
  }),
];
env = makeCtx({ messages: () => sb4bMessages }); // no location: raw relative keys tolerated
await env.handlers["experimental.idle"]({ sessionID: "sb4b" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 3,
  "S-B4b: Update+Move to contributes source+destination, Add File adds one",
);

clearLogs();
const patchAnchor = "*** Begin Patch\n*** Update File: /proj/src/b.js\n+line\n*** End Patch";
const sb4cMessages = [
  userMsg("u4c", "anchored patch"),
  assistantMsg("p3", "patching", {
    files: ["src/b.js"],
    editParts: [{ name: "apply_patch", patchText: patchAnchor }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb4cMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb4c" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B4c: patch path under anchor dedups with snapshot key",
);

clearLogs();
const sb4dMessages = [
  userMsg("u4d", "unparseable patch"),
  assistantMsg("p4", "patching", {
    files: ["only.txt"],
    editParts: [{
      name: "patch",
      patchText: "*** Begin Patch\n+just a line\n*** End Patch",
    }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb4dMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb4d" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B4d: header-less patch inflates nothing; snapshot file still counts",
);

clearLogs();
const sb4eMessages = [
  userMsg("u4e", "failed patch"),
  assistantMsg("p5", "patching", {
    files: ["v.txt"],
    editParts: [{ name: "patch", patchText: patchSame, status: "error" }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb4eMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb4e" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B4e: error-status patch part skipped entirely",
);

// S-B5 (AC3): stop-guard synthetic is the boundary; trailing non-guard
// subagent synthetic must not flip stop_hook_active to false.
clearLogs();
const sb5Messages = [
  userMsg("u5", "first turn"),
  assistantMsg("d1", "did stuff", { tools: 2 }),
  syntheticMsg("g1", "rescue", { topicdock_stop_guard: true }),
  assistantMsg("d2", "follow-up", { editParts: [{ path: "/ext/f.md" }] }),
  syntheticMsg("g2", "subagent completed", { source: "subagent", state: "completed" }),
  assistantMsg("d3", "saved"),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb5Messages });
await env.handlers["experimental.idle"]({ sessionID: "sb5" });
payloads = readStdinPayloads();
assert.strictEqual(payloads.length, 1);
assert.strictEqual(
  payloads[0].stop_hook_active, true,
  "S-B5: guard synthetic wins past a trailing subagent synthetic",
);
assert.strictEqual(
  payloads[0].turn_tool_calls, 1,
  "S-B5: only records after the guard synthetic aggregate",
);
assert.strictEqual(
  payloads[0].turn_files_changed, 1,
  "S-B5: follow-up edit part counts once",
);

// S-B6: path-shape recognition, part.id fallback, fail-open tolerance.
clearLogs();
const sb6aMessages = [
  userMsg("u6a", "shapes"),
  assistantMsg("e1", "shapes", {
    editParts: [
      { input: { file_path: "/ext/one.md" } },
      { input: { file_path: "/ext/two.md" } },
    ],
    rawParts: [{ type: "tool", name: "edit", input: { path: "/ext/three.md" } }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb6aMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb6a" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 3,
  "S-B6: state.input.file_path and part.input.path both recognized",
);

clearLogs();
const sb6bMessages = [
  userMsg("u6b", "id fallback"),
  assistantMsg("e2", "writes", {
    rawParts: [
      { type: "tool", name: "write", state: { status: "completed" }, id: "part-aaa" },
      { type: "tool", name: "write", state: { status: "completed" }, id: "part-bbb" },
    ],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb6bMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb6b" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads[0].turn_files_changed, 2,
  "S-B6: path-less edit parts fall back to distinct part.id keys",
);

clearLogs();
const sb6cMessages = [
  userMsg("u6c", "garbage tolerance"),
  assistantMsg("e3", "weird", {
    files: [{ nested: true }],
    rawParts: [null, { type: 5 }, { type: "tool", name: "edit" }, { type: "tool", state: null }],
  }),
];
env = makeCtx({ location: PROJ_LOCATION, messages: () => sb6cMessages });
await env.handlers["experimental.idle"]({ sessionID: "sb6c" });
payloads = readStdinPayloads();
assert.strictEqual(
  payloads.length, 1,
  "S-B6: malformed parts must not throw out of the handler",
);
assert.strictEqual(
  payloads[0].turn_tool_calls, 2,
  "S-B6: tool counting tolerates malformed shapes",
);
assert.strictEqual(
  payloads[0].turn_files_changed, 2,
  "S-B6: fallback keys stay deterministic on malformed parts",
);

console.log("M1_TELEMETRY_OK");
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

    def _stage_node_plugin(self, config_overrides=None):
        """node 驱动测试共用布景：插件 + 桩 node_modules/@opencode/plugin 拷入临时目录。

        桩的 package.json 带 "type": "module"——不依赖 Node ≥22.12 的语法探测。
        config_overrides 可注入 stop_guard 或替换 python_bin/hook_script。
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
        plugin_config = {
            "v": 1,
            "managed_by": "topicdock",
            "python_bin": "/usr/bin/true",
            "hook_script": "/tmp/topicdock_hook.py",
        }
        if config_overrides:
            plugin_config.update(config_overrides)
        (plugin / "plugin-config.json").write_text(
            json.dumps(plugin_config), encoding="utf-8", 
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

    def _run_node_driver(self, node, stage, name, source):
        driver = stage / name
        driver.write_text(source, encoding="utf-8")
        env = dict(os.environ, TOPICDOCK_TEST_PY=sys.executable)
        env.pop("TOPICDOCK_STOP_GUARD", None)
        proc = subprocess.run(
            [node, str(driver)],
            cwd=str(stage), capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def test_index_js_registers_prompt_context_and_turn_end_guard(self):
        """注册面钉死：prompt + context + try/catch 内 experimental.idle + 事件订阅，无其他钩子。"""
        text = self._plugin_source("index.js").read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[0], "// topicdock:plugin-managed")
        self.assertIn('id: "topicdock-sync"', text)
        self.assertIn('ctx.session.hook("prompt"', text)
        self.assertIn('ctx.session.hook("context"', text)
        self.assertIn('ctx.session.hook("experimental.idle"', text)
        self.assertIn("ctx.event.subscribe(", text)
        self.assertIn("session.execution.succeeded", text)
        self.assertRegex(
            text,
            r'try\s*\{\s*ctx\.session\.hook\("experimental\.idle"',
            "experimental.idle 注册必须在 try/catch 内",
        )
        self.assertNotRegex(
            text, r"await\s+ctx\.event\.subscribe",
            "event.subscribe 不得在 setup 内 await",
        )
        remainder = (
            text.replace('ctx.session.hook("prompt"', "")
            .replace('ctx.session.hook("context"', "")
            .replace('ctx.session.hook("experimental.idle"', "")
        )
        self.assertNotIn(
            ".hook(",
            remainder,
            "只允许注册 prompt/context/experimental.idle 三个钩子",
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
        pointer = "[TopicDock sync] alpha advanced -> topicdock use alpha"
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

    def test_m3_semver_gated_delivery_and_context_attach_via_node(self):
        """AC7(a)(b)：semver 门控投递 + context 浅拷贝精确去重 + legacy 追加回落。"""
        node, stage = self._stage_node_plugin()
        both = json.dumps(
            {
                "v": 1,
                "status": "OK",
                "changed": True,
                "items": [],
                "pointer": _M3_POINTER,
                "nudge": _M3_NUDGE,
                "turn_started_at": _M3_TURN_STAMP,
            }
        ) + "\n"
        pointer_only = json.dumps(
            {
                "v": 1,
                "status": "OK",
                "changed": True,
                "items": [],
                "pointer": _M3_POINTER,
                "nudge": "",
                "turn_started_at": _M3_TURN_STAMP,
            }
        ) + "\n"
        _write_m3_stub(stage, "stub_hook_both.py", probe_stdout=both)
        _write_m3_stub(stage, "stub_hook_pointer.py", probe_stdout=pointer_only)
        _write_m3_stub(stage, "stub_hook_raw.py", probe_stdout=_M3_POINTER + "\n")
        _write_m3_stub(stage, "stub_hook_empty.py", probe_stdout="")
        proc = self._run_node_driver(
            node, stage, "run_m3_delivery.mjs", _M3_DELIVERY_DRIVER
        )
        self.assertIn("M3_DELIVERY_OK", proc.stdout)

    def test_m3_stop_guard_dual_path_matrix_via_node(self):
        """AC7(c)：双路径注册/去重/清理/竞态/恢复/跟随轮/子会话/杀开关矩阵。"""
        node, stage = self._stage_node_plugin()
        probe = json.dumps(
            {
                "v": 1,
                "status": "OK",
                "changed": True,
                "items": [],
                "pointer": _M3_POINTER,
                "nudge": _M3_NUDGE,
                "turn_started_at": _M3_TURN_STAMP,
            }
        ) + "\n"
        resume = json.dumps(
            {
                "action": "resume",
                "reason": "[TopicDock stop-guard] save now. If no convergence node was reached, reply with a 1-line no-op and do not call topicdock save.",
                "description": "TopicDock stop-guard rescue",
            }
        ) + "\n"
        none = json.dumps({"action": "none", "reason": "", "description": ""}) + "\n"
        _write_m3_stub(stage, "stub_hook_resume.py", probe_stdout=probe, stop_stdout=resume)
        _write_m3_stub(stage, "stub_hook_none.py", probe_stdout=probe, stop_stdout=none)
        _write_m3_stub(stage, "stub_hook_empty.py", probe_stdout=probe, stop_stdout="")
        _write_m3_stub(stage, "stub_hook_badjson.py", probe_stdout=probe, stop_stdout="not-json\n")
        _write_m3_stub(stage, "stub_hook_fail.py", probe_stdout=probe, stop_exit=1)
        _write_m3_stub(stage, "stub_hook_slow.py", probe_stdout=probe, stop_sleep=2.0)
        proc = self._run_node_driver(
            node, stage, "run_m3_stop_guard.mjs", _M3_STOP_GUARD_DRIVER
        )
        self.assertIn("M3_STOP_GUARD_OK", proc.stdout)

    def test_m3_stop_guard_config_false_disables_turn_end_guard_via_node(self):
        """AC7(d)：plugin-config stop_guard:false → 无 --stamp-turn 且无 turn-end 注册；仅布尔 false 生效。"""
        node, stage = self._stage_node_plugin()
        both = json.dumps(
            {
                "v": 1,
                "status": "OK",
                "changed": True,
                "items": [],
                "pointer": _M3_POINTER,
                "nudge": _M3_NUDGE,
                "turn_started_at": _M3_TURN_STAMP,
            }
        ) + "\n"
        _write_m3_stub(stage, "stub_hook_both.py", probe_stdout=both)
        proc = self._run_node_driver(
            node, stage, "run_m3_config_false.mjs", _M3_CONFIG_FALSE_DRIVER
        )
        self.assertIn("M3_CONFIG_FALSE_OK", proc.stdout)

    def test_m1_turn_telemetry_blind_spots_via_node(self):
        """M1：turn 遥测盲区——非守卫 synthetic 不截断轮；edit/patch 部件文件
        与 snapshot.files 联合去重并按 project-root 归一；stop_hook_active
        越过尾随非守卫 synthetic；path 形态识别、part.id 回落与 fail-open。"""
        node, stage = self._stage_node_plugin()
        probe = json.dumps(
            {
                "v": 1,
                "status": "OK",
                "changed": True,
                "items": [],
                "pointer": _M3_POINTER,
                "nudge": _M3_NUDGE,
                "turn_started_at": _M3_TURN_STAMP,
            }
        ) + "\n"
        resume = json.dumps(
            {
                "action": "resume",
                "reason": "[TopicDock stop-guard] save now.",
                "description": "TopicDock stop-guard rescue",
            }
        ) + "\n"
        _write_m3_stub(stage, "stub_hook_resume.py", probe_stdout=probe, stop_stdout=resume)
        proc = self._run_node_driver(
            node, stage, "run_m1_telemetry.mjs", _M1_TELEMETRY_DRIVER
        )
        self.assertIn("M1_TELEMETRY_OK", proc.stdout)


class TestM7StopGuardPluginKernelBridge(InstallLayoutTestCase):
    """M_7/AC2(d) OpenCode 腿跨模块桥：真实插件遥测聚合 → 真实 stop-guard 内核。

    plugin-config 指向仓库真实 `scripts/topicdock_hook.py` 与真实解释器；
    水位/守卫目录经 harness 隔离 env 传入子进程。重编辑全角问号收尾必须经
    真实链路救援；短低活动问号全程 0 字节（0 synthetic）。"""

    _stage_node_plugin = TestOpenCodePlugin._stage_node_plugin
    _plugin_source = TestOpenCodePlugin._plugin_source

    _M7_BRIDGE_DRIVER = r"""
import assert from "node:assert";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import mod from "./plugin/index.js";

const pyBin = process.env.TOPICDOCK_TEST_PY;
assert.ok(pyBin, "TOPICDOCK_TEST_PY missing");
const hookScript = process.env.TOPICDOCK_TEST_HOOK;
assert.ok(hookScript, "TOPICDOCK_TEST_HOOK missing");
const stage = process.cwd();
writeFileSync(
  join(stage, "plugin", "plugin-config.json"),
  JSON.stringify({ v: 1, managed_by: "topicdock", python_bin: pyBin, hook_script: hookScript }),
);

function makeCtx(opts = {}) {
  const handlers = {};
  const calls = { synthetic: [] };
  const ctx = {
    app: { version: "2.4.4" },
    location: { directory: stage },
    session: {
      hook(name, fn) { handlers[name] = fn; },
      async get() { return {}; },
      async context() {
        return typeof opts.messages === "function" ? opts.messages() : (opts.messages || []);
      },
      async synthetic(payload) { calls.synthetic.push(payload); },
    },
    event: {
      subscribe() {
        return { [Symbol.asyncIterator]: () => ({ next: () => new Promise(() => {}) }) };
      },
    },
  };
  mod.setup(ctx);
  return { handlers, calls };
}

function userMsg(id, text) { return { type: "user", id, content: text, metadata: {} }; }
function assistantMsg(id, text, opts = {}) {
  const content = [];
  if (text) content.push({ type: "text", text });
  for (let i = 0; i < (opts.tools || 0); i += 1) content.push({ type: "tool", name: "bash" });
  return { type: "assistant", id, content, snapshot: { files: opts.files || [] } };
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function waitFor(predicate, timeoutMs = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (predicate()) return true;
    await sleep(20);
  }
  return predicate();
}

// AC2(d) 重编辑 + 全角问号收尾：真实遥测 → 真实内核 → resume → synthetic
const heavyMessages = [
  userMsg("u1", "do work"),
  assistantMsg("a1", "收尾：本轮工作全部完成？", { tools: 1, files: ["a.js"] }),
];
const heavyEnv = makeCtx({ messages: () => heavyMessages });
await heavyEnv.handlers.prompt({ sessionID: "m7-heavy", prompt: { text: "do work" } });
await heavyEnv.handlers["experimental.idle"]({ sessionID: "m7-heavy" });
assert.ok(
  await waitFor(() => heavyEnv.calls.synthetic.length === 1),
  "heavy-edit fullwidth question wrap-up must rescue through the real kernel",
);
const syn = heavyEnv.calls.synthetic[0];
assert.strictEqual(syn.sessionID, "m7-heavy");
assert.strictEqual(syn.resume, true);
assert.ok(syn.text.includes("[TopicDock stop-guard]"));
assert.match(syn.id, /^topicdock-stop-guard-[0-9a-f]{24}$/);

// 短低活动问号轮：真实内核 0 字节 → 无 synthetic
const shortMessages = [
  userMsg("u2", "quick q"),
  assistantMsg("a2", "really?", {}),
];
const shortEnv = makeCtx({ messages: () => shortMessages });
await shortEnv.handlers.prompt({ sessionID: "m7-short", prompt: { text: "quick q" } });
await shortEnv.handlers["experimental.idle"]({ sessionID: "m7-short" });
await sleep(400);
assert.strictEqual(
  shortEnv.calls.synthetic.length, 0,
  "short low-activity question must stay 0-byte through the real kernel",
);

console.log("M7_BRIDGE_OK");
"""

    @staticmethod
    def _sg_digest(session_id: str) -> str:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]

    def _mount_opencode_watermark(self, session_id: str) -> None:
        payload = {
            "v": 1,
            "store_root": str(self.tmp_root / "bridge-store"),
            "updated_at": "2026-12-01T00:00:00Z",
            "topics": {
                "alpha": {
                    "head_hop": "H001",
                    "base_sha": "a" * 64,
                    "unverified": False,
                    "seen_at": "2026-12-01T00:00:00Z",
                    "active": True,
                }
            },
            "knowledge": {},
        }
        path = self.watermark_home / (
            f"opencode-{self._sg_digest(session_id)}.json")
        path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
            + "\n",
            encoding="utf-8",
        )

    def _run_bridge_driver(self, node, stage):
        driver = stage / "run_m7_bridge.mjs"
        driver.write_text(self._M7_BRIDGE_DRIVER, encoding="utf-8")
        env = dict(
            os.environ,
            TOPICDOCK_TEST_PY=sys.executable,
            TOPICDOCK_TEST_HOOK=str(_REPO_ROOT / "scripts" / "topicdock_hook.py"),
        )
        env.pop("TOPICDOCK_STOP_GUARD", None)
        proc = subprocess.run(
            [node, str(driver)],
            cwd=str(stage), capture_output=True, text=True, timeout=60, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def test_ac2d_heavy_question_rescues_via_real_plugin_and_kernel(self):
        node, stage = self._stage_node_plugin()
        self._mount_opencode_watermark("m7-heavy")
        self._mount_opencode_watermark("m7-short")
        proc = self._run_bridge_driver(node, stage)
        self.assertIn("M7_BRIDGE_OK", proc.stdout)
        # 内核守卫账目（真实链路落盘）：重编辑轮计 1 编辑 + 救援待评估 + 未 decline
        guard = json.loads(
            (self.stop_guard_home
             / f"opencode-{self._sg_digest('m7-heavy')}.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(guard["turn_files_changed"], 1)
        self.assertEqual(guard["turn_tool_calls"], 1)
        self.assertEqual(guard["consecutive_declines"], 0)
        self.assertTrue(guard["pending_rescue_eval"])
        self.assertEqual(guard["reminded_turn_seq"], 1)
        # 短低活动轮：0 字节等价 = 无救援评估、无 reminded 落盘
        short = json.loads(
            (self.stop_guard_home
             / f"opencode-{self._sg_digest('m7-short')}.json")
            .read_text(encoding="utf-8"))
        self.assertFalse(short.get("pending_rescue_eval", False))
        self.assertIsNone(short.get("reminded_turn_seq"))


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
            references_dir=_REPO_ROOT / "tools" / "topicdock" / "references",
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
        """M5 pin：cursor 钩子槽位对 topicdock 激活（五事件 flat 包）；grok 仍无钩子；
        ed 方向（installs_stop_hook=False）零 cursor 钩子、零清单条目。"""
        from adapters import ADAPTER_REGISTRY

        self.assertIs(ADAPTER_REGISTRY["cursor"].supports_hooks, True)
        self.assertIs(ADAPTER_REGISTRY["grok"].supports_hooks, False)

        cursor_hooks = self.home_dir / ".cursor" / "hooks.json"

        # ed 方向：experiencedock 对 cursor 零钩子（无 hooks.json、无 ed 清单条目）
        proc = run_install("--tool", "experiencedock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(cursor_hooks.exists(),
                         "ed 不得写 cursor hooks.json（installs_stop_hook=False）")
        ed_manifest = self.state_home / "experiencedock" / (
            "experiencedock-managed-hooks.json"
        )
        if ed_manifest.is_file():
            entries = json.loads(ed_manifest.read_text(encoding="utf-8"))["hooks"]
            self.assertEqual(
                [e for e in entries if e.get("client") == "cursor"], []
            )

        # topicdock 方向：cursor 接线五事件 hooks.json
        proc = run_install("--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(cursor_hooks.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(
            set(data["hooks"]),
            {"sessionStart", "beforeSubmitPrompt", "postToolUse",
             "afterAgentResponse", "stop"},
        )
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        entries = [e for e in manifest["hooks"] if e.get("client") == "cursor"]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0].get("stop_guard"), True)

        # grok 方向：仍无任何钩子落位
        proc = run_install("--client", "grok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.home_dir / ".grok" / "hooks.json").exists())
        self.assertFalse((self.home_dir / ".grok" / "hooks").exists())
        manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [e for e in manifest["hooks"] if e.get("client") == "grok"], []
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
        self.assertEqual(
            run_install("--client", "cursor,grok", "--tool", "topicdock").returncode, 0
        )
        self.assertEqual(self._grok_rule().read_bytes(), foreign)
        proc = run_install(
            "--client", "cursor", "--uninstall", "--tool", "topicdock"
        )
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


class ProductSpecInstallBase(InstallLayoutTestCase):
    """AC14 产品参数化测试公共夹具（隔离 --dest 快照 + 产品上下文）。"""

    def _product_dest_snapshot(self, dest: Path, tool: str, include_hooks: bool = False) -> dict:
        from adapters.product import PRODUCT_SPECS

        spec = PRODUCT_SPECS[tool]
        snapshot = {
            "skill": _snapshot_tree(dest / spec.skill_dir_name, dest),
            "markers": {},
            "commands": {},
            "rules": {},
            "blocks": {},
        }
        for client in ALL_CLIENTS:
            marker = dest / client / f".{spec.managed_by}-installed"
            snapshot["markers"][client] = (
                marker.read_bytes() if marker.is_file() else None
            )
        for client in ("claude", "opencode", "trae", "trae-cn"):
            command = dest / client / "commands" / spec.command_file_name
            snapshot["commands"][client] = (
                command.read_bytes().replace(str(dest).encode(), b"<DEST>")
                if command.is_file() else None
            )
        for relpath in (
            f"cursor/rules/{spec.cursor_rule_filename}",
            f"grok/rules/{spec.grok_rule_filename}",
            f"rules/{spec.trae_rule_filename}",
        ):
            rule = dest / relpath
            snapshot["rules"][relpath] = (
                rule.read_bytes().replace(str(dest).encode(), b"<DEST>")
                if rule.is_file() else None
            )
        for name in ("AGENTS.md", "CLAUDE.md"):
            rule = dest / "rules" / name
            text = rule.read_text(encoding="utf-8") if rule.is_file() else ""
            block = _extract_block(text, spec.sentinel_begin, spec.sentinel_end)
            if block is not None:
                block = block.replace(str(dest), "<DEST>")
            snapshot["blocks"][name] = block
        if include_hooks:
            hooks = {}
            for relpath in ("trae/hooks.json", "trae-cn/hooks.json", "managed-hooks.json"):
                path = dest / relpath
                if path.is_file():
                    if relpath == "managed-hooks.json":
                        # managed-hooks.json 的 per-entry "installed_at" 是真实安装时钟：
                        # 两次安装跨秒边界时逐字节快照必然不等（时钟非确定性，与断言
                        # 语义无关）——解析后置常量归一化，字段存在性保留。
                        hooks[relpath] = self._normalize_hook_manifest(path, dest)
                    elif relpath.endswith("hooks.json"):
                        # 共享 hooks.json 由多产品共存：仅保留本产品受管项与外来项后
                        # 重序列化，使逐字节快照不受第三产品条目影响（断言不变弱）。
                        hooks[relpath] = self._normalize_shared_hooks(path, spec, dest)
                    else:
                        hooks[relpath] = path.read_bytes().replace(
                            str(dest).encode(), b"<DEST>"
                        )
            plugin = dest / "opencode" / "plugins" / spec.managed_by
            hooks["plugin"] = _snapshot_tree(plugin, dest)
            snapshot["hooks"] = hooks
        return snapshot

    @staticmethod
    def _normalize_hook_manifest(path: Path, dest: Path) -> bytes:
        """归一化 managed-hooks.json 快照：仅剔除 installed_at 时钟噪声。

        序列化参数与 install.py 写盘格式一致（ensure_ascii=False/indent=2/
        sort_keys=True），故除 installed_at 外逐字节等价；解析失败 fail-open
        回落原始字节（与既有 _normalize_shared_hooks 同风格）。
        """
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return path.read_bytes().replace(str(dest).encode(), b"<DEST>")
        entries = data.get("hooks")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict) and "installed_at" in entry:
                    entry["installed_at"] = "<INSTALLED_AT>"
        text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        return text.replace(str(dest), "<DEST>").encode("utf-8")

    @staticmethod
    def _normalize_shared_hooks(path: Path, spec, dest: Path) -> bytes:
        data = json.loads(path.read_text(encoding="utf-8"))
        marker = "--managed-by " + spec.managed_by

        def keep_item(item) -> bool:
            command = item.get("command") if isinstance(item, dict) else None
            return not (
                isinstance(command, str)
                and "--managed-by " in command
                and marker not in command
            )

        hooks = data.get("hooks")
        if isinstance(hooks, dict):
            for event in list(hooks):
                entries = hooks[event]
                if not isinstance(entries, list):
                    continue
                kept = []
                for element in entries:
                    if isinstance(element, dict) and isinstance(element.get("hooks"), list):
                        inner = [item for item in element["hooks"] if keep_item(item)]
                        if inner:
                            group = dict(element)
                            group["hooks"] = inner
                            kept.append(group)
                    elif keep_item(element):
                        kept.append(element)
                if kept:
                    hooks[event] = kept
                else:
                    del hooks[event]
            data["hooks"] = hooks
        text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        return text.replace(str(dest), "<DEST>").encode("utf-8")

    def _shared_file_bytes(self, root: Path, relpath: str, dest: Path) -> bytes:
        path = root / relpath
        data = path.read_bytes() if path.is_file() else b""
        return data.replace(str(dest).encode(), b"<DEST>")

    def _fresh_install_module(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_products_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _assert_kd_installed_state(self, dest: Path, clients, present: bool) -> None:
        for client in clients:
            marker = dest / client / ".knowledgedock-installed"
            if present:
                self.assertTrue(marker.is_file(), f"{client} 应存在 knowledgedock 标记")
            else:
                self.assertFalse(marker.exists(), f"{client} knowledgedock 标记应清理")
        tree = dest / "knowledgedock"
        if present:
            self.assertTrue((tree / "SKILL.md").is_file())
        else:
            self.assertFalse(tree.exists())


class TestProductSpecContract(ProductSpecInstallBase):
    """ProductSpec 字段契约、knowledgedock 唤醒锚点/哨兵与资产路径。"""

    def test_product_spec_contract_fields(self):
        from adapters.product import PRODUCT_SPECS, PRODUCT_NAMES

        self.assertEqual(
            set(PRODUCT_NAMES), {"topicdock", "knowledgedock", "experiencedock"}
        )
        topicdock = PRODUCT_SPECS["topicdock"]
        knowledgedock = PRODUCT_SPECS["knowledgedock"]
        ed = PRODUCT_SPECS["experiencedock"]
        self.assertEqual((topicdock.command, knowledgedock.command), ("topicdock", "knowledgedock"))
        self.assertEqual(ed.command, "experiencedock")
        self.assertEqual(
            (topicdock.skill_dir_name, knowledgedock.skill_dir_name, ed.skill_dir_name),
            ("topicdock", "knowledgedock", "experiencedock"),
        )
        self.assertEqual(topicdock.tool, "topicdock")
        self.assertEqual(knowledgedock.tool, "knowledgedock")
        self.assertEqual(ed.tool, "experiencedock")
        self.assertEqual(topicdock.skill_md, _SKILL_MD)
        self.assertEqual(topicdock.template_path, _TEMPLATE)
        self.assertEqual(knowledgedock.skill_md, _REPO_ROOT / "tools" / "knowledgedock" / "SKILL.md")
        self.assertEqual(knowledgedock.references_dir, _REPO_ROOT / "tools" / "knowledgedock" / "references")
        self.assertEqual(knowledgedock.template_path, _REPO_ROOT / "tools" / "knowledgedock" / "templates" / "knowledgedock-command.md")
        self.assertEqual(knowledgedock.engine_path, _REPO_ROOT / "scripts" / "knowledgedock.py")
        self.assertEqual(knowledgedock.engine_script_name, "knowledgedock.py")
        self.assertTrue(topicdock.skill_md.is_file() and knowledgedock.skill_md.is_file())
        self.assertTrue(topicdock.references_dir.is_dir() and knowledgedock.references_dir.is_dir())
        # 独立哨兵
        self.assertEqual(topicdock.sentinel_begin, SENTINEL_BEGIN)
        self.assertEqual(topicdock.sentinel_end, SENTINEL_END)
        self.assertEqual(topicdock.command_sentinel, COMMAND_SENTINEL)
        self.assertEqual(topicdock.rule_managed_sentinel, RULE_MANAGED_SENTINEL)
        self.assertEqual(knowledgedock.sentinel_begin, KD_SENTINEL_BEGIN)
        self.assertEqual(knowledgedock.sentinel_end, KD_SENTINEL_END)
        self.assertEqual(knowledgedock.command_sentinel, KD_COMMAND_SENTINEL)
        self.assertEqual(knowledgedock.rule_managed_sentinel, KD_RULE_MANAGED_SENTINEL)
        self.assertEqual(knowledgedock.managed_by, "knowledgedock")
        # hooks: 仅 topicdock
        self.assertTrue(topicdock.installs_hooks)
        self.assertFalse(knowledgedock.installs_hooks)
        self.assertIsNotNone(topicdock.hook_script_source)
        self.assertIsNone(knowledgedock.hook_script_source)
        self.assertIsNone(knowledgedock.hook_script_name)
        # 规则文件名各自独立
        self.assertEqual(topicdock.cursor_rule_filename, "topicdock.mdc")
        self.assertEqual(knowledgedock.cursor_rule_filename, "knowledgedock.mdc")
        self.assertEqual(topicdock.grok_rule_filename, "topicdock.md")
        self.assertEqual(knowledgedock.grok_rule_filename, "knowledgedock.md")
        self.assertEqual(topicdock.trae_rule_filename, "topicdock.md")
        self.assertEqual(knowledgedock.trae_rule_filename, "knowledgedock.md")
        # 模板哨兵一致
        self.assertIn(topicdock.command_sentinel, topicdock.template_path.read_text(encoding="utf-8"))
        self.assertIn(knowledgedock.command_sentinel, knowledgedock.template_path.read_text(encoding="utf-8"))
        self.assertIn(ed.command_sentinel, ed.template_path.read_text(encoding="utf-8"))
        # ed 产品参数化字段
        self.assertEqual(ed.sentinel_begin, "<!-- experiencedock:begin -->")
        self.assertEqual(ed.sentinel_end, "<!-- experiencedock:end -->")
        self.assertEqual(ed.command_sentinel, "<!-- experiencedock:command-managed -->")
        self.assertEqual(ed.rule_managed_sentinel, "<!-- experiencedock:rule-managed -->")
        self.assertEqual(ed.managed_by, "experiencedock")
        self.assertEqual(ed.display_name, "ExperienceDock")
        self.assertEqual(ed.store_dir_name, ".experiencedock")
        self.assertEqual(ed.trae_rule_filename, "experiencedock.md")
        self.assertEqual(ed.cursor_rule_filename, "experiencedock.mdc")
        self.assertEqual(ed.grok_rule_filename, "experiencedock.md")
        self.assertEqual(ed.engine_path, _REPO_ROOT / "scripts" / "experiencedock.py")
        self.assertEqual(ed.engine_script_name, "experiencedock.py")
        self.assertEqual(ed.hook_script_name, "experiencedock_hook.py")
        self.assertEqual(
            ed.hook_script_source, _REPO_ROOT / "scripts" / "experiencedock_hook.py"
        )
        self.assertEqual(
            ed.skill_md, _REPO_ROOT / "tools" / "experiencedock" / "SKILL.md"
        )
        self.assertEqual(
            ed.template_path,
            _REPO_ROOT / "tools" / "experiencedock" / "templates"
            / "experiencedock-command.md",
        )
        self.assertEqual(
            ed.hook_plugin_source_dir,
            _REPO_ROOT / "adapters" / "opencode_plugin_ed",
        )
        self.assertEqual(ed.plugin_sentinel, "// experiencedock:plugin-managed")
        self.assertTrue(ed.skill_md.is_file() and ed.template_path.is_file())
        self.assertTrue(ed.references_dir.is_dir())
        self.assertTrue(ed.hook_plugin_source_dir.is_dir())
        self.assertTrue((ed.hook_plugin_source_dir / "index.js").is_file())
        self.assertTrue((ed.hook_plugin_source_dir / "package.json").is_file())
        self.assertTrue(ed.installs_hooks)
        self.assertEqual(ed.state_dir_name, "experiencedock")
        self.assertFalse(ed.runs_watermark_gc)
        self.assertEqual(ed.legacy_commands, ())
        self.assertTrue(ed.supports_2b_map)
        self.assertFalse(ed.delivers_project_rule_files)
        self.assertTrue(ed.delivers_trae_rule_files)
        self.assertEqual(ed.retired_legacy_files, ())
        self.assertEqual(ed.subcommand_summary, "15 top-level subcommands")
        self.assertEqual(ed.cli_contract_reference, "references/ed-cli-contract.md")
        self.assertTrue((ed.references_dir / "ed-cli-contract.md").is_file())
        self.assertIn(
            "experiencedock exit codes: 0=OK", ed.exit_code_line
        )
        # topicdock/kd 参数化字段保持既有行为
        self.assertEqual(topicdock.state_dir_name, "topicdock")
        self.assertTrue(topicdock.runs_watermark_gc)
        self.assertIsNone(knowledgedock.state_dir_name)
        self.assertFalse(knowledgedock.runs_watermark_gc)
        self.assertEqual(topicdock.legacy_commands, ("td",))
        self.assertEqual(knowledgedock.legacy_commands, ("kd",))
        self.assertFalse(topicdock.supports_2b_map and knowledgedock.supports_2b_map)
        self.assertTrue(topicdock.delivers_project_rule_files and knowledgedock.delivers_project_rule_files)
        self.assertTrue(topicdock.delivers_trae_rule_files and knowledgedock.delivers_trae_rule_files)
        self.assertEqual(
            (topicdock.plugin_sentinel, knowledgedock.plugin_sentinel),
            ("// topicdock:plugin-managed", None),
        )

    def test_knowledge_wakeup_anchors_extractable_and_independent_sentinels(self):
        from adapters.product import PRODUCT_SPECS

        mod = self._fresh_install_module()
        knowledgedock = PRODUCT_SPECS["knowledgedock"]
        topicdock = PRODUCT_SPECS["topicdock"]
        kd_rules = mod._wakeup_rules(knowledgedock)
        self.assertEqual(len(kd_rules), 3)
        for prefix in knowledgedock.wakeup_anchors:
            self.assertEqual(
                sum(1 for rule in kd_rules if rule.startswith(prefix)), 1, prefix
            )
        self.assertEqual(kd_rules[0].split("**:", 1)[0], "- **KnowledgeDock Read (Mount)")
        # 设计 C5 收紧护栏：3 行总长 <= 2,800 codepoints（含行首 "- "）
        total_len = sum(len(rule) for rule in kd_rules)
        self.assertLessEqual(total_len, 2800, f"knowledgedock wakeup rules too long: {total_len}")
        # 安全护栏子串必须存活在提取出的 3 行中
        joined = "\n".join(kd_rules)
        self.assertIn("Subagents MUST NEVER mutate", joined)
        self.assertIn("epistemic_role: reference_only", joined)
        self.assertIn("Anti-Loss", joined)
        self.assertIn("show-before-consume", joined)
        # R1：KD 常驻 3 行块必须自带准入标准（普通会话只装常驻块，正文不可依赖）
        self.assertIn("universal knowledge", joined)
        self.assertIn("personal/profiling data", joined)
        self.assertIn("local-environment experience", joined)
        self.assertIn("todos/pending state", joined)

        kd_block = mod._guideline_block(Path("/tmp/kd/scripts/knowledgedock.py"), knowledgedock)
        self.assertIn("## KnowledgeDock Resident Rules (auto-injected by scripts/install.py; do not edit manually)", kd_block)
        self.assertIn(KD_SENTINEL_BEGIN, kd_block)
        self.assertIn(KD_SENTINEL_END, kd_block)
        self.assertIn("18 top-level subcommands", kd_block)
        self.assertIn("references/kd-cli-contract.md", kd_block)
        self.assertIn("knowledgedock exit codes: 0=OK", kd_block)
        self.assertIn("(alias `knowledgedock`)", kd_block)
        self.assertNotIn("<!-- topicdock:", kd_block)
        self.assertNotIn("topicdock", kd_block.lower())

        td_rules = mod._wakeup_rules()
        self.assertEqual(len(td_rules), 3)
        for prefix in topicdock.wakeup_anchors:
            self.assertEqual(
                sum(1 for rule in td_rules if rule.startswith(prefix)), 1, prefix
            )
        td_block = mod._guideline_block(Path("/tmp/td/scripts/topicdock.py"))
        self.assertIn("13 top-level subcommands", td_block)
        self.assertIn("references/cli-contract.md", td_block)
        self.assertIn("topicdock exit codes: 0=OK", td_block)
        self.assertIn(SENTINEL_BEGIN, td_block)
        self.assertNotIn("<!-- knowledgedock:", td_block)
        self.assertNotIn("knowledgedock", td_block.lower())
        self.assertNotIn("experiencedock", td_block.lower())

        # MS9 全名翻转：topicdock 3 行锚点同样受 ≤2,800 收紧护栏约束，
        # 且压缩后的护栏语义子串必须存活（mirror knowledgedock 的 4 子串钉法）。
        td_total = sum(len(rule) for rule in td_rules)
        self.assertLessEqual(td_total, 2800, f"topicdock wakeup rules too long: {td_total}")
        td_joined = "\n".join(td_rules)
        self.assertIn("never mount evidence", td_joined, "match 仅定位语义")
        self.assertIn("0 redundant DB lookups", td_joined, "挂载后 0 重复查库")
        self.assertIn("Subagents MUST NEVER call", td_joined, "子代理禁调用")
        self.assertIn("top-level primary Agent", td_joined, "仅顶层主 Agent 沉淀")

        # 三产品锚点预算合并断言（ed 的独立详测见 TestExperienceDockSkillAssets）
        ed = PRODUCT_SPECS["experiencedock"]
        ed_rules = mod._wakeup_rules(ed)
        for name, rules in (
            ("topicdock", td_rules),
            ("knowledgedock", kd_rules),
            ("experiencedock", ed_rules),
        ):
            total = sum(len(rule) for rule in rules)
            self.assertLessEqual(total, 2800, f"{name} wakeup rules too long: {total}")
            self.assertEqual(len(rules), 3, name)


class TestToolFlagClientMatrix(ProductSpecInstallBase):
    """AC14：`--tool X` × `{Cursor only, Grok only, Cursor+Grok}` 双向字节隔离。"""

    def test_resolve_state_dir_per_spec_pins_and_kd_none_fallback(self):
        mod = self._fresh_install_module()
        from adapters.product import PRODUCT_SPECS

        topicdock = PRODUCT_SPECS["topicdock"]
        knowledgedock = PRODUCT_SPECS["knowledgedock"]
        ed = PRODUCT_SPECS["experiencedock"]
        state_home = Path(os.environ["XDG_STATE_HOME"])
        self.assertEqual(mod.resolve_state_dir(topicdock), state_home / "topicdock")
        self.assertEqual(mod.resolve_state_dir(ed), state_home / "experiencedock")
        # knowledgedock 边界（state_dir_name=None）：fail-safe 回落默认产品 topicdock 根，
        # 与无参调用同根——绝不静默重定向到别的目录。
        self.assertEqual(mod.resolve_state_dir(knowledgedock), mod.resolve_state_dir())
        self.assertEqual(mod.resolve_state_dir(knowledgedock).name, "topicdock")

    _CLIENT_CASES = (
        ("cursor",),
        ("grok",),
        ("cursor", "grok"),
    )

    def test_td_install_kd_install_and_kd_uninstall_leave_td_byte_identical(self):
        for index, clients in enumerate(self._CLIENT_CASES):
            client_arg = ",".join(clients)
            dest = self.tmp_root / f"matrix-td-first-{index}"
            proc = run_install(
                "--tool", "topicdock", "--client", client_arg, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self._assert_kd_installed_state(dest, clients, present=False)
            td_snapshot = self._product_dest_snapshot(dest, "topicdock")
            self.assertTrue(any(td_snapshot["markers"].values()))
            # kd 安装/卸载不得创建或改动 topicdock 命名清单（cursor 受 M5 钩子接线
            # 影响清单合法存在；字节级 0 干扰断言保持原意）
            td_manifest = dest / "managed-hooks.json"
            td_manifest_bytes = (
                td_manifest.read_bytes() if td_manifest.is_file() else None
            )

            proc = run_install(
                "--tool", "knowledgedock", "--client", client_arg, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self._assert_kd_installed_state(dest, clients, present=True)
            kd_snapshot = self._product_dest_snapshot(dest, "knowledgedock")
            self.assertEqual(
                self._product_dest_snapshot(dest, "topicdock"),
                td_snapshot,
                f"安装 knowledgedock 不得改动 topicdock 产物: {clients}",
            )
            # per-product cursor<->grok 去重独立
            if "cursor" in clients:
                self.assertIsNotNone(kd_snapshot["rules"]["cursor/rules/knowledgedock.mdc"])
                self.assertIsNotNone(td_snapshot["rules"]["cursor/rules/topicdock.mdc"])
            if "grok" in clients:
                if "cursor" in clients:
                    self.assertIsNone(kd_snapshot["rules"]["grok/rules/knowledgedock.md"])
                    self.assertIsNone(td_snapshot["rules"]["grok/rules/topicdock.md"])
                else:
                    self.assertIsNotNone(kd_snapshot["rules"]["grok/rules/knowledgedock.md"])
                    self.assertIsNotNone(td_snapshot["rules"]["grok/rules/topicdock.md"])
            if td_manifest_bytes is None:
                self.assertFalse(
                    td_manifest.is_file(), "kd 安装不得创建 topicdock 命名清单")
            else:
                self.assertEqual(
                    td_manifest.read_bytes(), td_manifest_bytes,
                    "kd 安装不得改动 topicdock 命名清单",
                )

            proc = run_install(
                "--uninstall", "--tool", "knowledgedock",
                "--client", client_arg, "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self.assertEqual(
                self._product_dest_snapshot(dest, "topicdock"),
                td_snapshot,
                f"卸载 knowledgedock 不得改动 topicdock 产物: {clients}",
            )
            self._assert_kd_installed_state(dest, clients, present=False)
            if td_manifest_bytes is None:
                self.assertFalse(td_manifest.is_file())
            else:
                self.assertEqual(
                    td_manifest.read_bytes(), td_manifest_bytes,
                    "kd 卸载不得改动 topicdock 命名清单",
                )
            for relpath in (
                "cursor/rules/knowledgedock.mdc",
                "grok/rules/knowledgedock.md",
                "rules/knowledgedock.md",
            ):
                self.assertFalse((dest / relpath).exists(), relpath)

    def test_kd_install_td_install_and_td_uninstall_leave_kd_byte_identical(self):
        for index, clients in enumerate(self._CLIENT_CASES):
            client_arg = ",".join(clients)
            dest = self.tmp_root / f"matrix-kd-first-{index}"
            proc = run_install(
                "--tool", "knowledgedock", "--client", client_arg, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            kd_snapshot = self._product_dest_snapshot(dest, "knowledgedock")
            self.assertTrue(any(kd_snapshot["markers"].values()))

            proc = run_install(
                "--tool", "topicdock", "--client", client_arg, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self.assertEqual(
                self._product_dest_snapshot(dest, "knowledgedock"),
                kd_snapshot,
                f"安装 topicdock 不得改动 knowledgedock 产物: {clients}",
            )
            self.assertTrue((dest / "topicdock" / "SKILL.md").is_file())
            self.assertTrue(any(
                (dest / client / ".topicdock-installed").is_file() for client in clients
            ))

            proc = run_install(
                "--uninstall", "--tool", "topicdock",
                "--client", client_arg, "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self.assertEqual(
                self._product_dest_snapshot(dest, "knowledgedock"),
                kd_snapshot,
                f"卸载 topicdock 不得改动 knowledgedock 产物: {clients}",
            )
            self.assertFalse((dest / "topicdock").exists())
            for client in clients:
                self.assertFalse((dest / client / ".topicdock-installed").exists())

    def test_all_then_uninstall_kd_matches_td_only_fixture_bytes(self):
        dest_td = self.tmp_root / "all-vs-td-only" / "td-only"
        dest_all = self.tmp_root / "all-vs-td-only" / "all"
        proc = run_install(
            "--tool", "topicdock", "--client", "all", "--dest", str(dest_td)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = run_install("--tool", "all", "--client", "all", "--dest", str(dest_all))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # --tool all 先 knowledgedock 后 topicdock
        out = proc.stdout
        self.assertGreaterEqual(out.find("[knowledgedock]"), 0, out)
        self.assertGreater(out.find("[topicdock]"), out.find("[knowledgedock]"), out)

        td_only = self._product_dest_snapshot(dest_td, "topicdock", include_hooks=True)
        td_in_all = self._product_dest_snapshot(dest_all, "topicdock", include_hooks=True)
        self.assertEqual(td_in_all, td_only)

        proc = run_install(
            "--uninstall", "--tool", "knowledgedock",
            "--client", "all", "--dest", str(dest_all),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._product_dest_snapshot(dest_all, "topicdock", include_hooks=True),
            td_only,
        )
        # 共享守则文件逐字节等于 td-only 夹具（knowledgedock 块清理无残留空行）
        for relpath in ("rules/AGENTS.md", "rules/CLAUDE.md"):
            self.assertEqual(
                self._shared_file_bytes(dest_all, relpath, dest_all),
                self._shared_file_bytes(dest_td, relpath, dest_td),
                relpath,
            )
        self._assert_kd_installed_state(dest_all, ALL_CLIENTS, present=False)
        self.assertFalse((dest_all / "rules" / "knowledgedock.md").exists())
        self.assertFalse((dest_all / "cursor" / "rules" / "knowledgedock.mdc").exists())
        self.assertFalse((dest_all / "grok" / "rules" / "knowledgedock.md").exists())
        for client in ALL_CLIENTS:
            self.assertFalse(
                (dest_all / client / "commands" / "knowledgedock.md").exists()
            )
        proc = run_install("--verify", "--tool", "topicdock", "--dest", str(dest_all))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_tool_all_matrix_runs_kd_first_and_kd_uninstall_matches_td_only_bytes(self):
        for index, clients in enumerate(self._CLIENT_CASES):
            client_arg = ",".join(clients)
            dest_td = self.tmp_root / f"all-matrix-{index}-td-only"
            dest_all = self.tmp_root / f"all-matrix-{index}-all"
            proc = run_install(
                "--tool", "topicdock", "--client", client_arg, "--dest", str(dest_td)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            td_only = self._product_dest_snapshot(dest_td, "topicdock")

            proc = run_install(
                "--tool", "all", "--client", client_arg, "--dest", str(dest_all)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            out = proc.stdout
            kd_start = out.find("[knowledgedock] KnowledgeDock (knowledgedock)")
            kd_done = out.find("[knowledgedock] KnowledgeDock 安装/升级完成")
            td_start = out.find("[topicdock] TopicDock (topicdock)")
            td_done = out.find("[topicdock] TopicDock 安装/升级完成")
            self.assertGreaterEqual(kd_start, 0, out)
            self.assertGreater(kd_done, kd_start, out)
            self.assertGreater(td_start, kd_done, f"knowledgedock 必须先于 topicdock 完成: {out}")
            self.assertGreater(td_done, td_start, out)
            self.assertEqual(
                self._product_dest_snapshot(dest_all, "topicdock"),
                td_only,
                f"--tool all 的 topicdock 结果必须等于 td-only 夹具: {clients}",
            )
            self._assert_kd_installed_state(dest_all, clients, present=True)

            proc = run_install(
                "--uninstall", "--tool", "knowledgedock",
                "--client", client_arg, "--dest", str(dest_all),
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            self.assertEqual(
                self._product_dest_snapshot(dest_all, "topicdock"),
                td_only,
                f"从 all 卸 knowledgedock 后 topicdock 必须逐字节等于 td-only 夹具: {clients}",
            )
            self._assert_kd_installed_state(dest_all, clients, present=False)
            for relpath in (
                "cursor/rules/knowledgedock.mdc",
                "grok/rules/knowledgedock.md",
                "rules/knowledgedock.md",
            ):
                self.assertFalse((dest_all / relpath).exists(), relpath)

    def test_all_installs_kd_first_and_aborts_before_touching_td_on_kd_failure(self):
        for index, clients in enumerate(self._CLIENT_CASES):
            client_arg = ",".join(clients)
            dest = self.tmp_root / f"abort-fresh-{index}"
            dest.mkdir()
            blocker = dest / "knowledgedock"
            blocker.write_text("blocked\n", encoding="utf-8")
            proc = run_install(
                "--tool", "all", "--client", client_arg, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 1, (clients, proc.stdout + proc.stderr))
            self.assertEqual(blocker.read_text(encoding="utf-8"), "blocked\n")
            self.assertFalse((dest / "topicdock").exists(), f"knowledgedock 失败时不得创建 topicdock 技能树: {clients}")
            for client in clients:
                self.assertFalse((dest / client / ".topicdock-installed").exists())
                self.assertFalse((dest / client / ".knowledgedock-installed").exists())
            self.assertFalse((dest / "cursor" / "rules" / "topicdock.mdc").exists())
            self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists())

            # 既有 topicdock 安装保持逐字节不变
            dest2 = self.tmp_root / f"abort-existing-{index}"
            proc = run_install(
                "--tool", "topicdock", "--client", client_arg, "--dest", str(dest2)
            )
            self.assertEqual(proc.returncode, 0, (clients, proc.stderr))
            before = self._product_dest_snapshot(dest2, "topicdock")
            (dest2 / "knowledgedock").write_text("blocked\n", encoding="utf-8")
            proc = run_install(
                "--tool", "all", "--client", client_arg, "--dest", str(dest2)
            )
            self.assertEqual(proc.returncode, 1, (clients, proc.stdout + proc.stderr))
            self.assertEqual(self._product_dest_snapshot(dest2, "topicdock"), before)
            for client in clients:
                self.assertFalse((dest2 / client / ".knowledgedock-installed").exists())
            self.assertFalse((dest2 / "cursor" / "rules" / "knowledgedock.mdc").exists())
            self.assertFalse((dest2 / "grok" / "rules" / "knowledgedock.md").exists())

    def test_invalid_tool_value_exits_2(self):
        proc = run_install("--tool", "bogus", "--client", "cursor")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_upgrade_only_all_installs_kd_on_td_installed_clients(self):
        dest = self.tmp_root / "upgrade-old-td"
        proc = run_install(
            "--tool", "topicdock", "--client", "cursor,trae", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((dest / "trae" / "hooks.json").is_file())
        td_before = self._product_dest_snapshot(dest, "topicdock", include_hooks=False)

        proc = run_install("--upgrade-only", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for client in ("cursor", "trae"):
            self.assertTrue((dest / client / ".knowledgedock-installed").is_file())
        for client in ("claude", "opencode", "codex", "trae-cn", "grok"):
            self.assertFalse((dest / client / ".knowledgedock-installed").exists())
        self.assertTrue((dest / "knowledgedock" / "SKILL.md").is_file())
        self.assertEqual(
            self._product_dest_snapshot(dest, "topicdock", include_hooks=False),
            td_before,
        )
        hooks = json.loads((dest / "trae" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(hooks["hooks"]),
            {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"},
        )

        proc = run_install(
            "--tool", "knowledgedock", "--upgrade-only", "--dest",
            str(self.tmp_root / "upgrade-no-kd"),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("未检测到已安装的 KnowledgeDock 客户端", proc.stderr)

    def test_kd_uninstall_from_all_clients_leaves_nonmatching_rule_dirs_clean(self):
        dest = self.tmp_root / "all-cleanup"
        self.assertEqual(
            run_install("--tool", "all", "--client", "all", "--dest", str(dest)).returncode,
            0,
        )
        self.assertEqual(
            run_install(
                "--uninstall", "--tool", "knowledgedock",
                "--client", "all", "--dest", str(dest),
            ).returncode,
            0,
        )
        for client_dir, expected in (
            ("cursor", ["experiencedock.mdc", "topicdock.mdc"]), ("grok", [])
        ):
            rules = dest / client_dir / "rules"
            leftovers = sorted(p.name for p in rules.iterdir()) if rules.is_dir() else []
            self.assertEqual(leftovers, expected, client_dir)
        self.assertTrue((dest / "rules" / "topicdock.md").is_file())
        self.assertFalse((dest / "rules" / "knowledgedock.md").exists())
        self.assertTrue((dest / "opencode" / "plugins" / "topicdock").is_dir())


class TestUpgradeManifestAndBootstrap(ProductSpecInstallBase):
    """`.managed-manifest.json`、受管文件淘汰与首升级引导。"""

    def test_first_upgrade_bootstrap_mechanism_with_injected_test_only_spec(self):
        """TEST-ONLY spec 注入验证引导机制：精确哈希清理；哨兵命中但已编辑则保留并告警。

        生产 `PRODUCT_SPECS` 的退役表在 v1 为空（无历史退役受管文件）；本用例
        自行构造仅测试用的 `RetiredLegacyFile` 条目（非从生产表导入）。
        """
        import dataclasses
        import types

        from adapters import base as adapters_base
        from adapters.product import PRODUCT_SPECS, RetiredLegacyFile

        # TEST-ONLY fixture values (never present in production specs)
        exact_sentinel = "<!-- test-only:retired-exact -->"
        exact_content = f"{exact_sentinel}\n# test-only retired asset\n"
        exact_sha = hashlib.sha256(exact_content.encode("utf-8")).hexdigest()
        edited_sentinel = "<!-- test-only:retired-edited -->"
        historical_content = f"{edited_sentinel}\n# test-only historical asset\n"
        historical_sha = hashlib.sha256(historical_content.encode("utf-8")).hexdigest()
        edited_content = f"{edited_sentinel}\n# user edited this retired file\n"

        td_spec = PRODUCT_SPECS["topicdock"]
        test_spec = dataclasses.replace(
            td_spec,
            retired_legacy_files=(
                RetiredLegacyFile(
                    relpath="references/retired-exact.md",
                    sentinel=exact_sentinel,
                    sha256=exact_sha,
                ),
                RetiredLegacyFile(
                    relpath="references/retired-edited.md",
                    sentinel=edited_sentinel,
                    sha256=historical_sha,
                ),
            ),
        )
        skills_root = self.tmp_root / "bootstrap-skills"
        skill = skills_root / test_spec.skill_dir_name
        refs = skill / "references"
        refs.mkdir(parents=True)
        exact = skill / "references" / "retired-exact.md"
        exact.write_text(exact_content, encoding="utf-8")
        edited = skill / "references" / "retired-edited.md"
        edited.write_text(edited_content, encoding="utf-8")
        foreign = refs / "user-notes.md"
        foreign.write_text("# my notes\n", encoding="utf-8")

        ctx = types.SimpleNamespace(
            spec=test_spec,
            dest=None,
            skill_md=td_spec.skill_md,
            references_dir=td_spec.references_dir,
            engine_path=td_spec.engine_path,
            hook_script_source=td_spec.hook_script_source,
            template_path=td_spec.template_path,
            notes=[],
        )
        stub_adapter = types.SimpleNamespace(skills_root=lambda _ctx: skills_root)
        adapters_base.install_skill_tree(stub_adapter, ctx)

        self.assertFalse(exact.exists(), "精确匹配历史哈希的退役受管文件应被清理")
        self.assertEqual(edited.read_text(encoding="utf-8"), edited_content,
                         "命中哨兵但哈希不符（用户已改）必须逐字节保留")
        self.assertEqual(foreign.read_text(encoding="utf-8"), "# my notes\n")
        joined_notes = "\n".join(ctx.notes)
        self.assertIn("已清理", joined_notes)
        self.assertIn("references/retired-exact.md", joined_notes)
        self.assertIn("保留", joined_notes)
        self.assertIn("references/retired-edited.md", joined_notes)
        self.assertIn("哈希", joined_notes)
        manifest = json.loads(
            (skill / ".managed-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["v"], 1)
        self.assertEqual(manifest["tool"], "topicdock")
        self.assertEqual(set(manifest["files"]), set(SKILL_DIR_FILES))
        for relpath, sha in manifest["files"].items():
            self.assertEqual(
                hashlib.sha256((skill / relpath).read_bytes()).hexdigest(), sha, relpath
            )

    def test_production_v1_retired_table_is_empty_and_first_install_keeps_user_files(self):
        """v1 生产契约：没有任何历史退役受管文件，旧路径候选文件在首装时原样保留。"""
        from adapters.product import PRODUCT_SPECS

        self.assertEqual(PRODUCT_SPECS["topicdock"].retired_legacy_files, ())
        self.assertEqual(PRODUCT_SPECS["knowledgedock"].retired_legacy_files, ())
        dest = self.tmp_root / "bootstrap-production"
        skill = dest / "topicdock"
        candidate = skill / "references" / "knowledge-dimension.md"
        candidate.parent.mkdir(parents=True)
        original = "<!-- topicdock:knowledge-dimension -->\nlegacy-looking user file\n"
        candidate.write_text(original, encoding="utf-8")
        foreign = skill / "references" / "user-notes.md"
        foreign.write_text("# my notes\n", encoding="utf-8")

        proc = run_install(
            "--tool", "topicdock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(candidate.is_file(), "v1 生产表为空，任何旧路径候选都必须保留")
        self.assertEqual(candidate.read_text(encoding="utf-8"), original)
        self.assertEqual(foreign.read_text(encoding="utf-8"), "# my notes\n")
        manifest = json.loads(
            (skill / ".managed-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(manifest["files"]), set(SKILL_DIR_FILES))
        self.assertNotIn("references/knowledge-dimension.md", manifest["files"])

    def test_upgrade_prunes_only_manifest_listed_obsolete_files(self):
        dest = self.tmp_root / "manifest-prune"
        proc = run_install(
            "--tool", "topicdock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        skill = dest / "topicdock"
        manifest_path = skill / ".managed-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        obsolete = skill / "references" / "old-shipped-guide.md"
        obsolete.write_text("# retired shipped guide\n", encoding="utf-8")
        manifest["files"]["references/old-shipped-guide.md"] = hashlib.sha256(
            obsolete.read_bytes()
        ).hexdigest()
        user_edited = skill / "references" / "edited-managed.md"
        user_edited.write_text("# user edited this file\n", encoding="utf-8")
        manifest["files"]["references/edited-managed.md"] = "0" * 64
        foreign = skill / "references" / "foreign-notes.md"
        foreign.write_text("# foreign notes\n", encoding="utf-8")
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        proc = run_install(
            "--tool", "topicdock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(obsolete.exists(), "manifest 记录且哈希未变的旧受管文件应淘汰")
        self.assertTrue(user_edited.is_file(), "用户已改文件（哈希不符）绝不得删除")
        self.assertEqual(user_edited.read_text(encoding="utf-8"), "# user edited this file\n")
        self.assertTrue(foreign.is_file(), "未记录在 manifest 的外来文件必须保留")
        refreshed = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(set(refreshed["files"]), set(SKILL_DIR_FILES))
        self.assertNotIn("references/old-shipped-guide.md", refreshed["files"])
        self.assertNotIn("references/edited-managed.md", refreshed["files"])


class TestKnowledgeDockDistribution(ProductSpecInstallBase):
    """knowledgedock 资产落位、7 客户端 0 钩子、仅 topicdock 钩子接线。"""

    def test_knowledgedock_assets_and_zero_hooks_across_all_seven_clients(self):
        dest = self.tmp_root / "kd-all"
        proc = run_install(
            "--tool", "knowledgedock", "--client", "all", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tree = dest / "knowledgedock"
        for relpath in KD_SKILL_DIR_FILES:
            self.assertTrue((tree / relpath).is_file(), relpath)
        self.assertFalse((tree / "scripts" / "topicdock.py").exists())
        self.assertFalse((tree / "scripts" / "topicdock_hook.py").exists())
        self.assertFalse((tree / "scripts" / "layers").exists())
        self.assertTrue(os.access(tree / "scripts" / "knowledgedock.py", os.X_OK))

        manifest = json.loads(
            (tree / ".managed-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["tool"], "knowledgedock")
        self.assertEqual(set(manifest["files"]), set(KD_SKILL_DIR_FILES))
        for relpath, sha in manifest["files"].items():
            self.assertEqual(
                hashlib.sha256((tree / relpath).read_bytes()).hexdigest(), sha, relpath
            )

        kd_template = (
            _REPO_ROOT / "tools" / "knowledgedock" / "templates" / "knowledgedock-command.md"
        ).read_text(encoding="utf-8")
        # 哨兵位于 frontmatter 之后第一行（与 topicdock 命令模板同一约定）
        kd_lines = kd_template.splitlines()
        kd_closing = kd_lines.index("---", 1)  # frontmatter 结束行
        self.assertEqual(kd_lines[kd_closing + 1], KD_COMMAND_SENTINEL)
        for client in ("claude", "opencode", "trae", "trae-cn"):
            command = dest / client / "commands" / "knowledgedock.md"
            self.assertEqual(command.read_text(encoding="utf-8"), kd_template, client)
            self.assertFalse((dest / client / "commands" / "topicdock.md").exists())
        for client in ALL_CLIENTS:
            self.assertTrue((dest / client / ".knowledgedock-installed").is_file())
            self.assertFalse((dest / client / ".topicdock-installed").exists())

        # 7 客户端 0 钩子：无 managed-hooks.json / hooks.json / opencode 插件
        self.assertFalse((dest / "managed-hooks.json").exists())
        for client in ("trae", "trae-cn"):
            self.assertFalse((dest / client / "hooks.json").exists())
        self.assertFalse((dest / "opencode" / "plugins").exists())
        self.assertFalse((dest / "topicdock").exists())

        # 独立哨兵：knowledgedock 规则块存在且不含 topicdock 块
        cursor_rule = dest / "cursor" / "rules" / "knowledgedock.mdc"
        self.assertTrue(cursor_rule.is_file())
        cursor_text = cursor_rule.read_text(encoding="utf-8")
        self.assertIn(KD_RULE_MANAGED_SENTINEL, cursor_text)
        self.assertIn(KD_SENTINEL_BEGIN, cursor_text)
        self.assertIn("dest/knowledgedock".replace("dest", str(dest)), cursor_text)
        self.assertIn("alwaysApply: true", cursor_text)
        self.assertFalse((dest / "grok" / "rules" / "knowledgedock.md").exists())
        trae_rule = dest / "rules" / "knowledgedock.md"
        self.assertIn(KD_SENTINEL_BEGIN, trae_rule.read_text(encoding="utf-8"))
        for name in ("AGENTS.md", "CLAUDE.md"):
            text = (dest / "rules" / name).read_text(encoding="utf-8")
            self.assertIn(KD_SENTINEL_BEGIN, text, name)
            self.assertIn(KD_SENTINEL_END, text, name)
            self.assertNotIn(SENTINEL_BEGIN, text, name)
            self.assertEqual(text.count(KD_SENTINEL_BEGIN), 1, name)

        # 升级保留外来文件（knowledgedock 目录内）
        foreign = tree / "references" / "my-kd-notes.md"
        foreign.write_text("# my knowledgedock notes\n", encoding="utf-8")
        proc = run_install(
            "--tool", "knowledgedock", "--client", "all", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(foreign.read_text(encoding="utf-8"), "# my knowledgedock notes\n")

    def test_topicdock_hook_wiring_unchanged_under_tool_all(self):
        dest = self.tmp_root / "all-hooks"
        proc = run_install("--tool", "all", "--client", "all", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = json.loads(
            (dest / "managed-hooks.json").read_text(encoding="utf-8")
        )
        self.assertTrue(manifest["hooks"])
        for entry in manifest["hooks"]:
            self.assertIn("/topicdock/scripts/topicdock_hook.py", entry["hook_script_path"])
            self.assertNotIn("knowledgedock", entry["hook_script_path"])
            self.assertIn("topicdock", entry["config_path"])
        for client in ("trae", "trae-cn"):
            data = json.loads(
                (dest / client / "hooks.json").read_text(encoding="utf-8")
            )
            text = json.dumps(data, ensure_ascii=False)
            self.assertIn("--managed-by topicdock", text)
            self.assertIn("topicdock_hook.py", text)
            self.assertNotIn("--managed-by knowledgedock", text)
            self.assertNotIn("knowledgedock.py", text)
        plugin = dest / "opencode" / "plugins" / "topicdock"
        self.assertTrue((plugin / "plugin-config.json").is_file())
        config = json.loads(
            (plugin / "plugin-config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(config["managed_by"], "topicdock")
        self.assertIn("/topicdock/scripts/topicdock_hook.py", config["hook_script"])
        self.assertFalse((dest / "opencode" / "plugins" / "knowledgedock").exists())


class TestLegacyKnowledgeWarningAndDedup(ProductSpecInstallBase):
    """遗留知识库警告（非致命）与 per-product Cursor<->Grok 去重。"""

    def test_topicdock_only_warns_when_legacy_knowledge_exists_without_kd(self):
        proc = run_install("--tool", "topicdock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("警告", proc.stdout)
        self.assertNotIn("knowledgedock migrate-topicdock", proc.stdout)

        legacy = self.home_dir / ".topicdock" / "knowledge"
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "legacy-doc.md").write_text("# legacy\n", encoding="utf-8")
        proc = run_install("--tool", "topicdock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("警告", proc.stdout)
        self.assertIn("--tool all", proc.stdout)
        self.assertIn("knowledgedock migrate-topicdock", proc.stdout)
        self.assertIn(str(legacy), proc.stdout)
        self.assertTrue((self.home_dir / ".cursor" / "skills" / "topicdock" / "SKILL.md").is_file())

        proc = run_install("--tool", "knowledgedock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = run_install("--tool", "topicdock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("警告", proc.stdout)
        self.assertNotIn("knowledgedock migrate-topicdock", proc.stdout)

    def test_cursor_grok_dedup_works_independently_per_product(self):
        dest = self.tmp_root / "dedup-products"
        proc = run_install(
            "--tool", "knowledgedock", "--client", "cursor,grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        kd_cursor = dest / "cursor" / "rules" / "knowledgedock.mdc"
        self.assertTrue(kd_cursor.is_file())
        self.assertIn(KD_SENTINEL_BEGIN, kd_cursor.read_text(encoding="utf-8"))
        self.assertFalse((dest / "grok" / "rules" / "knowledgedock.md").exists())

        proc = run_install(
            "--tool", "topicdock", "--client", "cursor,grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        td_cursor = dest / "cursor" / "rules" / "topicdock.mdc"
        self.assertTrue(td_cursor.is_file())
        self.assertIn(SENTINEL_BEGIN, td_cursor.read_text(encoding="utf-8"))
        self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists())
        td_cursor_bytes = td_cursor.read_bytes()
        kd_cursor_bytes = kd_cursor.read_bytes()

        # 卸载 knowledgedock cursor：knowledgedock grok 规则物化；topicdock 规则文件逐字节不变
        proc = run_install(
            "--uninstall", "--tool", "knowledgedock",
            "--client", "cursor", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(kd_cursor.exists())
        kd_grok = dest / "grok" / "rules" / "knowledgedock.md"
        self.assertTrue(kd_grok.is_file())
        kd_grok_text = kd_grok.read_text(encoding="utf-8")
        self.assertIn(KD_SENTINEL_BEGIN, kd_grok_text)
        self.assertNotIn(SENTINEL_BEGIN, kd_grok_text)
        self.assertIn(str(dest / "knowledgedock" / "scripts" / "knowledgedock.py"), kd_grok_text)
        self.assertEqual(td_cursor.read_bytes(), td_cursor_bytes)
        self.assertFalse((dest / "grok" / "rules" / "topicdock.md").exists())

        # 卸载 topicdock cursor：topicdock grok 规则物化；knowledgedock grok 规则逐字节不变
        kd_grok_bytes = kd_grok.read_bytes()
        proc = run_install(
            "--uninstall", "--tool", "topicdock",
            "--client", "cursor", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(td_cursor.exists())
        td_grok = dest / "grok" / "rules" / "topicdock.md"
        self.assertTrue(td_grok.is_file())
        td_grok_text = td_grok.read_text(encoding="utf-8")
        self.assertIn(SENTINEL_BEGIN, td_grok_text)
        self.assertIn(str(dest / "topicdock" / "scripts" / "topicdock.py"), td_grok_text)
        self.assertEqual(kd_grok.read_bytes(), kd_grok_bytes)
        self.assertEqual(kd_cursor.exists(), False)

    def test_symlinks_per_tool_and_kd_uninstall_leaves_td_symlink_and_tree(self):
        proc = run_install("--tool", "topicdock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        bin_dir = self.home_dir / ".local" / "bin"
        td_link = bin_dir / "topicdock"
        kd_link = bin_dir / "knowledgedock"
        self.assertTrue(td_link.is_symlink())
        self.assertFalse(kd_link.exists() or kd_link.is_symlink())
        td_target = os.readlink(td_link)
        td_skill = self.home_dir / ".cursor" / "skills" / "topicdock"
        td_before = _snapshot_tree(td_skill, self.home_dir)

        proc = run_install("--tool", "knowledgedock", "--client", "cursor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(kd_link.is_symlink())
        self.assertIn("knowledgedock", os.readlink(kd_link))
        self.assertEqual(os.readlink(td_link), td_target)
        self.assertEqual(_snapshot_tree(td_skill, self.home_dir), td_before)

        proc = run_install(
            "--uninstall", "--tool", "knowledgedock", "--client", "cursor"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(kd_link.exists() or kd_link.is_symlink())
        self.assertTrue(td_link.is_symlink())
        self.assertEqual(os.readlink(td_link), td_target)
        self.assertEqual(_snapshot_tree(td_skill, self.home_dir), td_before)
        self.assertFalse(
            (self.home_dir / ".cursor" / "skills" / "knowledgedock").exists()
        )
        self.assertFalse(
            (self.home_dir / ".cursor" / "rules" / "knowledgedock.mdc").exists()
        )
        self.assertTrue(
            (self.home_dir / ".cursor" / "rules" / "topicdock.mdc").is_file()
        )


class TestMalformedSharedBlockFailSafe(ProductSpecInstallBase):
    """F3：残缺共享哨兵块（缺结束哨兵）必须 fail-safe 跳过，绝不误删另一产品块。"""

    def test_peer_uninstall_malformed_block_no_false_repoint_note(self):
        """R1：两个同组客户端其一卸载时，残缺块不得出现“已改指向”假成功提示。"""
        from adapters.product import PRODUCT_SPECS

        for index, tool in enumerate(("topicdock", "knowledgedock")):
            spec = PRODUCT_SPECS[tool]
            dest = self.tmp_root / f"malformed-peer-uninstall-{index}"
            proc = run_install(
                "--tool", tool, "--client", "opencode,codex", "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            rule = dest / "rules" / "AGENTS.md"
            text = rule.read_text(encoding="utf-8")
            self.assertIn(spec.sentinel_begin, text)
            self.assertIn(spec.sentinel_end, text)
            rule.write_text(text.replace(spec.sentinel_end, "", 1), encoding="utf-8")
            before = rule.read_bytes()

            proc = run_install(
                "--uninstall", "--tool", tool, "--client", "codex",
                "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertEqual(rule.read_bytes(), before, tool)
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertNotIn("守则块保留并改指向", proc.stdout, tool)
            self.assertNotIn("改指向", proc.stdout, tool)

    def _seed_malformed_preceding_peer(self, dest, malformed_tool, peer_tool):
        from adapters.product import PRODUCT_SPECS

        proc = run_install(
            "--tool", peer_tool, "--client", "opencode", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rule = dest / "rules" / "AGENTS.md"
        peer_spec = PRODUCT_SPECS[peer_tool]
        malformed_spec = PRODUCT_SPECS[malformed_tool]
        peer_block = _extract_block(
            rule.read_text(encoding="utf-8"),
            peer_spec.sentinel_begin,
            peer_spec.sentinel_end,
        )
        self.assertIsNotNone(peer_block)
        malformed = (
            f"{malformed_spec.sentinel_begin}\n"
            "<!-- malformed incomplete block (missing end sentinel) -->\n"
        )
        rule.write_text(malformed + peer_block + "\n", encoding="utf-8")
        return rule, peer_block, malformed, peer_spec

    def test_install_and_uninstall_skip_incomplete_block_preserving_peer_both_orders(self):
        for index, (malformed_tool, peer_tool) in enumerate(
            (
                ("topicdock", "knowledgedock"),
                ("knowledgedock", "topicdock"),
            )
        ):
            dest = self.tmp_root / f"malformed-{index}"
            rule, peer_block, malformed, peer_spec = self._seed_malformed_preceding_peer(
                dest, malformed_tool, peer_tool
            )
            before = rule.read_bytes()

            proc = run_install(
                "--tool", malformed_tool, "--client", "opencode", "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                rule.read_bytes(), before,
                f"install {malformed_tool}: 残缺块文件必须原样保留",
            )
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertEqual(
                _extract_block(
                    rule.read_text(encoding="utf-8"),
                    peer_spec.sentinel_begin,
                    peer_spec.sentinel_end,
                ),
                peer_block,
                f"install {malformed_tool}: 同伴块必须逐字节保留",
            )

            proc = run_install(
                "--tool", malformed_tool, "--client", "opencode",
                "--uninstall", "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                rule.read_bytes(), before,
                f"uninstall {malformed_tool}: 残缺块文件必须原样保留",
            )
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertEqual(
                _extract_block(
                    rule.read_text(encoding="utf-8"),
                    peer_spec.sentinel_begin,
                    peer_spec.sentinel_end,
                ),
                peer_block,
                f"uninstall {malformed_tool}: 同伴块必须逐字节保留",
            )
            self.assertTrue(rule.read_text(encoding="utf-8").startswith(malformed))


class TestDedupMalformedRuleReporting(ProductSpecInstallBase):
    """R2：残缺 ManagedRuleFile 保留时，去重/恢复成功提示与 grok 物化必须被抑制。"""

    def _rule_path(self, dest, spec, client):
        filename = (
            spec.cursor_rule_filename
            if client == "cursor"
            else spec.grok_rule_filename
        )
        return dest / client / "rules" / filename

    def _malformed_managed_text(self, spec):
        return (
            f"{spec.rule_managed_sentinel}\n\n"
            f"{spec.sentinel_begin}\ntruncated no end sentinel\n"
        )

    def _corrupt_block_end(self, path, end_sentinel):
        text = path.read_text(encoding="utf-8")
        self.assertIn(end_sentinel, text)
        path.write_text(text.replace(end_sentinel, "", 1), encoding="utf-8")

    def test_dedup_install_paths_keep_malformed_grok_rule_without_dedup_note(self):
        from adapters.product import PRODUCT_SPECS

        for index, tool in enumerate(("topicdock", "knowledgedock")):
            spec = PRODUCT_SPECS[tool]

            # A) GrokDedupRuleDelivery.install：--client grok 遇残缺 grok 规则
            dest = self.tmp_root / f"malformed-grok-dedup-{index}"
            self.assertEqual(
                run_install(
                    "--tool", tool, "--client", "cursor", "--dest", str(dest)
                ).returncode,
                0,
            )
            grok_rule = self._rule_path(dest, spec, "grok")
            grok_rule.parent.mkdir(parents=True, exist_ok=True)
            grok_rule.write_text(self._malformed_managed_text(spec), encoding="utf-8")
            before = grok_rule.read_bytes()
            proc = run_install(
                "--tool", tool, "--client", "grok", "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertEqual(grok_rule.read_bytes(), before, tool)
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertNotIn("不再保留", proc.stdout, tool)

            # B) CursorDedupRuleDelivery.install：--client cursor 遇残缺 grok 规则
            dest2 = self.tmp_root / f"malformed-grok-cursor-dedup-{index}"
            self.assertEqual(
                run_install(
                    "--tool", tool, "--client", "grok", "--dest", str(dest2)
                ).returncode,
                0,
            )
            grok_rule2 = self._rule_path(dest2, spec, "grok")
            self.assertTrue(grok_rule2.is_file())
            self._corrupt_block_end(grok_rule2, spec.sentinel_end)
            before2 = grok_rule2.read_bytes()
            proc = run_install(
                "--tool", tool, "--client", "cursor", "--dest", str(dest2)
            )
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertEqual(grok_rule2.read_bytes(), before2, tool)
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertNotIn("不再保留", proc.stdout, tool)

    def test_cursor_uninstall_keeps_malformed_cursor_rule_without_recovery_or_fresh_grok(self):
        from adapters.product import PRODUCT_SPECS

        for index, tool in enumerate(("topicdock", "knowledgedock")):
            spec = PRODUCT_SPECS[tool]
            dest = self.tmp_root / f"malformed-cursor-uninstall-{index}"
            self.assertEqual(
                run_install(
                    "--tool", tool, "--client", "grok", "--dest", str(dest)
                ).returncode,
                0,
            )
            self.assertEqual(
                run_install(
                    "--tool", tool, "--client", "cursor", "--dest", str(dest)
                ).returncode,
                0,
            )
            cursor_rule = self._rule_path(dest, spec, "cursor")
            grok_rule = self._rule_path(dest, spec, "grok")
            self.assertTrue(cursor_rule.is_file())
            self.assertFalse(grok_rule.exists(), "cursor 安装去重后 grok 规则应已移除")
            self._corrupt_block_end(cursor_rule, spec.sentinel_end)
            before = cursor_rule.read_bytes()

            proc = run_install(
                "--uninstall", "--tool", tool, "--client", "cursor",
                "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertEqual(cursor_rule.read_bytes(), before, tool)
            self.assertFalse(
                grok_rule.exists(),
                "残缺 cursor 规则仍保留时不得物化新的 grok 规则",
            )
            self.assertIn("缺少结束哨兵", proc.stdout)
            self.assertIn("保留原文件", proc.stdout)
            self.assertNotIn("cursor 规则已移除", proc.stdout, tool)
            self.assertNotIn("已为仍安装的 grok 恢复", proc.stdout, tool)


class TestExperienceDockInstallMatrix(ProductSpecInstallBase):
    """MS7：ed 7 客户端安装矩阵 + DP-1 项目文件不投递 + opencode 插件独立。"""

    def _skill_root(self, client: str) -> Path:
        return {
            "claude": self.home_dir / ".claude" / "skills" / "experiencedock",
            "opencode": self.home_dir / ".config" / "opencode" / "skills" / "experiencedock",
            "cursor": self.home_dir / ".cursor" / "skills" / "experiencedock",
            "codex": self.workspace_dir / ".agents" / "skills" / "experiencedock",
            "trae": self.home_dir / ".trae" / "skills" / "experiencedock",
            "trae-cn": self.home_dir / ".trae-cn" / "skills" / "experiencedock",
            "grok": self.home_dir / ".grok" / "skills" / "experiencedock",
        }[client]

    def test_ed_install_matrix_across_all_seven_clients(self):
        for index, client in enumerate(ALL_CLIENTS):
            dest = self.tmp_root / f"ed-matrix-{client}-{index}"
            # 预置外来内容：claude/codex 的项目守则文件绝不被 ed 触碰
            foreign_agents = dest / "rules" / "AGENTS.md"
            foreign_claude = dest / "rules" / "CLAUDE.md"
            for path, content in (
                (foreign_agents, "# foreign agents\n"),
                (foreign_claude, "# foreign claude\n"),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            td_plugin_keep = dest / "opencode" / "plugins" / "topicdock" / "keep.txt"
            if client == "opencode":
                td_plugin_keep.parent.mkdir(parents=True, exist_ok=True)
                td_plugin_keep.write_text("td plugin stays\n", encoding="utf-8")

            proc = run_install(
                "--tool", "experiencedock", "--client", client, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            self.assertTrue((dest / client / ".experiencedock-installed").is_file())

            tree = dest / "experiencedock"
            for rel in ED_SKILL_DIR_FILES:
                self.assertTrue((tree / rel).is_file(), f"{client} 缺少 {rel}")
            self.assertTrue(os.access(tree / "scripts" / "experiencedock.py", os.X_OK))
            manifest = json.loads(
                (tree / ".managed-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["tool"], "experiencedock")
            self.assertEqual(set(manifest["files"]), set(ED_SKILL_DIR_FILES))
            self.assertFalse((tree / "scripts" / "topicdock.py").exists())
            self.assertFalse((tree / "scripts" / "knowledgedock.py").exists())

            # 命令模板（claude/opencode/trae/trae-cn）
            if client in ("claude", "opencode", "trae", "trae-cn"):
                command = dest / client / "commands" / "experiencedock.md"
                self.assertEqual(
                    command.read_text(encoding="utf-8"),
                    ED_TEMPLATE.read_text(encoding="utf-8"),
                    client,
                )
                self.assertFalse(
                    (dest / client / "commands" / "topicdock.md").exists(), client
                )

            # DP-1：项目级守则文件绝不投递（预置外来内容字节不变）
            self.assertEqual(
                foreign_agents.read_text(encoding="utf-8"), "# foreign agents\n", client
            )
            self.assertEqual(
                foreign_claude.read_text(encoding="utf-8"), "# foreign claude\n", client
            )
            self.assertFalse(
                (self.workspace_dir / "AGENTS.md").exists(), client
            )
            self.assertFalse(
                (self.workspace_dir / "CLAUDE.md").exists(), client
            )

            # 全局/项目规则文件
            if client == "cursor":
                rule = dest / "cursor" / "rules" / "experiencedock.mdc"
                text = rule.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("---\n"), client)
                self.assertIn("alwaysApply: true", text)
                self.assertIn(ED_RULE_MANAGED_SENTINEL, text)
                self.assertIn(ED_SENTINEL_BEGIN, text)
                self.assertIn(ED_SENTINEL_END, text)
                self.assertIn(
                    str(dest / "experiencedock" / "scripts" / "experiencedock.py"), text
                )
            if client == "grok":
                rule = dest / "grok" / "rules" / "experiencedock.md"
                text = rule.read_text(encoding="utf-8")
                self.assertIn(ED_RULE_MANAGED_SENTINEL, text)
                self.assertIn(ED_SENTINEL_BEGIN, text)
            if client in ("trae", "trae-cn"):
                self.assertIn(
                    ED_SENTINEL_BEGIN,
                    (dest / "rules" / "experiencedock.md").read_text(encoding="utf-8"),
                )

            # 钩子：trae hooks.json 合并 --managed-by experiencedock
            if client in ("trae", "trae-cn"):
                hooks = json.loads((dest / client / "hooks.json").read_text(encoding="utf-8"))
                text = json.dumps(hooks, ensure_ascii=False)
                self.assertIn("--managed-by experiencedock", text)
                self.assertIn("experiencedock_hook.py", text)
                self.assertNotIn("--managed-by topicdock", text)

            # opencode 插件：独立目录，绝不触碰 plugins/topicdock
            if client == "opencode":
                plugin = dest / "opencode" / "plugins" / "experiencedock"
                index_js = (plugin / "index.js").read_text(encoding="utf-8")
                self.assertTrue(index_js.startswith(ED_PLUGIN_SENTINEL))
                self.assertIn('id: "experiencedock-probe"', index_js)
                config = json.loads((plugin / "plugin-config.json").read_text(encoding="utf-8"))
                self.assertEqual(config["managed_by"], "experiencedock")
                self.assertIn(
                    "/experiencedock/scripts/experiencedock_hook.py", config["hook_script"]
                )
                package = json.loads((plugin / "package.json").read_text(encoding="utf-8"))
                self.assertEqual(package["managed_by"], "experiencedock")
                self.assertEqual(
                    td_plugin_keep.read_text(encoding="utf-8"), "td plugin stays\n"
                )
                self.assertFalse((dest / "opencode" / "plugins" / "topicdock" / "index.js").exists())
            else:
                self.assertFalse(
                    (dest / "opencode" / "plugins" / "experiencedock").exists(), client
                )

            # ed 状态清单独立（仅钩子客户端写入）；绝不创建 topicdock 兼容名清单
            self.assertEqual(
                (dest / ED_HOOKS_MANIFEST).is_file(),
                client in ("opencode", "trae", "trae-cn"),
                client,
            )
            self.assertFalse((dest / "managed-hooks.json").exists(), client)

            # 对称卸载
            proc = run_install(
                "--uninstall", "--tool", "experiencedock",
                "--client", client, "--dest", str(dest),
            )
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            self.assertFalse(tree.exists(), client)
            self.assertFalse((dest / client / ".experiencedock-installed").exists())
            self.assertEqual(
                foreign_agents.read_text(encoding="utf-8"), "# foreign agents\n", client
            )
            self.assertEqual(
                foreign_claude.read_text(encoding="utf-8"), "# foreign claude\n", client
            )
            if client == "opencode":
                self.assertFalse((dest / "opencode" / "plugins" / "experiencedock").exists())
                self.assertEqual(
                    td_plugin_keep.read_text(encoding="utf-8"), "td plugin stays\n"
                )
            if client == "cursor":
                self.assertFalse((dest / "cursor" / "rules" / "experiencedock.mdc").exists())
            if client == "grok":
                self.assertFalse((dest / "grok" / "rules" / "experiencedock.md").exists())

    def test_ed_install_never_runs_watermark_gc_td_control_gates(self):
        for tool, expect_kept in (("experiencedock", True), ("topicdock", False)):
            dest = self.tmp_root / f"gc-gate-{tool}"
            watermarks = dest / "watermarks"
            watermarks.mkdir(parents=True)
            stale = watermarks / ("generic-" + "f" * 16 + ".json")
            stale.write_text("{}", encoding="utf-8")
            os.utime(stale, (time.time() - 40 * 24 * 60 * 60,) * 2)
            proc = run_install("--tool", tool, "--client", "trae", "--dest", str(dest))
            self.assertEqual(proc.returncode, 0, (tool, proc.stderr))
            self.assertEqual(
                stale.exists(), expect_kept,
                f"{tool} 安装的水位 GC 门禁错误",
            )

    def _assert_no_ed_residue(self, hooks_path: Path) -> None:
        """卸载后的共享 hooks.json 原始字节断言（绕过快照归一化的盲区）。"""
        raw = hooks_path.read_bytes()
        text = raw.decode("utf-8")
        self.assertNotIn("--managed-by experiencedock", text)
        self.assertNotIn("experiencedock_hook.py", text)
        data = json.loads(text)  # 仍须是合法 JSON
        td_commands = [
            item.get("command", "")
            for event in data.get("hooks", {}).values()
            for group in event
            if isinstance(group, dict)
            for item in group.get("hooks", [])
            if isinstance(item, dict) and isinstance(item.get("command"), str)
        ]
        td_kept = [c for c in td_commands if "--managed-by topicdock" in c]
        self.assertEqual(len(td_kept), 4, td_kept)
        self.assertTrue(all("topicdock_hook.py" in c for c in td_kept), td_kept)
        # td-only 基线恰为四事件受管包（M5：SessionStart/UserPromptSubmit/
        # PostToolUse/Stop 各一受管项）
        self.assertEqual(
            sorted(
                c.split("topicdock_hook.py ", 1)[1].split(" --managed-by", 1)[0]
                for c in td_kept
            ),
            ["post-tool-use --client trae --stdin",
             "prompt-submit --client trae --stdin",
             "session-start --client trae --stdin",
             "stop-check --client trae --stdin"],
            td_kept,
        )

    def test_ed_uninstall_leaves_zero_ed_residue_in_raw_trae_hooks_json(self):
        dest = self.tmp_root / "ed-hook-residue"
        self.assertEqual(
            run_install("--tool", "topicdock", "--client", "trae", "--dest", str(dest)).returncode,
            0,
        )
        hooks_path = dest / "trae" / "hooks.json"
        self.assertTrue(hooks_path.is_file())
        self._assert_no_ed_residue(hooks_path)  # td-only 基线同样干净

        self.assertEqual(
            run_install("--tool", "experiencedock", "--client", "trae", "--dest", str(dest)).returncode,
            0,
        )
        merged = hooks_path.read_text(encoding="utf-8")
        self.assertIn("--managed-by experiencedock", merged)  # 安装侧确曾写入
        self.assertIn("--managed-by topicdock", merged)

        self.assertEqual(
            run_install(
                "--uninstall", "--tool", "experiencedock",
                "--client", "trae", "--dest", str(dest),
            ).returncode,
            0,
        )
        self._assert_no_ed_residue(hooks_path)

    def test_ed_hook_manifest_is_namespaced_and_symmetric(self):
        dest = self.tmp_root / "ed-manifest"
        proc = run_install(
            "--tool", "experiencedock", "--client", "opencode,trae", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = json.loads(
            (dest / ED_HOOKS_MANIFEST).read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["v"], 1)
        entries = manifest["hooks"]
        self.assertEqual({entry["client"] for entry in entries}, {"opencode", "trae"})
        for entry in entries:
            self.assertTrue(
                entry["hook_script_path"].endswith(
                    "/experiencedock/scripts/experiencedock_hook.py"
                ),
                entry,
            )
            self.assertNotIn("scripts/topicdock_hook.py", entry["hook_script_path"])
            self.assertNotIn("knowledgedock", entry["hook_script_path"])
        self.assertFalse((dest / "managed-hooks.json").exists())
        proc = run_install(
            "--uninstall", "--tool", "experiencedock",
            "--client", "opencode,trae", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = json.loads(
            (dest / ED_HOOKS_MANIFEST).read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["hooks"], [])

    def test_ed_install_on_all_seven_with_td_kd_preinstalled_is_byte_isolated(self):
        dest = self.tmp_root / "ed-isolation"
        self.assertEqual(
            run_install("--tool", "topicdock", "--client", "all", "--dest", str(dest)).returncode,
            0,
        )
        self.assertEqual(
            run_install("--tool", "knowledgedock", "--client", "all", "--dest", str(dest)).returncode,
            0,
        )
        td_before = self._product_dest_snapshot(dest, "topicdock", include_hooks=True)
        kd_before = self._product_dest_snapshot(dest, "knowledgedock")
        td_hooks_manifest = (dest / "managed-hooks.json").read_bytes()

        proc = run_install("--tool", "experiencedock", "--client", "all", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._product_dest_snapshot(dest, "topicdock", include_hooks=True),
            td_before,
            "ed 安装不得改动 topicdock 产物",
        )
        self.assertEqual(
            self._product_dest_snapshot(dest, "knowledgedock"),
            kd_before,
            "ed 安装不得改动 knowledgedock 产物",
        )
        self.assertTrue((dest / ED_HOOKS_MANIFEST).is_file())
        self.assertEqual(
            (dest / "managed-hooks.json").read_bytes(), td_hooks_manifest,
            "ed 安装不得触碰 topicdock 清单",
        )
        self.assertTrue((dest / "experiencedock" / "SKILL.md").is_file())

        proc = run_install(
            "--uninstall", "--tool", "experiencedock",
            "--client", "all", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._product_dest_snapshot(dest, "topicdock", include_hooks=True),
            td_before,
            "ed 卸载不得改动 topicdock 产物",
        )
        self.assertEqual(
            self._product_dest_snapshot(dest, "knowledgedock"),
            kd_before,
            "ed 卸载不得改动 knowledgedock 产物",
        )
        self.assertFalse((dest / "experiencedock").exists())
        for client in ALL_CLIENTS:
            self.assertFalse((dest / client / ".experiencedock-installed").exists())
        self.assertEqual(
            (dest / "managed-hooks.json").read_bytes(), td_hooks_manifest,
            "ed 卸载不得触碰 topicdock 清单",
        )


class TestExperienceDockVerify(InstallLayoutTestCase):
    """`--verify` 覆盖三产品；EXPERIENCEDOCK_DIR 干扰目录零写入。"""

    def test_verify_covers_all_three_products_and_clears_ed_env(self):
        dest = self.tmp_root / "verify-all"
        self.assertEqual(
            run_install("--tool", "all", "--client", "cursor,trae,claude", "--dest", str(dest)).returncode,
            0,
        )
        proc = run_install("--verify", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[topicdock]", proc.stdout)
        self.assertIn("[knowledgedock]", proc.stdout)
        self.assertIn("[experiencedock]", proc.stdout)

    def test_tool_all_output_order_ends_with_ed(self):
        dest = self.tmp_root / "tool-order-ed"
        proc = run_install("--tool", "all", "--client", "cursor", "--dest", str(dest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        ed_start = out.find("[experiencedock] ExperienceDock (experiencedock)")
        ed_done = out.find("[experiencedock] ExperienceDock 安装/升级完成")
        td_done = out.find("[topicdock] TopicDock 安装/升级完成")
        kd_done = out.find("[knowledgedock] KnowledgeDock 安装/升级完成")
        self.assertGreaterEqual(ed_start, 0, out)
        self.assertGreater(ed_done, td_done, "ed 必须最后完成")
        self.assertGreater(td_done, kd_done, out)

    def test_ed_verify_rules_cursor_and_grok_pass_and_fail(self):
        from adapters import ADAPTER_REGISTRY
        from adapters.base import InstallContext
        from adapters.product import PRODUCT_SPECS

        ed = PRODUCT_SPECS["experiencedock"]

        def _ed_ctx(dest: Path) -> InstallContext:
            ctx = InstallContext(
                dest=dest,
                repo_root=_REPO_ROOT,
                skill_md=ed.skill_md,
                references_dir=ed.references_dir,
                engine_path=ed.engine_path,
                hook_script_source=ed.hook_script_source,
                template_path=ed.template_path,
                py_bin=sys.executable,
                hook_mode="off",
                shell="posix",
                notes=[],
                registry=ADAPTER_REGISTRY,
                spec=ed,
            )
            ctx.state_dir = dest
            ctx.watermark_dir = dest / "watermarks"
            return ctx

        for client, rule_rel in (
            ("cursor", "cursor/rules/experiencedock.mdc"),
            ("grok", "grok/rules/experiencedock.md"),
        ):
            dest = self.tmp_root / f"ed-verify-{client}"
            self.assertEqual(
                run_install(
                    "--tool", "experiencedock", "--client", client, "--dest", str(dest)
                ).returncode,
                0,
            )
            ctx = _ed_ctx(dest)
            self.assertEqual(
                ADAPTER_REGISTRY[client].verify_rules(ctx), [],
                f"{client} 规则在位时 verify_rules 应通过",
            )
            rule = dest / rule_rel
            rule.unlink()
            errors = ADAPTER_REGISTRY[client].verify_rules(ctx)
            self.assertEqual(len(errors), 1, (client, errors))
            self.assertIn(str(rule), errors[0], client)
            self.assertIn("experiencedock", errors[0], client)

    def test_verify_ed_ignores_interference_dir_from_parent_env(self):
        dest = self.tmp_root / "verify-ed"
        self.assertEqual(
            run_install(
                "--tool", "experiencedock", "--client", "cursor,claude",
                "--dest", str(dest),
            ).returncode,
            0,
        )
        interference = self.tmp_root / "interference"
        interference.mkdir()
        marker = interference / "must-not-change.json"
        marker.write_text('{"keep": true}\n', encoding="utf-8")
        before = _snapshot_tree(interference)

        backup = os.environ.get("EXPERIENCEDOCK_DIR")
        os.environ["EXPERIENCEDOCK_DIR"] = str(interference)
        try:
            proc = run_install("--verify", "--tool", "experiencedock", "--dest", str(dest))
        finally:
            if backup is None:
                os.environ.pop("EXPERIENCEDOCK_DIR", None)
            else:
                os.environ["EXPERIENCEDOCK_DIR"] = backup
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("自检通过", proc.stdout)
        self.assertIn("[experiencedock]", proc.stdout)
        self.assertIn("cursor", proc.stdout)
        self.assertEqual(_snapshot_tree(interference), before, "干扰目录必须零写入")


class TestExperienceDockMaps(InstallLayoutTestCase):
    """2B 地图注册表：installer 写注册表，去重裁决复用，卸载清理。"""

    def setUp(self) -> None:
        super().setUp()
        self._ed_env_backup = os.environ.get("EXPERIENCEDOCK_DIR")
        os.environ.pop("EXPERIENCEDOCK_DIR", None)
        self.addCleanup(self._restore_ed_env)

    def _restore_ed_env(self) -> None:
        if self._ed_env_backup is None:
            os.environ.pop("EXPERIENCEDOCK_DIR", None)
        else:
            os.environ["EXPERIENCEDOCK_DIR"] = self._ed_env_backup

    def _registry(self, dest: Path):
        path = dest / ED_MAP_REGISTRY
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _expected_store_root(self) -> str:
        return str((self.home_dir / ".experiencedock").resolve())

    def test_cursor_grok_install_registers_cursor_map_and_suppresses_grok(self):
        dest = self.tmp_root / "maps-both"
        proc = run_install(
            "--tool", "experiencedock", "--client", "cursor,grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = self._registry(dest)
        self.assertIsNotNone(data)
        self.assertEqual(data["schema_version"], 1)
        rows = {row["client"]: row for row in data["maps"]}
        self.assertEqual(set(rows), {"cursor"}, rows)
        cursor_row = rows["cursor"]
        self.assertEqual(
            cursor_row["path"], str(dest / "cursor" / "rules" / "experiencedock-map.mdc")
        )
        self.assertEqual(cursor_row["store_root"], self._expected_store_root())
        self.assertEqual(cursor_row["sentinel"], ED_MAP_SENTINEL)
        self.assertEqual(
            set(cursor_row), {"client", "path", "store_root", "sentinel"}
        )
        # grok 被抑制：无注册行、无地图文件；grok config.toml 未被创建
        self.assertFalse((dest / "grok" / "rules" / "experiencedock-map.md").exists())
        self.assertFalse((dest / "grok" / "config.toml").exists())

    def test_suppression_lifted_recovery_install_registers_grok_map(self):
        dest = self.tmp_root / "maps-recovery"
        proc = run_install(
            "--tool", "experiencedock", "--client", "cursor,grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        config = dest / "grok" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[compat.cursor]\nrules = false\n", encoding="utf-8")
        proc = run_install(
            "--tool", "experiencedock", "--client", "grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {row["client"]: row for row in self._registry(dest)["maps"]}
        self.assertEqual(set(rows), {"cursor", "grok"})
        self.assertEqual(
            rows["grok"]["path"], str(dest / "grok" / "rules" / "experiencedock-map.md")
        )
        self.assertEqual(rows["grok"]["store_root"], self._expected_store_root())

    def test_suppressed_grok_map_file_and_row_are_cleaned_on_cursor_install(self):
        dest = self.tmp_root / "maps-cleanup"
        # 预置残留：grok 注册行 + 引擎产出的 grok 地图文件（含哨兵）
        registry = dest / ED_MAP_REGISTRY
        registry.parent.mkdir(parents=True, exist_ok=True)
        stale_row = {
            "client": "grok",
            "path": str(dest / "grok" / "rules" / "experiencedock-map.md"),
            "store_root": self._expected_store_root(),
            "sentinel": ED_MAP_SENTINEL,
        }
        registry.write_text(
            json.dumps({"schema_version": 1, "maps": [stale_row]}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        grok_map = dest / "grok" / "rules" / "experiencedock-map.md"
        grok_map.parent.mkdir(parents=True, exist_ok=True)
        grok_map.write_text(f"{ED_MAP_SENTINEL}\nhint: x\n", encoding="utf-8")
        proc = run_install(
            "--tool", "experiencedock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {row["client"]: row for row in self._registry(dest)["maps"]}
        self.assertEqual(set(rows), {"cursor"})
        self.assertFalse(grok_map.exists(), "被抑制的 grok 地图文件应清理")

    def test_uninstall_removes_sentinel_map_file_and_registry_rows(self):
        dest = self.tmp_root / "maps-uninstall"
        proc = run_install(
            "--tool", "experiencedock", "--client", "cursor,grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        config = dest / "grok" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[compat.cursor]\nrules = false\n", encoding="utf-8")
        proc = run_install(
            "--tool", "experiencedock", "--client", "grok", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # 模拟引擎产出的地图文件：cursor 含哨兵、grok 为外来内容（无哨兵）
        cursor_map = dest / "cursor" / "rules" / "experiencedock-map.mdc"
        cursor_map.parent.mkdir(parents=True, exist_ok=True)
        cursor_map.write_text(
            "---\ndescription: map\n---\n" + ED_MAP_SENTINEL + "\n- x\n",
            encoding="utf-8",
        )
        foreign = dest / "grok" / "rules" / "experiencedock-map.md"
        foreign.write_text("# user notes\n", encoding="utf-8")

        proc = run_install(
            "--uninstall", "--tool", "experiencedock",
            "--client", "cursor", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(cursor_map.exists(), "含哨兵的地图文件应删除")
        self.assertTrue(
            foreign.is_file()
            and foreign.read_text(encoding="utf-8") == "# user notes\n",
            "外来地图文件绝不触碰",
        )
        rows = {row["client"] for row in self._registry(dest)["maps"]}
        self.assertNotIn("cursor", rows)
        self.assertIn("grok", rows)

        proc = run_install(
            "--uninstall", "--tool", "experiencedock",
            "--client", "grok", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {row["client"] for row in self._registry(dest)["maps"]}
        self.assertEqual(rows, set())
        self.assertTrue(foreign.is_file())

    def test_corrupt_registry_fails_safe_without_registration(self):
        dest = self.tmp_root / "maps-corrupt"
        registry = dest / ED_MAP_REGISTRY
        registry.parent.mkdir(parents=True, exist_ok=True)
        corrupt = "{not json"
        registry.write_text(corrupt, encoding="utf-8")
        proc = run_install(
            "--tool", "experiencedock", "--client", "cursor", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(registry.read_text(encoding="utf-8"), corrupt, "损坏注册表绝不覆写")
        self.assertIn("managed-maps", proc.stdout)


class TestExperienceDockProjectRuleFiles(InstallLayoutTestCase):
    """DP-1 pin：ed 在 opencode/codex/claude 上绝不投递项目守则文件。"""

    def test_ed_install_uninstall_leaves_preexisting_agents_md_byte_identical(self):
        dest = self.tmp_root / "ed-agents-md"
        self.assertEqual(
            run_install("--tool", "topicdock", "--client", "opencode", "--dest", str(dest)).returncode,
            0,
        )
        self.assertEqual(
            run_install("--tool", "knowledgedock", "--client", "opencode", "--dest", str(dest)).returncode,
            0,
        )
        agents = dest / "rules" / "AGENTS.md"
        before = agents.read_bytes()
        self.assertIn(SENTINEL_BEGIN, agents.read_text(encoding="utf-8"))
        self.assertIn(KD_SENTINEL_BEGIN, agents.read_text(encoding="utf-8"))

        proc = run_install(
            "--tool", "experiencedock", "--client", "opencode", "--dest", str(dest)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(agents.read_bytes(), before, "ed 安装不得改动 AGENTS.md")
        self.assertNotIn(ED_SENTINEL_BEGIN, agents.read_text(encoding="utf-8"))

        proc = run_install(
            "--uninstall", "--tool", "experiencedock",
            "--client", "opencode", "--dest", str(dest),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(agents.read_bytes(), before, "ed 卸载不得改动 AGENTS.md")

    def test_ed_codex_and_claude_never_write_project_rule_files(self):
        for client, project_file in (("codex", "AGENTS.md"), ("claude", "CLAUDE.md")):
            dest = self.tmp_root / f"ed-norule-{client}"
            seeded = dest / "rules" / project_file
            seeded.parent.mkdir(parents=True, exist_ok=True)
            seeded.write_text("# pre-existing\n", encoding="utf-8")
            proc = run_install(
                "--tool", "experiencedock", "--client", client, "--dest", str(dest)
            )
            self.assertEqual(proc.returncode, 0, (client, proc.stderr))
            self.assertEqual(seeded.read_text(encoding="utf-8"), "# pre-existing\n", client)
            self.assertNotIn(
                ED_SENTINEL_BEGIN, seeded.read_text(encoding="utf-8"), client
            )
            self.assertFalse((self.workspace_dir / project_file).exists(), client)
            self.assertTrue(
                (dest / client / ".experiencedock-installed").is_file(), client
            )


class TestLegacySymlinkRetirement(InstallLayoutTestCase):
    """legacy_commands 退役机制：仅 synthetic spec 验证（TEST-ONLY 注入）。"""

    def _fresh_install_module(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_legacy_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # TEST-ONLY 注入：synthetic spec 不在 PRODUCT_NAMES 里（import 时刻冻结），
        # 而安装模块的 argparse choices 读自身命名空间——加载后补齐。
        from adapters import product as product_mod

        if "fullname-x" in product_mod.PRODUCT_SPECS and "fullname-x" not in mod.PRODUCT_NAMES:
            mod.PRODUCT_NAMES = tuple(mod.PRODUCT_NAMES) + ("fullname-x",)
        return mod

    def _inject_synthetic_spec(self):
        import dataclasses

        from adapters import product as product_mod

        topicdock = product_mod.PRODUCT_SPECS["topicdock"]
        spec = dataclasses.replace(
            topicdock,
            tool="fullname-x",
            display_name="FullNameX",
            command="fullname-x",
            legacy_commands=("legacy-x",),
            skill_dir_name="fullname-x",
            store_dir_name=".fullname-x",
            engine_script_name="fullname-x.py",
            hook_script_name=None,
            hook_script_source=None,
            hook_plugin_source_dir=None,
            plugin_sentinel=None,
            cursor_rule_filename="fullname-x.mdc",
            grok_rule_filename="fullname-x.md",
            trae_rule_filename="fullname-x.md",
            command_file_name="fullname-x.md",
            state_dir_name="fullname-x",
            installs_hooks=False,
            supports_2b_map=False,
            runs_watermark_gc=False,
        )
        product_mod.PRODUCT_SPECS["fullname-x"] = spec
        self.addCleanup(product_mod.PRODUCT_SPECS.pop, "fullname-x", None)
        return spec, topicdock

    def _legacy_link(self) -> Path:
        return self.home_dir / ".local" / "bin" / "legacy-x"

    def _seed_old_installed_clients(self) -> None:
        """两个“旧版已装”客户端：trae 带旧引擎副本，cursor 仅目录标记。"""
        old_engine = (
            self.home_dir / ".trae" / "skills" / "fullname-x" / "scripts" / "fullname-x.py"
        )
        old_engine.parent.mkdir(parents=True, exist_ok=True)
        old_engine.write_text("# stale engine copy\n", encoding="utf-8")
        (self.home_dir / ".cursor" / "skills" / "fullname-x").mkdir(parents=True)
        self._legacy_link().parent.mkdir(parents=True, exist_ok=True)
        os.symlink(old_engine, self._legacy_link())

    def test_partial_upgrade_then_full_upgrade_retires_managed_link(self):
        spec, _td = self._inject_synthetic_spec()
        mod = self._fresh_install_module()
        self._seed_old_installed_clients()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(mod.main(["--tool", "fullname-x", "--client", "trae"]), 0)
        out = buffer.getvalue()
        self.assertTrue(self._legacy_link().is_symlink(), "未全升级时遗留链接必须保留")
        self.assertIn("legacy-x", out)
        self.assertIn("尚未升级", out)
        self.assertIn("cursor", out)
        self.assertNotIn("已退役遗留命令链接", out)

        with contextlib.redirect_stdout(buffer):
            self.assertEqual(
                mod.main(["--tool", "fullname-x", "--client", "trae,cursor"]), 0
            )
        out = buffer.getvalue()
        self.assertFalse(
            os.path.lexists(self._legacy_link()),
            "全部客户端升级后遗留链接应退役（含悬空链接：exists() 对悬空 symlink 为 False）",
        )
        self.assertIn("已退役遗留命令链接", out)
        self.assertTrue((self.home_dir / ".local" / "bin" / "fullname-x").is_symlink())

    def test_external_regular_file_with_legacy_name_is_never_touched(self):
        _spec, _td = self._inject_synthetic_spec()
        mod = self._fresh_install_module()
        self._legacy_link().parent.mkdir(parents=True, exist_ok=True)
        self._legacy_link().write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(mod.main(["--tool", "fullname-x", "--client", "trae"]), 0)
        self.assertEqual(
            self._legacy_link().read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n",
            "外来常规文件绝不触碰",
        )
        self.assertNotIn("已退役遗留命令链接", buffer.getvalue())

    def test_uninstall_removes_managed_legacy_link_when_no_client_remains(self):
        spec, _td = self._inject_synthetic_spec()
        mod = self._fresh_install_module()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(["--tool", "fullname-x", "--client", "trae"]), 0)
        managed_copy = (
            self.home_dir / ".trae" / "skills" / "fullname-x" / "scripts" / "fullname-x.py"
        )
        self._legacy_link().parent.mkdir(parents=True, exist_ok=True)
        os.symlink(managed_copy, self._legacy_link())
        # 外来目标链接对照
        foreign_target = self.home_dir / "elsewhere.sh"
        foreign_target.write_text("#!/bin/sh\n", encoding="utf-8")
        foreign_link = self.home_dir / ".local" / "bin" / "fullname-x"
        foreign_link.unlink()
        os.symlink(foreign_target, foreign_link)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(
                mod.main(["--uninstall", "--tool", "fullname-x", "--client", "trae"]), 0
            )
        out = buffer.getvalue()
        self.assertFalse(
            os.path.lexists(self._legacy_link()),
            "无已装客户端时应移除受管遗留链接（含悬空链接）",
        )
        self.assertIn("已移除遗留命令链接", out)
        self.assertTrue(
            foreign_link.is_symlink() and os.readlink(foreign_link) == str(foreign_target),
            "指向他处的符号链接绝不触碰",
        )


class TestExperienceDockSkillAssets(unittest.TestCase):
    """ed SKILL 锚点（C5 ≤2800）、SKILL 内容覆盖与命令模板哨兵契约。"""

    def _fresh_install_module(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_assets_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_ed_assets_never_invoke_the_rejected_short_name(self):
        """D2：ed 资产全程使用全称 `experiencedock`；被拒绝的短名 `ed` 零命中。"""
        from adapters.product import PRODUCT_SPECS

        ed = PRODUCT_SPECS["experiencedock"]
        files = (
            ed.skill_md,
            ed.template_path,
            ed.references_dir / ED_REFERENCE_BASENAME,
        )
        for path in files:
            self.assertTrue(path.is_file(), path)
            text = path.read_text(encoding="utf-8")
            invoke_hits = [
                text[max(0, match.start() - 30):match.end() + 20].splitlines()[-1]
                for match in ED_SHORT_NAME_INVOKE_RE.finditer(text)
            ]
            self.assertEqual(
                invoke_hits, [],
                f"{path.name} 含被拒短名调用 'ed <sub>'（D2，本机有 /bin/ed）: {invoke_hits[:5]}",
            )
            alias_hits = [
                text[max(0, match.start() - 30):match.end() + 20].splitlines()[-1]
                for match in ED_SHORT_NAME_ALIAS_RE.finditer(text)
            ]
            self.assertEqual(
                alias_hits, [],
                f"{path.name} 含被拒短名裸别名 `ed`（D2）: {alias_hits[:5]}",
            )
        # 模式健康哨兵：正则本身必须仍能命中短名调用（防模式退化成永真），
        # 且不误伤合法英语词与路径片段。
        self.assertTrue(ED_SHORT_NAME_INVOKE_RE.search("run ed init --scope global"))
        self.assertTrue(ED_SHORT_NAME_ALIAS_RE.search("alias `ed`"))
        for legit in ("based on live code", "used for recall", "red apple",
                      "ed-cli-contract.md", ".ed/store.json", "experiencedock init"):
            self.assertIsNone(ED_SHORT_NAME_INVOKE_RE.search(legit), legit)
            self.assertIsNone(ED_SHORT_NAME_ALIAS_RE.search(legit), legit)

    def test_ed_wakeup_anchors_extractable_within_budget_and_c5_coverage(self):
        from adapters.product import PRODUCT_SPECS

        mod = self._fresh_install_module()
        ed = PRODUCT_SPECS["experiencedock"]
        rules = mod._wakeup_rules(ed)
        self.assertEqual(len(rules), 3)
        for prefix in ed.wakeup_anchors:
            self.assertEqual(
                sum(1 for rule in rules if rule.startswith(prefix)), 1, prefix
            )
        total_len = sum(len(rule) for rule in rules)
        self.assertLessEqual(total_len, 2800, f"ed wakeup rules too long: {total_len}")
        joined = "\n".join(rules)
        # C5 覆盖项逐一钉死
        self.assertIn("Subagents MUST NEVER", joined, "子代理禁写")
        self.assertIn("days~weeks", joined, "时间跨度标尺 topicdock 侧")
        self.assertIn("half a year~years", joined, "时间跨度标尺 ed 侧")
        self.assertIn("60-day observation window", joined, "1A 搭便车观察窗")
        self.assertIn("silent auto-write", joined, "工程 lessons 禁静默自动写")
        self.assertIn("live_code_and_tests", joined, "活代码权威顺位")
        self.assertIn("advisory_experience", joined, "advisory 定位")
        self.assertIn("[private]", joined, "私密遮蔽")
        self.assertIn("对外草稿", joined, "对外草稿禁带入")
        self.assertIn("user_direct|confirmed", joined, "origin 政策门禁")
        self.assertNotIn("migrated", joined)
        self.assertIn("file_sha256", joined, "F1 keys → base-sha 流")
        # SKILL 正文覆盖（C5）：观察窗 TTL、purge 纪律与交互模式章节
        skill_text = ed.skill_md.read_text(encoding="utf-8")
        self.assertIn("60-day TTL", skill_text)
        self.assertIn("--dry-run", skill_text)
        self.assertIn("中文序号总览", skill_text)
        self.assertIn("改前→改后对照", skill_text)
        self.assertIn("交互式 doctor", skill_text)

        block = mod._guideline_block(
            Path("/tmp/ed/scripts/experiencedock.py"), ed
        )
        self.assertIn(
            "## ExperienceDock Resident Rules (auto-injected by scripts/install.py; "
            "do not edit manually)",
            block,
        )
        self.assertIn(ED_SENTINEL_BEGIN, block)
        self.assertIn(ED_SENTINEL_END, block)
        self.assertIn("15 top-level subcommands", block)
        self.assertIn("references/ed-cli-contract.md", block)
        self.assertIn("experiencedock exit codes: 0=OK", block)
        self.assertIn("(alias `experiencedock`)", block)
        self.assertNotIn("<!-- topicdock:", block)
        self.assertNotIn("<!-- knowledgedock:", block)
        self.assertNotIn("topicdock", block.lower())
        self.assertNotIn("knowledgedock", block.lower())

    def test_ed_command_template_frontmatter_and_sentinel_position(self):
        text = ED_TEMPLATE.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"), "frontmatter 必须位于首字节")
        lines = text.splitlines()
        closing = lines.index("---", 1)
        self.assertEqual(lines[closing + 1], ED_COMMAND_SENTINEL)
        self.assertIn("$ARGUMENTS", text)
        self.assertIn("/experiencedock", text)

    def test_install_tool_order_pins_kd_td_ed(self):
        from adapters.product import INSTALL_TOOL_ORDER

        self.assertEqual(
            INSTALL_TOOL_ORDER, ("knowledgedock", "topicdock", "experiencedock")
        )


class TestThreeDockZeroCouplingAndC3C4Semantics(unittest.TestCase):
    """C2 零跨产品耦合（忽略大小写 + 白名单感知）+ C3 1 行轻提醒 + C4 引用回显语义。"""

    WHITELISTS = {
        "knowledgedock": (
            "migrate-topicdock",
            "legacy-topicdock-format.md",
            "topicdock/knowledge",
        ),
        "experiencedock": ("from_topicdock", "see_knowledgedock"),
        "topicdock": ("knowledge/",),
    }

    def _fresh_install_module(self):
        spec = importlib.util.spec_from_file_location(
            f"topicdock_install_coupling_{id(self)}", _INSTALL
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _stripped_lowercase(self, name: str, text: str) -> str:
        lowered = text.lower()
        for literal in self.WHITELISTS[name]:
            lowered = lowered.replace(literal.lower(), "")
        return lowered

    def test_wakeup_blocks_and_assets_zero_cross_product_names(self):
        from adapters.product import PRODUCT_SPECS

        mod = self._fresh_install_module()
        for name, spec in PRODUCT_SPECS.items():
            rules = mod._wakeup_rules(spec)
            self.assertEqual(len(rules), 3, name)
            # (a) 唤醒 3 行：另两个产品名严格 0 命中（忽略大小写，无白名单）
            joined = "\n".join(rules).lower()
            for other in PRODUCT_SPECS:
                if other != name:
                    self.assertNotIn(
                        other, joined, f"{name} wakeup rules mention {other}"
                    )
            # (b) SKILL 正文 + 命令模板：白名单字面量剔除后另两产品名 0 命中
            stripped_skill = self._stripped_lowercase(
                name, spec.skill_md.read_text(encoding="utf-8")
            )
            stripped_template = self._stripped_lowercase(
                name, spec.template_path.read_text(encoding="utf-8")
            )
            for other in PRODUCT_SPECS:
                if other != name:
                    self.assertNotIn(
                        other,
                        stripped_skill,
                        f"{name} SKILL.md mentions {other} outside the whitelist",
                    )
                    self.assertNotIn(
                        other,
                        stripped_template,
                        f"{name} command template mentions {other} outside the whitelist",
                    )

    def test_c3_c4_semantics_pinned_in_skill_and_templates(self):
        from adapters.product import PRODUCT_SPECS

        kd_skill = PRODUCT_SPECS["knowledgedock"].skill_md.read_text(encoding="utf-8")
        kd_template = PRODUCT_SPECS["knowledgedock"].template_path.read_text(encoding="utf-8")
        ed_skill = PRODUCT_SPECS["experiencedock"].skill_md.read_text(encoding="utf-8")
        ed_template = PRODUCT_SPECS["experiencedock"].template_path.read_text(encoding="utf-8")
        td_skill = PRODUCT_SPECS["topicdock"].skill_md.read_text(encoding="utf-8")

        # C3②③ KD 与 ED 均钉：普通问答/零碎常识/待办 0 提醒；同会话拒存不重复
        for label, text in (
            ("KD SKILL", kd_skill),
            ("KD template", kd_template),
            ("ED SKILL", ed_skill),
            ("ED template", ed_template),
        ):
            self.assertIn("0 reminders", text, label)
            self.assertIn("never re-asked", text, label)

        # KD：收敛点/命中旧文档静默 capture 已废除（负向）；显式保存例外准入 +
        # 写前自动补全人类可读规范 + 1 行轻提醒 + 默认拒收清单要点
        self.assertNotIn("on a convergence node via append-only", kd_skill)
        self.assertNotIn("capture <slug>` now", kd_skill)
        self.assertNotIn("+ one-line report", kd_skill)
        self.assertIn("explicit user save request", kd_skill)
        self.assertIn("3-part term gloss", kd_skill)
        self.assertIn("one non-blocking one-line save ask", kd_skill)
        self.assertIn("personal privacy", kd_skill)
        self.assertIn("fragmentary common sense", kd_skill)
        self.assertIn("todos", kd_skill)
        # R2 round-2：路由矩阵行不得保留绝对拒收措辞（与 Explicit-request exception 矛盾）
        self.assertNotIn("No knowledgedock write — rejected", kd_skill)
        self.assertIn("No write and no save ask by default", kd_skill)
        self.assertIn("Explicit-request exception", kd_skill)

        # ED：私域信息差准入测试、禁待办/进行中方案、C3⑤ 分流、C4 会话默认语言摘要回显
        self.assertIn("the LLM itself does not know", ed_skill)
        self.assertIn("cannot be retrieved from the public web", ed_skill)
        self.assertIn("in-progress schemes", ed_skill)
        self.assertIn("weak signals", ed_skill)
        self.assertIn("60-day observation window", ed_skill)
        self.assertIn("session's default language", ed_skill)
        self.assertIn("readable title", ed_skill)
        self.assertIn("0 reliance", ed_skill)
        self.assertIn("session's default language", ed_template)
        self.assertIn("readable title", ed_template)
        self.assertIn("0 reliance", ed_template)

        # TD：话题随时可删 / 不承担长期归档责任边界
        self.assertIn("deleted at any time", td_skill)
        self.assertIn("never takes on the responsibility", td_skill)
        self.assertIn("long-term universal knowledge", td_skill)
        self.assertIn("cross-year private", td_skill)


class TestRealSpecLegacyCommandRetirement(InstallLayoutTestCase):
    """MS9 全名翻转后真实 spec 的 legacy_commands（td/kd）退役机制生效。

    sandbox `~/.local/bin` 预置遗留短名符号链接（指向受管引擎副本）与外来同名
    常规文件：全量升级退役受管链接、外来常规文件不动；部分升级保留链接并给
    升级指引；卸载后无任何已装客户端时移除受管遗留链接。
    """

    REAL_CASES = (("topicdock", "td"), ("knowledgedock", "kd"))

    def _install_clients(self, tool: str, clients: str):
        proc = run_install("--tool", tool, "--client", clients)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _managed_copy(self, tool: str, client: str) -> Path:
        skill_roots = {
            "claude": self.home_dir / ".claude" / "skills" / tool,
            "cursor": self.home_dir / ".cursor" / "skills" / tool,
            "trae": self.home_dir / ".trae" / "skills" / tool,
        }
        return skill_roots[client] / "scripts" / f"{tool}.py"

    def _legacy_link(self, legacy: str) -> Path:
        return self.home_dir / ".local" / "bin" / legacy

    def test_full_coverage_upgrade_retires_managed_legacy_link(self):
        for tool, legacy in self.REAL_CASES:
            with self.subTest(tool=tool):
                bin_dir = self.home_dir / ".local" / "bin"
                shutil.rmtree(bin_dir, ignore_errors=True)  # 迭代间隔离 bin 目录
                self._install_clients(tool, "claude,cursor")
                bin_dir.mkdir(parents=True, exist_ok=True)
                os.symlink(self._managed_copy(tool, "claude"), self._legacy_link(legacy))
                # 外来同名常规文件对照：另一产品遗留名位放常规文件（互不干扰）
                other_legacy = {"topicdock": "kd", "knowledgedock": "td"}[tool]
                external = bin_dir / other_legacy
                external.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
                proc = run_install("--tool", tool, "--client", "claude,cursor")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout
                self.assertFalse(
                    os.path.lexists(self._legacy_link(legacy)),
                    f"{tool}: 全部已装客户端升级后遗留链接 {legacy} 应退役"
                    "（含悬空链接：exists() 对悬空 symlink 为 False）",
                )
                self.assertIn("已退役遗留命令链接", out)
                self.assertTrue(
                    (bin_dir / tool).is_symlink(),
                    f"{tool}: 新全名命令链接应建立",
                )
                self.assertEqual(
                    external.read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n",
                    "外来常规文件绝不触碰",
                )

    def test_partial_upgrade_keeps_legacy_link_with_guidance(self):
        for tool, legacy in self.REAL_CASES:
            with self.subTest(tool=tool):
                shutil.rmtree(self.home_dir / ".local" / "bin", ignore_errors=True)
                self._install_clients(tool, "trae")
                stale = self._managed_copy(tool, "trae")
                stale.write_text("# stale engine copy\n", encoding="utf-8")
                # cursor 仅目录标记（detect_installed 命中但引擎副本缺失 → 未升级）
                (self.home_dir / ".cursor" / "skills" / tool).mkdir(parents=True)
                bin_dir = self._legacy_link(legacy).parent
                bin_dir.mkdir(parents=True, exist_ok=True)
                os.symlink(stale, self._legacy_link(legacy))
                proc = run_install("--tool", tool, "--client", "trae")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout
                self.assertTrue(
                    self._legacy_link(legacy).is_symlink(),
                    f"{tool}: 存在未升级客户端时遗留链接必须保留",
                )
                self.assertIn(legacy, out)
                self.assertIn("尚未升级", out)
                self.assertIn("cursor", out)
                self.assertNotIn("已退役遗留命令链接", out)

    def test_external_regular_file_with_legacy_name_is_never_touched(self):
        for tool, legacy in self.REAL_CASES:
            with self.subTest(tool=tool):
                shutil.rmtree(self.home_dir / ".local" / "bin", ignore_errors=True)
                bin_dir = self._legacy_link(legacy).parent
                bin_dir.mkdir(parents=True, exist_ok=True)
                self._legacy_link(legacy).write_text(
                    "#!/bin/sh\necho mine\n", encoding="utf-8"
                )
                self._install_clients(tool, "claude")
                self.assertEqual(
                    self._legacy_link(legacy).read_text(encoding="utf-8"),
                    "#!/bin/sh\necho mine\n",
                    "外来常规文件绝不触碰",
                )

    def test_uninstall_removes_managed_legacy_link_when_no_client_remains(self):
        for tool, legacy in self.REAL_CASES:
            with self.subTest(tool=tool):
                shutil.rmtree(self.home_dir / ".local" / "bin", ignore_errors=True)
                self._install_clients(tool, "claude")
                managed = self._managed_copy(tool, "claude")
                bin_dir = self._legacy_link(legacy).parent
                bin_dir.mkdir(parents=True, exist_ok=True)
                os.symlink(managed, self._legacy_link(legacy))
                # 指向他处的外来链接对照（占用新命令名位；相对目标避免沙箱路径
                # 恰好含 "topicdock" 字样触发 readlink 子串误判）
                foreign_link = bin_dir / tool
                if foreign_link.is_symlink() or foreign_link.exists():
                    foreign_link.unlink()
                os.symlink("elsewhere.sh", foreign_link)
                proc = run_install(
                    "--uninstall", "--tool", tool, "--client", "claude"
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                out = proc.stdout
                self.assertFalse(
                    os.path.lexists(self._legacy_link(legacy)),
                    f"{tool}: 无已装客户端时应移除受管遗留链接（含悬空链接）",
                )
                self.assertIn("已移除遗留命令链接", out)
                self.assertTrue(
                    foreign_link.is_symlink()
                    and os.readlink(foreign_link) == "elsewhere.sh",
                    "指向他处的符号链接绝不触碰",
                )


class TestZeroShortCommandRuntimeOutput(unittest.TestCase):
    """MS9 承诺：三产品运行时 stdout/stderr 与钩子指针零旧短命令 token。

    模式与 MS7 短名扫描同源的反误伤设计：`topicdock`/`knowledgedock` 全名
    内部不含 `td ` / `kd ` token；`(?<![a-z0-9-])td (?=\\S)` 只命中命令语境
    （`.td` / `td-` / `std ` 等均不命中；lookahead 放宽到任意非空白以捕获
    `usage: td [-h]` / `td <subcommand>` 等 argparse `prog=` 形态）。
    """

    TD_RE = re.compile(r"(?<![a-z0-9-])td (?=\S)")
    KD_RE = re.compile(r"(?<![a-z0-9-])kd (?=\S)")

    @classmethod
    def setUpClass(cls):
        cls._engines = {
            tool: _REPO_ROOT / "scripts" / f"{tool}.py"
            for tool in ("topicdock", "knowledgedock", "experiencedock")
        }
        missing = [str(p) for p in cls._engines.values() if not p.is_file()]
        if missing:
            raise unittest.SkipTest(f"构建产物缺失（先运行 scripts/build.py --tool all）: {missing}")

    def _run(self, tool: str, *args: str, cwd=None):
        return subprocess.run(
            [sys.executable, str(self._engines[tool]), *args],
            capture_output=True, text=True, cwd=str(cwd) if cwd else None,
        )

    def _assert_no_short_commands(self, tool: str, proc, label: str):
        for stream_name in ("stdout", "stderr"):
            text = getattr(proc, stream_name)
            self.assertIsNone(
                self.TD_RE.search(text),
                f"{tool} {label} {stream_name} 含旧短命令 'td <sub>': "
                f"{self.TD_RE.findall(text)[:5]}",
            )
            self.assertIsNone(
                self.KD_RE.search(text),
                f"{tool} {label} {stream_name} 含旧短命令 'kd <sub>': "
                f"{self.KD_RE.findall(text)[:5]}",
            )
        # 模式健康哨兵：正则必须仍能命中真短名调用（含 argparse usage 的
        # `prog=` 形态；防模式退化成永真）
        self.assertTrue(self.TD_RE.search("run td init --scope global"))
        self.assertTrue(self.KD_RE.search("run kd init --scope global"))
        self.assertTrue(self.TD_RE.search("usage: td [-h]"))
        self.assertTrue(self.KD_RE.search("usage: kd [-h]"))
        self.assertTrue(self.TD_RE.search("td <subcommand>"))
        self.assertTrue(self.KD_RE.search("kd <subcommand>"))
        for legit in ("topicdock use <id>", "knowledgedock read <slug>",
                      "std lib", "cd path", "std.", "td, and", "kd: OK"):
            self.assertIsNone(self.TD_RE.search(legit), legit)
            self.assertIsNone(self.KD_RE.search(legit), legit)

    def test_help_output_starts_with_fullname_usage(self):
        for tool in self._engines:
            with self.subTest(tool=tool):
                proc = self._run(tool, "--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                first = (proc.stdout or proc.stderr).splitlines()[0] if (
                    proc.stdout or proc.stderr
                ).splitlines() else ""
                self.assertTrue(
                    first.startswith(f"usage: {tool}"),
                    f"{tool} --help 首行必须以 'usage: {tool}' 开头: {first!r}",
                )

    def test_help_output_has_zero_short_commands(self):
        for tool in self._engines:
            with self.subTest(tool=tool):
                proc = self._run(tool, "--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self._assert_no_short_commands(tool, proc, "--help")

    def test_command_error_pointers_have_zero_short_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            # topicdock 响亮拒绝面：cwd 本地库就绪后 match --scope knowledge
            # 指向 knowledgedock（exit 7）
            store = os.path.join(tmp, ".topicdock")
            proc = self._run("topicdock", "init", "--scope", "local", cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = self._run("topicdock", "match", "--scope", "knowledge",
                             "--store-dir", store, "--json", cwd=tmp)
            self.assertEqual(proc.returncode, 7, proc.stderr)
            self._assert_no_short_commands("topicdock", proc, "match --scope knowledge")
            # topicdock 未知子命令 → argparse usage（prog 为全名）
            proc = self._run("topicdock", "bogus-subcommand", cwd=tmp)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self._assert_no_short_commands("topicdock", proc, "bogus-subcommand")
            # knowledgedock 未知子命令 → argparse usage
            proc = self._run("knowledgedock", "bogus-subcommand", cwd=tmp)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self._assert_no_short_commands("knowledgedock", proc, "bogus-subcommand")
            # experiencedock 未知子命令 → argparse usage
            proc = self._run("experiencedock", "bogus-subcommand", cwd=tmp)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self._assert_no_short_commands("experiencedock", proc, "bogus-subcommand")

    def test_topicdock_hook_pointer_render_has_zero_short_commands(self):
        hook_path = _REPO_ROOT / "scripts" / "topicdock_hook.py"
        spec = importlib.util.spec_from_file_location("topicdock_hook_zsc", hook_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        result = {
            "status": "OK",
            "items": [
                {"kind": "topic", "active": True, "topic_id": "alpha",
                 "from": "H001", "to": "H005", "unverified": True},
                {"kind": "topic", "active": False, "topic_id": "gone",
                 "state": "MISSING_OR_MERGED"},
            ],
        }
        pointer = mod.render_pointer(result)
        self.assertTrue(pointer.strip())
        self.assertIsNone(
            self.TD_RE.search(pointer),
            f"钩子指针含旧短命令: {self.TD_RE.findall(pointer)[:5]}",
        )
        self.assertIsNone(self.KD_RE.search(pointer))
        self.assertIn("topicdock use alpha --trace auto", pointer)
        self.assertIn("topicdock match --recent", pointer)


if __name__ == "__main__":
    unittest.main()
