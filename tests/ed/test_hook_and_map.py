"""ExperienceDock MS4 测试：2C 只读钩子、OpenCode V2 薄插件与 2B 地图同步器。

隔离 HOME / cwd / XDG_STATE_HOME / EXPERIENCEDOCK_DIR 到临时目录；所有钩子
探针以真实子进程执行，绝不接触真实 HOME 或真实状态目录。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

import experiencedock as ed

from tests.ed.test_store_codec import EdTestCase, hash_tree
from tests.ed.test_index_guards_purge import (
    TODAY,
    make_entry,
    make_entity,
    make_lesson,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOK_PATH = _REPO_ROOT / "scripts" / "experiencedock_hook.py"
_PLUGIN_DIR = _REPO_ROOT / "adapters" / "opencode_plugin_ed"
_PLUGIN_FILES = ("index.js", "package.json")


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("experiencedock_hook_test_leg", _HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EdHookMapTestCase(EdTestCase):
    """隔离 XDG_STATE_HOME（状态根 + 地图注册表）并保护可注入地图接缝。"""

    def setUp(self):
        super().setUp()
        self._orig_xdg_state = os.environ.get("XDG_STATE_HOME")
        self._orig_hook_debug = os.environ.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        self.xdg_dir = self.tmp_root / "xdg-state"
        self.xdg_dir.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.xdg_dir)
        self.state_dir = self.xdg_dir / "experiencedock"
        self._orig_map_hook = ed.ED_MAP_REFRESH_HOOK
        self.addCleanup(self._restore_hook_map_env)

    def _restore_hook_map_env(self):
        ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
        if self._orig_xdg_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._orig_xdg_state
        if self._orig_hook_debug is None:
            os.environ.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        else:
            os.environ["EXPERIENCEDOCK_HOOK_DEBUG"] = self._orig_hook_debug

    # ----- 公共夹具 -----

    def clean_hook_env(self, extra=None):
        env = dict(os.environ)
        env.pop("EXPERIENCEDOCK_DIR", None)
        env.pop("EXPERIENCEDOCK_HOOK_DEBUG", None)
        env["HOME"] = str(self.home_dir)
        env["XDG_STATE_HOME"] = str(self.xdg_dir)
        if extra:
            env.update(extra)
        return env

    def run_hook(
        self,
        payload,
        *,
        store_dir=None,
        args=None,
        client="opencode",
        cwd=None,
        env=None,
        input_override=None,
        timeout=10,
    ):
        argv = [sys.executable, str(_HOOK_PATH)]
        if args is None:
            argv.extend(["prompt-submit", "--client", client, "--stdin"])
            if store_dir is not None:
                argv.extend(["--store-dir", str(store_dir)])
        else:
            argv.extend(list(args))
        raw = input_override
        if raw is None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        run_cwd = self.workspace_dir if cwd is None else Path(cwd)
        return subprocess.run(
            argv,
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env if env is not None else self.clean_hook_env(),
            cwd=str(run_cwd),
            timeout=timeout,
        )

    def make_git_repo(self, name="trading", origin="https://github.com/Acme/Trading.git"):
        repo = self.tmp_root / name
        repo.mkdir(parents=True, exist_ok=True)
        git_dir = repo / ".git"
        git_dir.mkdir(exist_ok=True)
        if origin is not None:
            (git_dir / "config").write_text(
                "[core]\n\trepositoryformatversion = 0\n"
                "[remote \"origin\"]\n\trmote = origin\n"
                f"\turl = {origin}\n",
                encoding="utf-8",
            )
        return repo

    def build_hook_store(self):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / "store")
        )
        docs = {
            "entities": [
                make_entity(
                    "self",
                    title="体重管理",
                    aliases=["体重", "weight"],
                    active=[
                        make_entry("weight", body="BODYSECRETWEIGHT 70kg"),
                        make_entry(
                            "secretkey",
                            sensitivity="private",
                            body="PRIVATEENTRYBODY secret",
                        ),
                    ],
                ),
                make_entity(
                    "secret-entity",
                    title="私密实体标题",
                    aliases=["secretalias", "私密别名"],
                    sensitivity="private",
                    active=[make_entry("k", body="SECRETENTITYBODY")],
                ),
                make_entity(
                    "archived-one",
                    title="归档实体标题",
                    aliases=["archivedtoken"],
                    status="archived",
                    active=[make_entry("k", body="ARCHIVEDBODY")],
                ),
            ],
            "lessons": [
                make_lesson(
                    "life-water",
                    title="每日喝水提醒",
                    aliases=["喝水提醒", "hydration"],
                    domain="life",
                    freshness="evergreen",
                    lesson="LIFEBODYSECRET 多喝水",
                ),
                make_lesson(
                    "life-old",
                    title="旧生活课",
                    aliases=["oldlife"],
                    domain="life",
                    freshness="review_after:30d",
                    updated_at="2020-01-01",
                    lesson="旧生活正文",
                ),
                make_lesson(
                    "eng-old",
                    title="旧工程课",
                    aliases=["oldengineering"],
                    domain="engineering",
                    freshness="review_after:30d",
                    updated_at="2020-01-01",
                    lesson="旧工程正文",
                ),
                make_lesson(
                    "eng-repo",
                    title="发布前跑测试",
                    aliases=["deploy trading"],
                    scopes=["repo:github.com/acme/trading"],
                    domain="engineering",
                    freshness="evergreen",
                    lesson="仓库工程正文",
                ),
                make_lesson(
                    "eng-local",
                    title="本地环境暗坑",
                    aliases=["localpitfall"],
                    scopes=["repo:local/other"],
                    domain="engineering",
                    freshness="evergreen",
                    lesson="其他仓库正文",
                ),
                make_lesson(
                    "eng-plainrepo",
                    title="无远端仓库课",
                    aliases=["plainrepotoken"],
                    scopes=["repo:local/plainrepo"],
                    domain="engineering",
                    freshness="evergreen",
                    lesson="本地仓库正文",
                ),
                make_lesson(
                    "life-expired",
                    title="过期生活课",
                    aliases=["expiredtoken"],
                    domain="life",
                    freshness="evergreen",
                    valid_until="2020-05-01",
                    lesson="过期正文",
                ),
                make_lesson(
                    "life-review",
                    title="待核实生活课",
                    aliases=["needsreviewtoken"],
                    domain="life",
                    freshness="evergreen",
                    status="needs_review",
                    lesson="待核实正文",
                ),
                make_lesson(
                    "eng-private",
                    title="私密工程课标题",
                    aliases=["privateengalias"],
                    domain="engineering",
                    sensitivity="private",
                    freshness="evergreen",
                    lesson="SECRETLESSONBODY",
                ),
                make_lesson(
                    "drift-lesson",
                    title="漂移命中课",
                    aliases=["drifttoken"],
                    domain="life",
                    freshness="evergreen",
                    lesson="漂移正文",
                ),
                make_lesson(
                    "long-title",
                    title="超长标题" + "很长的标题文字" * 60,
                    aliases=["longtoken"],
                    domain="life",
                    freshness="evergreen",
                    lesson="长标题正文",
                ),
            ],
        }
        for doc in docs["entities"]:
            ed.write_entity_doc(store, doc)
        for lesson in docs["lessons"]:
            ed.write_lesson_doc(store, lesson)
        ed.ed_index_rebuild(store)
        return store

    def write_registry(self, maps, *, state_dir=None):
        state = self.state_dir if state_dir is None else Path(state_dir)
        state.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "maps": list(maps)}
        (state / "managed-maps.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return state / "managed-maps.json"

    def map_entry(self, path, store_root, client="cursor"):
        return {
            "client": client,
            "path": str(path),
            "store_root": str(store_root),
            "sentinel": "<!-- experiencedock:map-managed -->",
        }


# ---------- 1. 2C 只读钩子（AC7） ----------


class TestEdHook(EdHookMapTestCase):
    def test_match_pointer_contract_and_no_match_zero_bytes(self):
        store = self.build_hook_store()
        result = self.run_hook(
            {"prompt": "what is my weight today?", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            client="opencode",
        )
        self.assertEqual(result.returncode, 0)
        out = result.stdout.decode("utf-8")
        self.assertTrue(out)
        self.assertLessEqual(len(out), 400)
        self.assertTrue(out.startswith("[ExperienceDock]\n"))
        self.assertTrue(out.endswith("[/ExperienceDock]"))
        self.assertIn("self", out)
        self.assertIn("体重管理", out)
        self.assertIn("experiencedock show", out)
        self.assertNotIn("BODYSECRETWEIGHT", out)
        self.assertNotIn("PRIVATEENTRYBODY", out)
        self.assertNotIn("LIFEBODYSECRET", out)

        no_hit = self.run_hook(
            {"prompt": "hello world nothing matches", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            client="opencode",
        )
        self.assertEqual(no_hit.returncode, 0)
        self.assertEqual(no_hit.stdout, b"")

    def test_opencode_client_keeps_raw_pointer_output(self):
        store = self.build_hook_store()
        result = self.run_hook(
            {"prompt": "please hydration", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            client="opencode",
        )
        self.assertEqual(result.returncode, 0)
        out = result.stdout.decode("utf-8")
        self.assertTrue(out.startswith("[ExperienceDock]\n"))
        self.assertTrue(out.endswith("[/ExperienceDock]"))
        self.assertLessEqual(len(out), 400)
        self.assertNotIn("hookSpecificOutput", out)
        self.assertIn("life-water", out)

    def test_trae_clients_emit_hook_specific_output_json_envelope(self):
        store = self.build_hook_store()
        for client in ("trae", "trae-cn"):
            result = self.run_hook(
                {"prompt": "what is my weight today?", "cwd": str(self.workspace_dir)},
                store_dir=store.root,
                client=client,
            )
            self.assertEqual(result.returncode, 0, client)
            raw = result.stdout.decode("utf-8")
            self.assertTrue(raw.strip().startswith("{"), f"{client}: {raw!r}")
            payload = json.loads(raw)
            self.assertIsInstance(payload, dict, client)
            hook_out = payload.get("hookSpecificOutput")
            self.assertIsInstance(hook_out, dict, client)
            self.assertEqual(hook_out.get("hookEventName"), "UserPromptSubmit", client)
            context = hook_out.get("additionalContext")
            self.assertIsInstance(context, str, client)
            self.assertLessEqual(len(context), 400, client)
            self.assertTrue(context.startswith("[ExperienceDock]\n"), client)
            self.assertTrue(context.endswith("[/ExperienceDock]"), client)
            self.assertIn("self", context, client)
            self.assertIn("体重管理", context, client)
            self.assertIn("experiencedock show", context, client)
            # 原始 stdout 中不得在 JSON 之外再出现一份未包裹指针
            self.assertEqual(raw.count("[ExperienceDock]"), 1, client)
            self.assertEqual(raw.count("[/ExperienceDock]"), 1, client)
            self.assertEqual(raw.lstrip()[0], "{", client)
            # no-hit 仍然 0 字节 exit 0
            no_hit = self.run_hook(
                {"prompt": "hello world nothing matches", "cwd": str(self.workspace_dir)},
                store_dir=store.root,
                client=client,
            )
            self.assertEqual(no_hit.returncode, 0, client)
            self.assertEqual(no_hit.stdout, b"", client)

    def test_hook_accepts_tolerant_fields_and_managed_by(self):
        store = self.build_hook_store()
        for key in ("prompt", "user_prompt", "message"):
            result = self.run_hook(
                {key: "please hydration", "working_directory": str(self.workspace_dir)},
                store_dir=store.root,
            )
            self.assertEqual(result.returncode, 0)
            self.assertIn("life-water", result.stdout.decode("utf-8"), key)
        managed = self.run_hook(
            {"prompt": "weight", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            args=[
                "prompt-submit",
                "--client",
                "trae",
                "--stdin",
                "--store-dir",
                str(store.root),
                "--managed-by",
                "experiencedock",
            ],
        )
        self.assertEqual(managed.returncode, 0)
        managed_payload = json.loads(managed.stdout.decode("utf-8"))
        managed_context = managed_payload["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(
            managed_payload["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit"
        )
        self.assertIn("self", managed_context)
        self.assertTrue(managed_context.startswith("[ExperienceDock]\n"))
        self.assertTrue(managed_context.endswith("[/ExperienceDock]"))
        session_start = self.run_hook(
            None,
            args=["session-start", "--client", "trae", "--stdin", "--store-dir", str(store.root)],
            input_override=b"",
        )
        self.assertEqual(session_start.returncode, 0)
        self.assertEqual(session_start.stdout, b"")

    def test_malformed_stdin_and_missing_store_fail_open(self):
        store = self.build_hook_store()
        for raw in (b"{not json", b"[]", b'"text"', b"", b"\xff\xfe"):
            result = self.run_hook(
                None, store_dir=store.root, input_override=raw
            )
            self.assertEqual(result.returncode, 0, raw)
            self.assertEqual(result.stdout, b"", raw)
        missing = self.run_hook(
            {"prompt": "weight", "cwd": str(self.workspace_dir)},
            store_dir=self.tmp_root / "no-such-store",
        )
        self.assertEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, b"")

    def test_private_archived_needs_review_expired_and_overdue_engineering_never_hit(self):
        store = self.build_hook_store()
        for prompt in (
            "secretkey",
            "secretalias",
            "私密别名",
            "privateengalias",
            "archivedtoken",
            "needsreviewtoken",
            "expiredtoken",
            "oldengineering",
        ):
            result = self.run_hook(
                {"prompt": prompt, "cwd": str(self.workspace_dir)},
                store_dir=store.root,
            )
            self.assertEqual(result.returncode, 0, prompt)
            self.assertEqual(result.stdout, b"", prompt)
        # 超期 LIFE 课仍可命中（排除仅对 engineering）
        overdue_life = self.run_hook(
            {"prompt": "oldlife", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
        )
        self.assertEqual(overdue_life.returncode, 0)
        out = overdue_life.stdout.decode("utf-8")
        self.assertIn("life-old", out)
        self.assertIn("旧生活课", out)

    def test_all_private_entity_never_hits_hook_or_map(self):
        store = self.build_hook_store()
        ed.write_entity_doc(
            store,
            make_entity(
                "all-private-ent",
                title="全私密钩子标题 HOOKPRIVTITLE",
                aliases=["全私密钩子别名 hookprivalias"],
                sensitivity="normal",
                active=[
                    make_entry(
                        "sec",
                        sensitivity="private",
                        body="全私密钩子正文 HOOKPRIVBODY",
                    )
                ],
            ),
        )
        ed.ed_index_rebuild(store)
        for prompt in ("HOOKPRIVTITLE", "hookprivalias", "HOOKPRIVBODY"):
            result = self.run_hook(
                {"prompt": prompt, "cwd": str(self.workspace_dir)},
                store_dir=store.root,
            )
            self.assertEqual(result.returncode, 0, prompt)
            self.assertEqual(result.stdout, b"", prompt)
        self.assertNotIn(
            "all-private-ent",
            [m["doc_id"] for m in ed.ed_map_entries(store)],
        )
        rules = self.tmp_root / "allpriv-map-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        self.write_registry([self.map_entry(map_path, store.root)])
        ed.ed_refresh_bound_maps(store, reason="test")
        map_text = map_path.read_text(encoding="utf-8")
        self.assertIn("life-water", map_text)
        self.assertNotIn("all-private-ent", map_text)
        self.assertNotIn("HOOKPRIVTITLE", map_text)

    def test_long_title_pointer_capped_at_400_chars(self):
        store = self.build_hook_store()
        result = self.run_hook(
            {"prompt": "longtoken", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
        )
        self.assertEqual(result.returncode, 0)
        out = result.stdout.decode("utf-8")
        self.assertTrue(out)
        self.assertLessEqual(len(out), 400)
        self.assertTrue(out.startswith("[ExperienceDock]\n"))
        self.assertTrue(out.endswith("[/ExperienceDock]"))

    def test_pending_undo_or_purge_intent_returns_zero_bytes(self):
        store = self.build_hook_store()
        undo = store.undo_dir
        undo.mkdir(parents=True, exist_ok=True)
        (undo / "00000001-pending.json").write_text("{}", encoding="utf-8")
        try:
            result = self.run_hook(
                {"prompt": "weight", "cwd": str(self.workspace_dir)},
                store_dir=store.root,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
        finally:
            (undo / "00000001-pending.json").unlink(missing_ok=True)
        (undo / "purge-pending.json").write_text("{}", encoding="utf-8")
        try:
            result = self.run_hook(
                {"prompt": "weight", "cwd": str(self.workspace_dir)},
                store_dir=store.root,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
        finally:
            (undo / "purge-pending.json").unlink(missing_ok=True)

    def test_hand_edited_doc_drift_drops_its_hits(self):
        store = self.build_hook_store()
        path = ed.lesson_doc_path(store, "drift-lesson")
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        result = self.run_hook(
            {"prompt": "drifttoken", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_repo_scope_canonical_identity_home_and_no_git(self):
        store = self.build_hook_store()
        # 经典 .git 目录 + origin URL
        repo = self.make_git_repo("trading")
        subdir = repo / "src"
        subdir.mkdir()
        hit = self.run_hook(
            {"prompt": "deploy trading", "cwd": str(subdir)},
            store_dir=store.root,
        )
        self.assertEqual(hit.returncode, 0)
        self.assertIn("eng-repo", hit.stdout.decode("utf-8"))
        # 不匹配 repo 作用域的条目仍被排除
        other_scope = self.run_hook(
            {"prompt": "localpitfall", "cwd": str(subdir)},
            store_dir=store.root,
        )
        self.assertEqual(other_scope.stdout, b"")
        # worktree `.git` 文件（gitdir: + commondir 回指主仓 config）
        main = self.make_git_repo("wtmain", origin="git@github.com:Acme/Trading.git")
        wt_gitdir = main / ".git" / "worktrees" / "wt"
        wt_gitdir.mkdir(parents=True)
        (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        wt = self.tmp_root / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
        wt_hit = self.run_hook(
            {"prompt": "deploy trading", "cwd": str(wt)},
            store_dir=store.root,
        )
        self.assertEqual(wt_hit.returncode, 0)
        self.assertIn("eng-repo", wt_hit.stdout.decode("utf-8"))
        # 无 .git 目录：拒 repo:*，但无作用域条目仍可命中
        no_git = self.run_hook(
            {"prompt": "deploy trading", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
        )
        self.assertEqual(no_git.stdout, b"")
        unscoped = self.run_hook(
            {"prompt": "hydration", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
        )
        self.assertIn("life-water", unscoped.stdout.decode("utf-8"))
        # 顶层等于 $HOME（含 $HOME/.git dotfiles）→ 拒 repo:*，无作用域仍命中
        home_git = self.home_dir / ".git"
        home_git.mkdir()
        (home_git / "config").write_text(
            "[remote \"origin\"]\n\turl = https://github.com/acme/trading.git\n",
            encoding="utf-8",
        )
        home_repo = self.run_hook(
            {"prompt": "deploy trading", "cwd": str(self.home_dir)},
            store_dir=store.root,
        )
        self.assertEqual(home_repo.stdout, b"")
        home_unscoped = self.run_hook(
            {"prompt": "hydration", "cwd": str(self.home_dir)},
            store_dir=store.root,
        )
        self.assertIn("life-water", home_unscoped.stdout.decode("utf-8"))
        # 无 origin 回退 local/<toplevel-basename>
        plain = self.make_git_repo("plainrepo", origin=None)
        plain_hit = self.run_hook(
            {"prompt": "plainrepotoken", "cwd": str(plain)},
            store_dir=store.root,
        )
        self.assertEqual(plain_hit.returncode, 0)
        self.assertIn("eng-plainrepo", plain_hit.stdout.decode("utf-8"))

    def test_predicate_parity_with_engine_trigger_row_eligible(self):
        hook = _load_hook_module()
        rows = [
            {
                "kind": "entity", "doc_id": "a", "key": "weight", "domain": "",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None, "valid_until": None,
                "updated_at": "2026-01-01",
            },
            {
                "kind": "lesson", "doc_id": "b", "key": "", "domain": "life",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "review_after:10d", "review_days": 10,
                "valid_until": None, "updated_at": "2020-01-01",
            },
            {
                "kind": "lesson", "doc_id": "c", "key": "", "domain": "engineering",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "review_after:10d", "review_days": 10,
                "valid_until": None, "updated_at": "2020-01-01",
            },
            {
                "kind": "entity", "doc_id": "d", "key": "k", "domain": "",
                "doc_status": "active", "status": "active", "sensitivity": "private",
                "freshness": "evergreen", "review_days": None, "valid_until": None,
                "updated_at": "2026-01-01",
            },
            {
                "kind": "entity", "doc_id": "e", "key": "k", "domain": "",
                "doc_status": "archived", "status": "active", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None, "valid_until": None,
                "updated_at": "2026-01-01",
            },
            {
                "kind": "lesson", "doc_id": "f", "key": "", "domain": "life",
                "doc_status": "active", "status": "needs_review", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None, "valid_until": None,
                "updated_at": "2026-01-01",
            },
            {
                "kind": "lesson", "doc_id": "g", "key": "", "domain": "life",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None,
                "valid_until": "2020-01-01", "updated_at": "2026-01-01",
            },
            {
                "kind": "lesson", "doc_id": "h", "key": "", "domain": "life",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None,
                "valid_until": "2026-12-24", "updated_at": "2026-01-01",
            },
            {
                "kind": "lesson", "doc_id": "i", "key": "", "domain": "engineering",
                "doc_status": "active", "status": "active", "sensitivity": "normal",
                "freshness": "evergreen", "review_days": None,
                "valid_until": None, "updated_at": "2026-12-24",
            },
        ]
        expected = [True, True, False, False, False, False, False, True, True]
        self.assertEqual(
            [hook.row_eligible(row, TODAY) for row in rows], expected
        )
        self.assertEqual(
            [ed._ed_trigger_row_eligible(row, TODAY) for row in rows], expected
        )


# ---------- 2. 零泄漏调试日志 ----------


class TestEdHookDebugLog(EdHookMapTestCase):
    def test_debug_log_keys_only_no_prompt_bytes(self):
        store = self.build_hook_store()
        prompt_text = "PROMPTSECRETTOKEN hydration please"
        env = self.clean_hook_env({"EXPERIENCEDOCK_HOOK_DEBUG": "1"})
        result = self.run_hook(
            {"prompt": prompt_text, "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            env=env,
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout)
        log_path = self.state_dir / "hook-debug.jsonl"
        self.assertTrue(log_path.is_file())
        raw = log_path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(
            set(record),
            {"ts", "client", "event", "stdin_top_keys", "hit_keys", "hit_count", "elapsed_ms"},
        )
        self.assertEqual(record["event"], "prompt-submit")
        self.assertEqual(record["client"], "opencode")
        self.assertEqual(record["stdin_top_keys"], ["cwd", "prompt"])
        self.assertGreaterEqual(record["hit_count"], 1)
        self.assertIn("life-water", record["hit_keys"])
        self.assertIsInstance(record["elapsed_ms"], int)
        self.assertNotIn("PROMPTSECRETTOKEN", raw)
        self.assertNotIn("LIFEBODYSECRET", raw)
        self.assertNotIn("每日喝水提醒", raw)
        self.assertNotIn("喝水提醒", raw)

    def test_debug_log_keeps_latest_50_lines(self):
        store = self.build_hook_store()
        env = self.clean_hook_env({"EXPERIENCEDOCK_HOOK_DEBUG": "1"})
        for index in range(55):
            result = self.run_hook(
                {"prompt": f"nomatchtoken{index}", "cwd": str(self.workspace_dir)},
                store_dir=store.root,
                env=env,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
        log_path = self.state_dir / "hook-debug.jsonl"
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 50)
        for line in lines:
            record = json.loads(line)
            self.assertIn("stdin_top_keys", record)
        self.assertTrue(all("nomatchtoken" not in line for line in lines))

    def test_debug_env_unset_writes_no_state_dir(self):
        store = self.build_hook_store()
        xdg_off = self.tmp_root / "xdg-debug-off"
        env = self.clean_hook_env({"XDG_STATE_HOME": str(xdg_off)})
        before = hash_tree(store.root)
        result = self.run_hook(
            {"prompt": "weight", "cwd": str(self.workspace_dir)},
            store_dir=store.root,
            env=env,
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout)
        self.assertFalse((xdg_off / "experiencedock").exists())
        self.assertEqual(hash_tree(store.root), before)


# ---------- 3. 2B 地图同步器与接缝 ----------


class TestEdMapSync(EdHookMapTestCase):
    def build_map_store(self):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / "map-store")
        )
        docs = {
            "entities": [
                make_entity(
                    "self",
                    title="体重管理",
                    aliases=["体重"],
                    active=[
                        make_entry("weight", body="MAPBODYSECRET1"),
                        make_entry("secretkey", sensitivity="private", body="MAPSECRET2"),
                    ],
                ),
                make_entity(
                    "secret-entity",
                    title="私密实体标题",
                    aliases=["私密地图别名"],
                    sensitivity="private",
                    active=[make_entry("k", body="MAPSECRET3")],
                ),
                make_entity(
                    "private-entry-only",
                    title="仅私密条目实体",
                    active=[make_entry("k", sensitivity="private", body="MAPSECRET4")],
                ),
                make_entity(
                    "archived-one",
                    title="归档实体标题",
                    status="archived",
                    active=[make_entry("k", body="MAPSECRET5")],
                ),
            ],
            "lessons": [
                make_lesson(
                    "life-trip",
                    title="旅行带娃清单",
                    domain="life",
                    freshness="evergreen",
                    lesson="MAPSECRET6",
                ),
                make_lesson(
                    "life-old",
                    title="超期生活课",
                    domain="life",
                    freshness="review_after:30d",
                    updated_at="2020-01-01",
                    lesson="MAPSECRET7",
                ),
                make_lesson(
                    "life-review",
                    title="待核实生活课",
                    domain="life",
                    status="needs_review",
                    freshness="evergreen",
                    lesson="MAPSECRET8",
                ),
                make_lesson(
                    "lesson-expired",
                    title="限期生活课",
                    domain="life",
                    freshness="evergreen",
                    valid_until="2030-01-01",
                    lesson="MAPSECRET9",
                ),
                make_lesson(
                    "eng-old",
                    title="超期工程课",
                    domain="engineering",
                    freshness="review_after:30d",
                    updated_at="2020-01-01",
                    lesson="MAPSECRET10",
                ),
                make_lesson(
                    "eng-private",
                    title="私密工程课",
                    domain="engineering",
                    sensitivity="private",
                    freshness="evergreen",
                    lesson="MAPSECRET11",
                ),
            ],
        }
        for doc in docs["entities"]:
            ed.write_entity_doc(store, doc)
        for lesson in docs["lessons"]:
            ed.write_lesson_doc(store, lesson)
        ed.ed_index_rebuild(store)
        return store

    def test_bound_map_written_with_structural_exclusions_and_line_cap(self):
        store = self.build_map_store()
        rules = self.tmp_root / "cursor" / "rules"
        rules.mkdir(parents=True)
        mdc = rules / "experiencedock-map.mdc"
        md = rules / "experiencedock-map.md"
        self.write_registry(
            [
                self.map_entry(mdc, store.root.resolve(), "cursor"),
                self.map_entry(md, store.root.resolve(), "grok"),
            ]
        )
        result = ed.ed_refresh_bound_maps(store, "test")
        self.assertIsNotNone(result)
        self.assertTrue(mdc.is_file())
        self.assertTrue(md.is_file())
        text = mdc.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("alwaysApply: true", text)
        self.assertIn("<!-- experiencedock:map-managed -->", lines)
        self.assertIn("experiencedock show", text)
        self.assertIn("self", text)
        self.assertIn("体重管理", text)
        self.assertIn("life-trip", text)
        self.assertIn("旅行带娃清单", text)
        self.assertIn("life-old", text)  # 超期 life 课仍收录（仅工程课排除）
        excluded = (
            "secret-entity",
            "私密实体标题",
            "私密地图别名",
            "private-entry-only",
            "仅私密条目实体",
            "archived-one",
            "归档实体标题",
            "life-review",
            "待核实生活课",
            "lesson-expired",
            "限期生活课",
            "eng-old",
            "超期工程课",
            "eng-private",
            "私密工程课",
            "MAPBODYSECRET1",
            "MAPSECRET",
        )
        for needle in excluded:
            self.assertNotIn(needle, text, needle)
        md_text = md.read_text(encoding="utf-8")
        md_lines = md_text.splitlines()
        self.assertLessEqual(len(md_lines), 25)
        self.assertFalse(md_text.startswith("---\n"))
        self.assertIn("<!-- experiencedock:map-managed -->", md_lines)

    def test_line_cap_cuts_overflow_to_25_lines(self):
        store = self.build_map_store()
        for index in range(40):
            ed.write_lesson_doc(
                store,
                make_lesson(
                    f"extra-{index:02d}",
                    title=f"填充生活课 {index:02d}",
                    domain="life",
                    freshness="evergreen",
                    lesson="填充正文",
                ),
            )
        ed.ed_index_rebuild(store)
        rules = self.tmp_root / "map-cap"
        rules.mkdir()
        mdc = rules / "experiencedock-map.mdc"
        self.write_registry([self.map_entry(mdc, store.root.resolve())])
        ed.ed_refresh_bound_maps(store, "test")
        lines = mdc.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 25)
        self.assertEqual(len(lines), 25)
        entry_lines = [line for line in lines if line.startswith("- ")]
        self.assertLessEqual(len(entry_lines), 19)

    def test_unbound_root_and_corrupt_registry_are_zero_write_noops(self):
        store = self.build_map_store()
        rules = self.tmp_root / "unbound-rules"
        rules.mkdir()
        target = rules / "experiencedock-map.mdc"
        other_root = self.tmp_root / "other-store-root"
        other_root.mkdir()
        self.write_registry([self.map_entry(target, other_root)])
        state_before = hash_tree(self.xdg_dir)
        rules_before = hash_tree(rules)
        self.assertIsNone(
            ed.ed_refresh_bound_maps(store, "test")
        )
        ed.ed_index_rebuild(store)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)
        self.assertEqual(hash_tree(rules), rules_before)
        self.assertFalse(target.exists())
        self.assertFalse((self.state_dir / "maps.lock").exists())

        # corrupt / missing / wrong schema 注册表：静默 no-op，零写盘
        registry = self.state_dir / "managed-maps.json"
        for raw in ("{broken json", "[]", '{"schema_version": 2, "maps": []}'):
            registry.write_text(raw, encoding="utf-8")
            before_state = hash_tree(self.xdg_dir)
            before_rules = hash_tree(rules)
            self.assertIsNone(ed.ed_refresh_bound_maps(store, "test"))
            self.assertEqual(hash_tree(self.xdg_dir), before_state)
            self.assertEqual(hash_tree(rules), before_rules)
        registry.unlink()
        before_state = hash_tree(self.xdg_dir)
        self.assertIsNone(ed.ed_refresh_bound_maps(store, "test"))
        self.assertEqual(hash_tree(self.xdg_dir), before_state)
        self.assertFalse(target.exists())

    def test_no_map_sync_flag_zero_writes_and_missing_parent_skipped(self):
        store = self.build_map_store()
        rules = self.tmp_root / "nosync-rules"
        rules.mkdir()
        target = rules / "experiencedock-map.mdc"
        target.write_text("OLD MAP CONTENT\n", encoding="utf-8")
        missing_parent = self.tmp_root / "missing-parent" / "map.mdc"
        self.write_registry(
            [
                self.map_entry(target, store.root.resolve()),
                self.map_entry(missing_parent, store.root.resolve()),
            ]
        )
        before = hash_tree(self.tmp_root / "nosync-rules")
        self.assertIsNone(
            ed.ed_refresh_bound_maps(store, "test", no_map_sync=True)
        )
        self.assertEqual(hash_tree(self.tmp_root / "nosync-rules"), before)
        ed.ed_refresh_bound_maps(store, "test")
        self.assertTrue(target.is_file())
        self.assertFalse(missing_parent.exists())

    def test_symlink_map_target_preserved_while_target_updated(self):
        store = self.build_map_store()
        link_parent = self.tmp_root / "symlink-rules"
        link_parent.mkdir()
        real_dir = self.tmp_root / "dotfiles"
        real_dir.mkdir()
        real_target = real_dir / "experiencedock-map.mdc"
        real_target.write_text("OLD REAL CONTENT\n", encoding="utf-8")
        link_path = link_parent / "experiencedock-map.mdc"
        link_path.symlink_to(real_target)
        self.write_registry([self.map_entry(link_path, store.root.resolve())])
        ed.ed_refresh_bound_maps(store, "test")
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(os.readlink(link_path), str(real_target))
        target_text = real_target.read_text(encoding="utf-8")
        self.assertIn("<!-- experiencedock:map-managed -->", target_text)
        self.assertIn("alwaysApply: true", target_text)
        self.assertEqual(link_path.read_text(encoding="utf-8"), target_text)

    def test_protected_agents_md_and_claude_md_registry_targets_rejected(self):
        store = self.build_map_store()
        protected_dir = self.tmp_root / "project-files"
        protected_dir.mkdir()
        agents = protected_dir / "AGENTS.md"
        claude = protected_dir / "CLAUDE.md"
        agents_bytes = b"# PROTECTED AGENTS DOC\nDO NOT TOUCH\n"
        claude_bytes = b"# PROTECTED CLAUDE DOC\nDO NOT TOUCH\n"
        agents.write_bytes(agents_bytes)
        claude.write_bytes(claude_bytes)
        self.write_registry(
            [
                self.map_entry(agents, store.root.resolve(), "codex"),
                self.map_entry(claude, store.root.resolve(), "claude"),
            ]
        )
        state_before = hash_tree(self.xdg_dir)
        self.assertIsNone(ed.ed_refresh_bound_maps(store, "test"))
        self.assertEqual(agents.read_bytes(), agents_bytes)
        self.assertEqual(claude.read_bytes(), claude_bytes)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)

    def test_protected_symlink_to_claude_md_rejected_before_follow(self):
        store = self.build_map_store()
        protected_dir = self.tmp_root / "protected-symlink-target"
        protected_dir.mkdir()
        claude = protected_dir / "CLAUDE.md"
        claude_bytes = b"# PROTECTED CLAUDE TARGET\nKEEP BYTES\n"
        claude.write_bytes(claude_bytes)
        link_dir = self.tmp_root / "map-link-dir"
        link_dir.mkdir()
        link_path = link_dir / "experiencedock-map.mdc"
        link_path.symlink_to(claude)
        self.write_registry(
            [self.map_entry(link_path, store.root.resolve(), "cursor")]
        )
        state_before = hash_tree(self.xdg_dir)
        self.assertIsNone(ed.ed_refresh_bound_maps(store, "test"))
        self.assertEqual(claude.read_bytes(), claude_bytes)
        self.assertTrue(link_path.is_symlink())
        self.assertEqual(os.readlink(link_path), str(claude))
        self.assertEqual(link_path.read_bytes(), claude_bytes)
        self.assertEqual(hash_tree(self.xdg_dir), state_before)

    def test_temp_store_dir_does_not_touch_other_root_registered_maps(self):
        store = self.build_map_store()
        other_rules = self.tmp_root / "other-rules"
        other_rules.mkdir()
        other_map = other_rules / "experiencedock-map.mdc"
        other_map.write_text("OTHER MAP BYTES\n", encoding="utf-8")
        self.write_registry(
            [self.map_entry(other_map, self.tmp_root / "other-root")]
        )
        before_registry = (self.state_dir / "managed-maps.json").read_bytes()
        ed.ed_refresh_bound_maps(store, "test")
        ed.ed_index_rebuild(store)
        ed.ed_prepare_read(store)
        self.assertEqual(other_map.read_bytes(), b"OTHER MAP BYTES\n")
        self.assertEqual(
            (self.state_dir / "managed-maps.json").read_bytes(), before_registry
        )


class TestEdSeamWiring(EdHookMapTestCase):
    def _fresh(self):
        store, _ = ed.init_store(
            scope="global", store_dir=str(self.tmp_root / "seam-store")
        )
        ed.write_entity_doc(
            store,
            make_entity(
                "self",
                title="体重管理",
                active=[make_entry("weight", body="SEAMBODY")],
            ),
        )
        ed.write_lesson_doc(
            store,
            make_lesson(
                "life-trip",
                title="旅行带娃清单",
                domain="life",
                freshness="evergreen",
                lesson="SEAMLESSON",
            ),
        )
        ed.ed_index_rebuild(store)
        rules = self.tmp_root / "seam-rules"
        rules.mkdir()
        map_path = rules / "experiencedock-map.mdc"
        self.write_registry([self.map_entry(map_path, store.root.resolve())])
        return store, map_path

    def test_default_map_hook_is_wired_and_refreshes_bound_map(self):
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        self.assertIs(ed.ED_MAP_REFRESH_HOOK, ed._ed_default_map_refresh_hook)
        store, map_path = self._fresh()
        ed.ed_index_rebuild(store)
        self.assertTrue(map_path.is_file())
        text = map_path.read_text(encoding="utf-8")
        self.assertIn("self", text)
        self.assertIn("life-trip", text)

    def test_drift_catchup_refreshes_bound_map_after_hand_edit_private(self):
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        store, map_path = self._fresh()
        ed.ed_prepare_read(store)  # clean: no drift snapshot write? ensure map exists
        ed.ed_index_rebuild(store)
        self.assertIn("self", map_path.read_text(encoding="utf-8"))
        doc = ed.read_entity_doc(store, "self")
        doc.sensitivity = "private"
        ed.entity_doc_path(store, "self").write_text(
            ed.render_entity_text(doc), encoding="utf-8"
        )
        prepared = ed.ed_prepare_read(store)
        self.assertEqual(prepared["mode"], "synced")
        self.assertTrue(prepared["map_refreshed"])
        after = map_path.read_text(encoding="utf-8")
        self.assertNotIn("self", after)
        self.assertNotIn("体重管理", after)
        self.assertIn("life-trip", after)
        conn = sqlite3.connect(store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM triggers WHERE doc_id='self'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_post_write_seam_refreshes_bound_map_after_doc_flips_private(self):
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        store, map_path = self._fresh()
        ed.ed_index_rebuild(store)
        before = map_path.read_text(encoding="utf-8")
        self.assertIn("self", before)
        path = ed.entity_doc_path(store, "self")
        doc = ed.read_entity_doc(store, "self")
        doc.sensitivity = "private"
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(doc),
        )
        ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        after = map_path.read_text(encoding="utf-8")
        self.assertNotEqual(after, before)
        self.assertNotIn("self", after)
        self.assertNotIn("体重管理", after)
        self.assertIn("life-trip", after)

    def test_purge_step_f_refreshes_bound_map(self):
        ed.ED_MAP_REFRESH_HOOK = ed._ed_default_map_refresh_hook
        store, map_path = self._fresh()
        ed.ed_index_rebuild(store)
        self.assertIn("life-trip", map_path.read_text(encoding="utf-8"))
        plan = ed.ed_purge_dry_run(store, "lesson:life-trip")
        result = ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertTrue(result["purged"])
        after = map_path.read_text(encoding="utf-8")
        self.assertNotIn("life-trip", after)
        self.assertNotIn("旅行带娃清单", after)
        self.assertIn("self", after)


# ---------- 4. OpenCode V2 薄插件（staged node） ----------


_ED_POINTER = (
    "[ExperienceDock]\n"
    "- self — 体重管理\n"
    "hint: experiencedock show <id>\n"
    "[/ExperienceDock]"
)


_DRIVER_JS = r"""
import plugin from "./plugin/index.js";

const parseEnv = (name, fallback) => {
  const raw = process.env[name];
  if (raw === undefined) return fallback;
  return JSON.parse(raw);
};

const promptEvent = parseEnv("ED_TEST_EVENT", null);
const outboundEvent = parseEnv("ED_TEST_OUTBOUND", null);
const session = parseEnv("ED_TEST_SESSION", {});
const promptSnapshot =
  promptEvent === null ? null : JSON.stringify(promptEvent);

const hasMessages =
  outboundEvent !== null &&
  Object.prototype.hasOwnProperty.call(outboundEvent, "messages");
const originalMessages = hasMessages ? outboundEvent.messages : null;
const originalMessagesIsArray = Array.isArray(originalMessages);
const originalMessagesSnapshot = hasMessages
  ? JSON.stringify(originalMessages)
  : null;
const originalMessageSnapshots = originalMessagesIsArray
  ? originalMessages.map((item) => JSON.stringify(item))
  : null;

const registered = [];
let promptHandler = null;
let contextHandler = null;
let sessionGetCalls = 0;
const ctx = {
  session: {
    hook(name, fn) {
      registered.push(name);
      if (name === "prompt") promptHandler = fn;
      else if (name === "context") contextHandler = fn;
    },
    async get() {
      sessionGetCalls += 1;
      return session;
    },
  },
};
plugin.setup(ctx);

const started = Date.now();
if (promptEvent !== null && promptHandler) await promptHandler(promptEvent);
const promptElapsed = Date.now() - started;
const contextStarted = Date.now();
if (outboundEvent !== null && contextHandler) await contextHandler(outboundEvent);
const contextElapsed = Date.now() - contextStarted;

const messagesInPlaceMutated =
  originalMessagesIsArray &&
  originalMessages.some(
    (item, index) =>
      JSON.stringify(item) !== originalMessageSnapshots[index],
  );
const messagesArrayInPlaceMutated =
  originalMessagesIsArray &&
  JSON.stringify(originalMessages) !== originalMessagesSnapshot;

console.log(
  "ED_DRIVER_RESULT:" +
    JSON.stringify({
      registered,
      text:
        promptEvent !== null && promptEvent.prompt
          ? promptEvent.prompt.text
          : null,
      metadata:
        promptEvent !== null && promptEvent.metadata !== undefined
          ? promptEvent.metadata
          : null,
      hasMetadata:
        promptEvent !== null &&
        Object.prototype.hasOwnProperty.call(promptEvent, "metadata"),
      promptEventMutated:
        promptEvent !== null &&
        JSON.stringify(promptEvent) !== promptSnapshot,
      messages:
        outboundEvent !== null && outboundEvent.messages !== undefined
          ? outboundEvent.messages
          : null,
      messagesReplaced:
        hasMessages && outboundEvent.messages !== originalMessages,
      messagesInPlaceMutated,
      messagesArrayInPlaceMutated,
      sessionGetCalls,
      elapsed: promptElapsed,
      promptElapsed,
      contextElapsed,
    }),
);
"""


class TestOpenCodePluginEd(EdHookMapTestCase):
    def _stage_plugin(self, *, python_bin=None, hook_script=None, config_present=True):
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用：无法驱动插件行为测试（响亮跳过）")
        stage = self.tmp_root / "node-stage-ed"
        if stage.exists():
            shutil.rmtree(stage)
        plugin = stage / "plugin"
        plugin.mkdir(parents=True)
        for name in _PLUGIN_FILES:
            shutil.copyfile(_PLUGIN_DIR / name, plugin / name)
        if config_present:
            (plugin / "plugin-config.json").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "managed_by": "experiencedock",
                        "python_bin": python_bin or sys.executable,
                        "hook_script": hook_script or str(self.tmp_root / "stub_hook.py"),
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
        (stage / "driver.mjs").write_text(_DRIVER_JS, encoding="utf-8")
        return node, stage

    def _write_stub(self, body: str) -> Path:
        path = self.tmp_root / "stub_hook.py"
        path.write_text(body, encoding="utf-8")
        return path

    def _run_driver(
        self,
        node,
        stage,
        event=None,
        *,
        outbound=None,
        session=None,
        extra_env=None,
        timeout=30,
    ):
        env = dict(os.environ)
        env.pop("ED_TEST_EVENT", None)
        env.pop("ED_TEST_OUTBOUND", None)
        env["ED_TEST_SESSION"] = json.dumps(session or {}, ensure_ascii=False)
        if event is not None:
            env["ED_TEST_EVENT"] = json.dumps(event, ensure_ascii=False)
        if outbound is not None:
            env["ED_TEST_OUTBOUND"] = json.dumps(outbound, ensure_ascii=False)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [node, str(stage / "driver.mjs")],
            cwd=str(stage),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
        self.assertEqual(
            proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )
        marker = "ED_DRIVER_RESULT:"
        line = [item for item in proc.stdout.splitlines() if item.startswith(marker)][0]
        return json.loads(line[len(marker):])

    def test_plugin_files_sentinel_and_package_manifest(self):
        self.assertEqual(
            (_PLUGIN_DIR / "index.js").read_text(encoding="utf-8").splitlines()[0],
            "// experiencedock:plugin-managed",
        )
        package = json.loads((_PLUGIN_DIR / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["name"], "experiencedock")
        self.assertEqual(package["type"], "module")
        self.assertEqual(package["managed_by"], "experiencedock")
        self.assertNotIn("dependencies", package)
        self.assertFalse((_PLUGIN_DIR / "node_modules").exists())

    def _stub_with_pointer(self, marker=None, *, print_pointer=True):
        body = ""
        if marker is not None:
            body += (
                "import json, os, pathlib, sys\n"
                "data = json.load(sys.stdin)\n"
                "pathlib.Path(os.environ['ED_TEST_MARKER']).write_text("
                "json.dumps(data), encoding='utf-8')\n"
            )
        if print_pointer:
            body += (
                "print('[ExperienceDock]\\n- self — 体重管理\\n"
                "hint: experiencedock show <id>\\n[/ExperienceDock]')\n"
            )
        return self._write_stub(body)

    def test_plugin_prompt_hit_sets_metadata_and_context_attaches(self):
        marker = self.tmp_root / "posted.json"
        stub = self._write_stub(
            "import json, os, pathlib, sys\n"
            "data = json.load(sys.stdin)\n"
            "pathlib.Path(os.environ['ED_TEST_MARKER']).write_text("
            "json.dumps(data), encoding='utf-8')\n"
            "prompt = data.get('prompt', '')\n"
            "if 'real-token' in prompt and '[TopicDock sync]' not in prompt "
            "and '[ExperienceDock]' not in prompt:\n"
            "    print('[ExperienceDock]\\n- self — 体重管理\\n"
            "hint: experiencedock show <id>\\n[/ExperienceDock]')\n"
        )
        node, stage = self._stage_plugin(hook_script=str(stub))
        original_text = (
            "[TopicDock sync] alpha advanced -> topicdock use alpha\n"
            "[ExperienceDock]\n- old — 旧块\n[/ExperienceDock]\n"
            "real-token please"
        )
        event = {
            "sessionID": "ses-1",
            "cwd": "/tmp/event-cwd",
            "prompt": {"text": original_text},
        }
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": "real-token please",
                    "metadata": {"experiencedock_pointer": _ED_POINTER, "keep": 1},
                },
                {"role": "assistant", "content": "earlier reply"},
            ]
        }
        result = self._run_driver(
            node,
            stage,
            event,
            outbound=outbound,
            extra_env={"ED_TEST_MARKER": str(marker)},
        )
        posted = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(set(posted), {"prompt", "cwd"})
        self.assertEqual(posted["cwd"], "/tmp/event-cwd")
        self.assertNotIn("[TopicDock sync]", posted["prompt"])
        self.assertNotIn("[ExperienceDock]", posted["prompt"])
        self.assertIn("real-token", posted["prompt"])
        # prompt 钩子：prompt.text 字节不变，仅 metadata 携带合法指针
        self.assertEqual(result["text"], original_text)
        self.assertEqual(
            result["metadata"], {"experiencedock_pointer": _ED_POINTER}
        )
        self.assertTrue(result["hasMetadata"])
        self.assertEqual(result["registered"], ["prompt", "context"])
        # context 钩子：出站 user 消息附着指针，原对象未被原地修改
        self.assertEqual(
            result["messages"][0]["content"], "real-token please\n\n" + _ED_POINTER
        )
        self.assertEqual(
            result["messages"][0]["metadata"],
            {"experiencedock_pointer": _ED_POINTER, "keep": 1},
        )
        self.assertEqual(
            result["messages"][1],
            {"role": "assistant", "content": "earlier reply"},
        )
        self.assertTrue(result["messagesReplaced"])
        self.assertFalse(result["messagesInPlaceMutated"])
        self.assertFalse(result["messagesArrayInPlaceMutated"])

    def test_plugin_resolves_cwd_from_session_location_directory(self):
        sandbox_repo = self.tmp_root / "sandbox-repo"
        sandbox_repo.mkdir()
        marker = self.tmp_root / "location-posted.json"
        stub = self._write_stub(
            "import json, os, pathlib, sys\n"
            "data = json.load(sys.stdin)\n"
            "payload = {'argv': sys.argv[1:], **data}\n"
            "pathlib.Path(os.environ['ED_TEST_MARKER']).write_text("
            "json.dumps(payload), encoding='utf-8')\n"
            "print('[ExperienceDock]\\n- self — 体重管理\\n[/ExperienceDock]')\n"
        )
        node, stage = self._stage_plugin(hook_script=str(stub))
        event = {"sessionID": "ses-location", "prompt": {"text": "repo: lesson please"}}
        result = self._run_driver(
            node,
            stage,
            event,
            session={"location": {"directory": str(sandbox_repo)}},
            extra_env={"ED_TEST_MARKER": str(marker)},
        )
        posted = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(
            posted["argv"], ["prompt-submit", "--client", "opencode", "--stdin"]
        )
        self.assertEqual(posted["cwd"], str(sandbox_repo))
        self.assertEqual(posted["prompt"], "repo: lesson please")
        self.assertEqual(result["text"], "repo: lesson please")
        self.assertEqual(
            result["metadata"],
            {
                "experiencedock_pointer": (
                    "[ExperienceDock]\n- self — 体重管理\n[/ExperienceDock]"
                )
            },
        )

    def test_plugin_cwd_fallbacks_and_process_cwd_last(self):
        repo_a = self.tmp_root / "repo-a"
        repo_b = self.tmp_root / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()
        marker = self.tmp_root / "fallback-posted.json"
        stub = self._write_stub(
            "import json, os, pathlib, sys\n"
            "data = json.load(sys.stdin)\n"
            "pathlib.Path(os.environ['ED_TEST_MARKER']).write_text("
            "json.dumps(data), encoding='utf-8')\n"
        )
        node, stage = self._stage_plugin(hook_script=str(stub))
        env = {"ED_TEST_MARKER": str(marker)}
        # published Session schema top-level directory fallback
        result_a = self._run_driver(
            node,
            stage,
            {"sessionID": "ses-a", "prompt": {"text": "p"}},
            session={"directory": str(repo_a)},
            extra_env=env,
        )
        self.assertEqual(
            json.loads(marker.read_text(encoding="utf-8"))["cwd"], str(repo_a)
        )
        # event fields still work when session carries no location
        result_b = self._run_driver(
            node,
            stage,
            {"sessionID": "ses-b", "worktree": str(repo_b), "prompt": {"text": "p"}},
            extra_env=env,
        )
        self.assertEqual(
            json.loads(marker.read_text(encoding="utf-8"))["cwd"], str(repo_b)
        )
        # no clue anywhere -> process.cwd() last (driver runs with cwd=stage)
        result_c = self._run_driver(
            node,
            stage,
            {"sessionID": "ses-c", "prompt": {"text": "p"}},
            extra_env=env,
        )
        self.assertEqual(
            json.loads(marker.read_text(encoding="utf-8"))["cwd"], str(stage)
        )
        # 空 stdout → 零修改 fail-open（text 与 metadata 均不变）
        for result in (result_a, result_b, result_c):
            self.assertEqual(result["text"], "p")
            self.assertIsNone(result["metadata"])
            self.assertFalse(result["hasMetadata"])
            self.assertFalse(result["promptEventMutated"])

    def test_plugin_skips_child_subagent_session_with_location(self):
        marker = self.tmp_root / "child-location-posted.json"
        stub = self._stub_with_pointer(marker=marker)
        node, stage = self._stage_plugin(hook_script=str(stub))
        event = {"sessionID": "ses-child-loc", "prompt": {"text": "child prompt"}}
        result = self._run_driver(
            node,
            stage,
            event,
            session={
                "parentID": "ses-parent",
                "location": {"directory": str(self.tmp_root)},
            },
            extra_env={"ED_TEST_MARKER": str(marker)},
        )
        self.assertEqual(result["text"], "child prompt")
        self.assertIsNone(result["metadata"])
        self.assertFalse(result["hasMetadata"])
        self.assertFalse(result["promptEventMutated"])
        self.assertFalse(marker.exists())

    def test_plugin_skips_child_subagent_session(self):
        marker = self.tmp_root / "child-posted.json"
        stub = self._stub_with_pointer(marker=marker)
        node, stage = self._stage_plugin(hook_script=str(stub))
        event = {"sessionID": "ses-child", "prompt": {"text": "real-token"}}
        result = self._run_driver(
            node,
            stage,
            event,
            session={"parentID": "ses-parent"},
            extra_env={"ED_TEST_MARKER": str(marker)},
        )
        self.assertEqual(result["text"], "real-token")
        self.assertIsNone(result["metadata"])
        self.assertFalse(result["hasMetadata"])
        self.assertFalse(result["promptEventMutated"])
        self.assertFalse(marker.exists())

    def test_plugin_drops_oversized_pointer(self):
        stub = self._write_stub("print('x' * 401)\n")
        node, stage = self._stage_plugin(hook_script=str(stub))
        event = {
            "sessionID": "ses-big",
            "prompt": {"text": "normal prompt"},
            "metadata": {"existing": "keep"},
        }
        result = self._run_driver(node, stage, event)
        self.assertEqual(result["text"], "normal prompt")
        self.assertEqual(result["metadata"], {"existing": "keep"})
        self.assertFalse(result["promptEventMutated"])

    def test_plugin_slow_hook_bounded_fail_open(self):
        stub = self._write_stub(
            "import time\ntime.sleep(3)\nprint('[ExperienceDock]\\n- self — 慢\\n[/ExperienceDock]')\n"
        )
        node, stage = self._stage_plugin(hook_script=str(stub))
        event = {"sessionID": "ses-slow", "prompt": {"text": "slow prompt"}}
        result = self._run_driver(node, stage, event, timeout=15)
        self.assertEqual(result["text"], "slow prompt")
        self.assertIsNone(result["metadata"])
        self.assertFalse(result["hasMetadata"])
        self.assertFalse(result["promptEventMutated"])
        self.assertLessEqual(result["elapsed"], 500)

    def test_plugin_prompt_miss_and_error_leave_event_untouched(self):
        event = {
            "sessionID": "ses-miss",
            "prompt": {"text": "miss"},
            "metadata": {"existing": "v"},
        }
        empty_stub = self._write_stub("print('')\n")
        node, stage = self._stage_plugin(hook_script=str(empty_stub))
        result = self._run_driver(node, stage, event)
        self.assertEqual(result["text"], "miss")
        self.assertEqual(result["metadata"], {"existing": "v"})
        self.assertFalse(result["promptEventMutated"])
        self.assertEqual(result["sessionGetCalls"], 1)
        # 非零退出（error 路径）→ 即便 stdout 有指针也零修改 fail-open
        fail_stub = self._write_stub(
            "import sys\n"
            "print('[ExperienceDock]\\n- self\\n[/ExperienceDock]')\n"
            "sys.exit(2)\n"
        )
        node, stage = self._stage_plugin(hook_script=str(fail_stub))
        result2 = self._run_driver(node, stage, event)
        self.assertEqual(result2["text"], "miss")
        self.assertEqual(result2["metadata"], {"existing": "v"})
        self.assertFalse(result2["promptEventMutated"])

    def test_plugin_context_attaches_pointer_to_string_content(self):
        node, stage = self._stage_plugin()
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": "hello",
                    "metadata": {"experiencedock_pointer": _ED_POINTER, "keep": 1},
                }
            ]
        }
        result = self._run_driver(node, stage, None, outbound=outbound)
        self.assertIsNone(result["text"])
        self.assertEqual(
            result["messages"][0]["content"], "hello\n\n" + _ED_POINTER
        )
        self.assertEqual(
            result["messages"][0]["metadata"],
            {"experiencedock_pointer": _ED_POINTER, "keep": 1},
        )
        self.assertTrue(result["messagesReplaced"])
        self.assertFalse(result["messagesInPlaceMutated"])
        self.assertFalse(result["messagesArrayInPlaceMutated"])
        self.assertEqual(result["sessionGetCalls"], 0)

    def test_plugin_context_attaches_pointer_to_content_array_shallow_copy(self):
        node, stage = self._stage_plugin()
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "hello"}, "literal"],
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        result = self._run_driver(node, stage, None, outbound=outbound)
        self.assertEqual(
            result["messages"][0]["content"],
            [
                {"type": "text", "text": "hello"},
                "literal",
                {"type": "text", "text": "\n\n" + _ED_POINTER},
            ],
        )
        self.assertTrue(result["messagesReplaced"])
        self.assertFalse(result["messagesInPlaceMutated"])
        self.assertFalse(result["messagesArrayInPlaceMutated"])

    def test_plugin_context_attaches_pointer_to_parts_array_shallow_copy(self):
        node, stage = self._stage_plugin()
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "parts": [{"type": "text", "text": "hello"}],
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        result = self._run_driver(node, stage, None, outbound=outbound)
        self.assertEqual(
            result["messages"][0]["parts"],
            [
                {"type": "text", "text": "hello"},
                {"type": "text", "text": "\n\n" + _ED_POINTER},
            ],
        )
        self.assertNotIn("content", result["messages"][0])
        self.assertTrue(result["messagesReplaced"])
        self.assertFalse(result["messagesInPlaceMutated"])
        self.assertFalse(result["messagesArrayInPlaceMutated"])

    def test_plugin_context_filters_role_and_invalid_metadata_pointer(self):
        node, stage = self._stage_plugin()
        messages = [
            {
                "role": "assistant",
                "content": "assistant",
                "metadata": {"experiencedock_pointer": _ED_POINTER},
            },
            {"role": "user", "content": "no-meta"},
            {"role": "user", "content": "empty-meta", "metadata": {}},
            {
                "role": "user",
                "content": "blank-pointer",
                "metadata": {"experiencedock_pointer": "   "},
            },
            {
                "role": "user",
                "content": "oversized-pointer",
                "metadata": {"experiencedock_pointer": "x" * 401},
            },
            {
                "role": "user",
                "content": "non-string-pointer",
                "metadata": {"experiencedock_pointer": 7},
            },
            {
                "role": "user",
                "content": "eligible",
                "metadata": {"experiencedock_pointer": _ED_POINTER},
            },
        ]
        result = self._run_driver(node, stage, None, outbound={"messages": messages})
        self.assertEqual(result["messages"][:6], messages[:6])
        self.assertEqual(
            result["messages"][6]["content"], "eligible\n\n" + _ED_POINTER
        )
        self.assertTrue(result["messagesReplaced"])
        self.assertFalse(result["messagesInPlaceMutated"])
        self.assertFalse(result["messagesArrayInPlaceMutated"])

    def test_plugin_context_exact_pointer_dedup_not_substring(self):
        node, stage = self._stage_plugin()
        old_block = "[ExperienceDock]\n- old — 旧块\n[/ExperienceDock]"
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": "see old block:\n" + old_block + "\nnow",
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        result = self._run_driver(node, stage, None, outbound=outbound)
        content = result["messages"][0]["content"]
        self.assertIn(old_block, content)
        self.assertTrue(content.endswith("\n\n" + _ED_POINTER))
        self.assertTrue(result["messagesReplaced"])
        # 已含该条完整指针字符串 → 跳过，不重复追加且不替换数组
        exact = {
            "messages": [
                {
                    "role": "user",
                    "content": "prefix\n\n" + _ED_POINTER,
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        result2 = self._run_driver(node, stage, None, outbound=exact)
        self.assertEqual(
            result2["messages"][0]["content"], exact["messages"][0]["content"]
        )
        self.assertFalse(result2["messagesReplaced"])
        self.assertFalse(result2["messagesArrayInPlaceMutated"])

    def test_plugin_context_second_call_is_idempotent(self):
        node, stage = self._stage_plugin()
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": "hello",
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        first = self._run_driver(node, stage, None, outbound=outbound)
        after_first = first["messages"]
        self.assertEqual(after_first[0]["content"], "hello\n\n" + _ED_POINTER)
        second = self._run_driver(
            node, stage, None, outbound={"messages": after_first}
        )
        self.assertEqual(second["messages"], after_first)
        self.assertFalse(second["messagesReplaced"])
        self.assertFalse(second["messagesInPlaceMutated"])
        self.assertFalse(second["messagesArrayInPlaceMutated"])

    def test_plugin_context_zero_ipc_no_session_or_subprocess(self):
        marker = self.tmp_root / "ctx-probe-invoked"
        stub = self._write_stub(
            "import os, pathlib, sys\n"
            "pathlib.Path(os.environ['ED_TEST_MARKER']).write_text("
            "'invoked', encoding='utf-8')\n"
            "sys.stdout.write('[ExperienceDock]\\n- self\\n[/ExperienceDock]')\n"
        )
        node, stage = self._stage_plugin(hook_script=str(stub))
        outbound = {
            "messages": [
                {
                    "role": "user",
                    "content": "hello",
                    "metadata": {"experiencedock_pointer": _ED_POINTER},
                }
            ]
        }
        result = self._run_driver(
            node,
            stage,
            None,
            outbound=outbound,
            extra_env={"ED_TEST_MARKER": str(marker)},
        )
        self.assertFalse(marker.exists(), "context 钩子不得触发子进程探针")
        self.assertEqual(result["sessionGetCalls"], 0, "context 钩子不得触发 session IPC")
        self.assertEqual(set(result["registered"]), {"prompt", "context"})
        self.assertEqual(
            result["messages"][0]["content"], "hello\n\n" + _ED_POINTER
        )

    def test_plugin_context_malformed_messages_fail_open(self):
        node, stage = self._stage_plugin()
        cases = [
            {"messages": "not-a-list"},
            {},
            {
                "messages": [
                    None,
                    42,
                    {"role": "user"},
                    {"role": "user", "metadata": None, "content": "a"},
                    {"role": "user", "metadata": "bad", "content": "b"},
                    {
                        "role": "assistant",
                        "metadata": {"experiencedock_pointer": _ED_POINTER},
                        "content": "assistant",
                    },
                    {
                        "role": "user",
                        "metadata": {"experiencedock_pointer": _ED_POINTER},
                        "content": {"nested": True},
                    },
                    {
                        "role": "user",
                        "metadata": {"experiencedock_pointer": _ED_POINTER},
                    },
                ]
            },
        ]
        for outbound in cases:
            with self.subTest(outbound=outbound):
                result = self._run_driver(node, stage, None, outbound=outbound)
                self.assertFalse(result["messagesReplaced"])
                self.assertFalse(result["messagesInPlaceMutated"])
                self.assertFalse(result["messagesArrayInPlaceMutated"])
                if "messages" in outbound:
                    self.assertEqual(result["messages"], outbound["messages"])
                else:
                    self.assertIsNone(result["messages"])
                self.assertEqual(result["sessionGetCalls"], 0)

    def test_plugin_helpers_exported_for_node_unit_tests(self):
        node, stage = self._stage_plugin()
        probe = stage / "helpers.mjs"
        probe.write_text(
            "import assert from 'node:assert';\n"
            "import plugin, { stripPointerBlocks, normalizePointer, attachPointerToMessages } from './plugin/index.js';\n"
            "assert.strictEqual(plugin.id, 'experiencedock-probe');\n"
            "assert.strictEqual(typeof plugin.setup, 'function');\n"
            "const stripped = stripPointerBlocks('[TopicDock sync] x\\n[ExperienceDock]\\n- old\\n[/ExperienceDock]\\nkeep');\n"
            "assert.ok(stripped.includes('keep'));\n"
            "assert.ok(!stripped.includes('[ExperienceDock]'));\n"
            "assert.ok(!stripped.includes('[TopicDock sync]'));\n"
            "assert.strictEqual(normalizePointer('  ptr  '), 'ptr');\n"
            "assert.strictEqual(normalizePointer('   '), '');\n"
            "assert.strictEqual(normalizePointer('x'.repeat(401)), '');\n"
            "assert.strictEqual(normalizePointer(null), '');\n"
            "assert.strictEqual(attachPointerToMessages('bad'), 'bad');\n"
            "const untouched = [{ role: 'assistant', content: 'hi' }];\n"
            "assert.strictEqual(attachPointerToMessages(untouched), untouched);\n"
            "const pointer = '[ExperienceDock]\\n- self\\n[/ExperienceDock]';\n"
            "const messages = [{ role: 'user', content: 'hi', metadata: { experiencedock_pointer: pointer } }];\n"
            "const next = attachPointerToMessages(messages);\n"
            "assert.notStrictEqual(next, messages);\n"
            "assert.strictEqual(messages[0].content, 'hi');\n"
            "assert.strictEqual(next[0].content, 'hi\\n\\n' + pointer);\n"
            "assert.strictEqual(attachPointerToMessages(next), next);\n"
            "console.log('ED_HELPERS_OK');\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node, str(probe)],
            cwd=str(stage),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ED_HELPERS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
