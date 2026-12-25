"""KnowledgeDock M6 命令核心 CLI 测试（进程内 `kd.main`，隔离 HOME/cwd/env）。

覆盖：AC4（write 缺/过期 base-sha、capture 遇无效人类文件 fail closed、O_EXCL
stub）、H1（capture 对 pending 交集告警但不拒绝）、H2 CLI（--discard-pending
预览 + --yes 同意门）、AC5（多文件 plan_token 外部变更 → STALE_BASE 0 写入）、
AC6（--consume + 5 capture + 4 编辑 + 5 undo、pending 钉死/门控、doctor
interrupted_ops）、AC7（SHRINK_GUARD 与 warnings[]）、AC8（非法 slug、rename
围栏感知 + Mermaid + legacy_slugs + dangling_links==0）、AC9（merge
PENDING_CAPTURES / --move-captures / --consume）、AC10（delete 影响面 + 自动
裁剪 book + degenerate_books、capture 新 slug 建 raw stub 且 orphan==0）、
doctor 只读诊断与 book create/delete、capture --delete。

每个测试隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾断言真实 HOME
顶层条目无变更且未新建 .knowledgedock / .agents。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

import knowledgedock as kd

_REAL_HOME = Path.home()

CAPTURE_ID_1 = "20261221-101500-ab12"


# ---- fixture builders ----


def make_doc_text(
    *,
    k_uid="k-uid-1",
    title="测试标题",
    category="python",
    tags=("alpha",),
    summary="一句话摘要",
    valid_for="通用",
    status="curated",
    updated_at="2026-12-21",
    legacy=None,
    body="正文第一段。",
):
    lines = ["---", f"k_uid: {k_uid}", f"title: {title}", "tags:"]
    lines.extend(f"  - {tag}" for tag in tags)
    lines.extend(
        [
            f"category: {category}",
            f"summary: {summary}",
            f"valid_for: {valid_for}",
            f"status: {status}",
            f"updated_at: {updated_at}",
        ]
    )
    if legacy:
        lines.append("legacy_slugs: [" + ", ".join(f'"{s}"' for s in legacy) + "]")
    lines.extend(["---", "", body])
    return "\n".join(lines)


def make_book_text(
    *,
    book_id="bk",
    title="书",
    category="algorithms",
    summary="摘要",
    updated_at="2026-12-21",
    entries=(("doc-one", "", "显示", ""),),
    intro="导言。",
):
    lines = [
        "---",
        f"book_id: {book_id}",
        f"title: {title}",
        f"category: {category}",
        f"summary: {summary}",
        f"updated_at: {updated_at}",
        "---",
        "",
        intro,
        "",
        "## 阅读目录",
        "",
    ]
    for ordinal, (slug, heading, display, gloss) in enumerate(entries, 1):
        target = slug
        if heading:
            target += f"#{heading}"
        if display:
            target += f"|{display}"
        line = f"{ordinal}. [[{target}]]"
        if gloss:
            line += f" — {gloss}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def make_capture_text(
    *,
    captured_at="2026-12-21T10:15:00",
    target_slug="doc-one",
    target_k_uid="k-uid-1",
    source_hint="聊天记录",
    core="核心内容",
    examples="示例",
    confusion="困惑",
):
    lines = [
        "---",
        f"captured_at: {captured_at}",
        f"target_slug: {target_slug}",
        f"target_k_uid: {target_k_uid}",
        f"source_hint: {source_hint}",
        "---",
        "",
        "## Core",
        "",
        core,
        "",
        "## Examples",
        "",
        examples,
        "",
        "## Confusion",
        "",
        confusion,
        "",
    ]
    return "\n".join(lines)


CAPTURE_INPUT = "## Core\n\n新素材核心\n\n## Examples\n\n例子\n\n## Confusion\n\n困惑点\n"


class KdCliTestCase(unittest.TestCase):
    """隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self.tmp_root = Path(tempfile.mkdtemp(prefix="knowledgedock-kd-cmd-")).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
        self.inputs_dir = self.tmp_root / "inputs"
        self.inputs_dir.mkdir()
        os.environ["HOME"] = str(self.home_dir)
        os.chdir(self.workspace_dir)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        os.chdir(self._orig_cwd)
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        if self._orig_env_store is None:
            os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        else:
            os.environ[kd.KD_ENV_STORE_DIR] = self._orig_env_store
        shutil.rmtree(self.tmp_root, ignore_errors=True)
        self.assertEqual(sorted(os.listdir(_REAL_HOME)), self._real_home_entries)
        self.assertEqual((_REAL_HOME / ".knowledgedock").exists(), self._real_had_kd)
        self.assertEqual((_REAL_HOME / ".agents").exists(), self._real_had_agents)

    # ---- 运行与观测辅助 ----

    def run_main(self, argv):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = kd.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        return code, buf.getvalue()

    def run_json(self, argv, expected_code=0):
        code, out = self.run_main(argv)
        self.assertEqual(code, expected_code, out)
        try:
            payload = json.loads(out)
        except ValueError:
            self.fail(f"输出不是合法 JSON: {out!r}")
        self.assertEqual(payload.get("schema_version"), 1, out)
        return payload

    def make_store(self, name=None):
        root = self.workspace_dir / (name or kd.KD_STORE_DIRNAME)
        store, _created = kd.initialize_store(root)
        return store

    def input_file(self, name, text):
        path = self.inputs_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def write_doc(self, store, slug, **kwargs):
        path = store.docs_dir / f"{slug}.md"
        path.write_text(make_doc_text(**kwargs), encoding="utf-8")
        return path

    def write_book(self, store, book_id="bk", **kwargs):
        path = store.books_dir / f"{book_id}.md"
        path.write_text(make_book_text(book_id=book_id, **kwargs), encoding="utf-8")
        return path

    def write_capture(self, store, slug, capture_id=CAPTURE_ID_1, **kwargs):
        slug_dir = store.captures_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        path = slug_dir / f"{capture_id}.md"
        path.write_text(make_capture_text(target_slug=slug, **kwargs), encoding="utf-8")
        return path

    def tree(self, store):
        """工作区文件 + `.kd/undo/*.json` 条目快照（排除派生 DB / 锁 / .dirty / site）。"""
        state = {}
        for path in sorted(store.root.rglob("*")):
            rel = path.relative_to(store.root).as_posix()
            if rel.startswith(kd.KD_STATE_DIRNAME + "/") and not (
                rel.startswith(kd.KD_STATE_DIRNAME + "/undo/") and rel.endswith(".json")
            ):
                continue
            if path.is_file():
                state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state

    def undo_entry_files(self, store):
        return sorted(p.name for p in store.undo_dir.glob("*.json"))

    def doc_sha(self, store, slug):
        return kd.file_sha256(store.docs_dir / f"{slug}.md")

    def inject_capture_at_lock_entry(self, slug, capture_id="20261221-120000-abcd"):
        """在 kd_apply_mutation 取得排他锁之前（锁前钩子）注入一条 capture，
        模拟「计划已生成但尚未加锁」窗口内的并发写入。"""
        state = {"fired": False}
        original = kd._kd_before_lock_hook

        def hook(store_arg):
            if state["fired"]:
                return
            state["fired"] = True
            slug_dir = store_arg.captures_dir / slug
            slug_dir.mkdir(parents=True, exist_ok=True)
            (slug_dir / f"{capture_id}.md").write_text(
                make_capture_text(target_slug=slug, target_k_uid="k-uid-1"),
                encoding="utf-8",
            )

        kd._kd_before_lock_hook = hook
        self.addCleanup(lambda: setattr(kd, "_kd_before_lock_hook", original))
        return state, f"captures/{slug}/{capture_id}.md"

    def book_entries(self, store, book_id):
        book = kd.parse_book_text(
            (store.books_dir / f"{book_id}.md").read_text(encoding="utf-8"),
            book_id=book_id,
        )
        return [entry.target_slug for _part, entries in book.parts for entry in entries]

    def write_draft(self, store, slug, body, name=None, **kwargs):
        return self.input_file(
            name or f"draft-{slug}.md", make_doc_text(body=body, **kwargs)
        )

    def cli_write(self, store, slug, draft_path, *extra, expected_code=0):
        payload = self.run_json(
            [
                "write",
                slug,
                "--from-file",
                draft_path,
                "--store-dir",
                str(store.root),
                *extra,
                "--json",
            ],
            expected_code=expected_code,
        )
        return payload

    def cli_capture(self, store, slug, *extra, expected_code=0):
        return self.run_json(
            [
                "capture",
                slug,
                "--from-file",
                self.input_file("capture.md", CAPTURE_INPUT),
                "--store-dir",
                str(store.root),
                *extra,
                "--json",
            ],
            expected_code=expected_code,
        )

    def cli_doctor(self, store):
        return self.run_json(["doctor", "--store-dir", str(store.root), "--json"])

    def cli_undo(self, store, *extra, expected_code=0):
        return self.run_json(
            ["undo", "--store-dir", str(store.root), *extra, "--json"],
            expected_code=expected_code,
        )

    def db_rows(self, store, sql, params=()):
        db_file = store.root / kd.KD_STATE_DIRNAME / "knowledgedock.db"
        conn = sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def crash_pending(self, store, op, changes):
        """模拟「已改目标文件后崩溃」：commit 翻牌抛错，pending 条目遗留。"""

        def boom(_store, _entry):
            raise RuntimeError("simulated crash after mutation")

        original = kd._kd_undo_commit_locked
        kd._kd_undo_commit_locked = boom
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(store, op, changes)
        finally:
            kd._kd_undo_commit_locked = original
        pending = kd.kd_undo_pending_entries(store)
        self.assertEqual(len(pending), 1)
        return pending[0]


# ---- AC4：write base-sha / capture O_EXCL 与无效人类文件 ----


class TestWriteBaseShaAndCaptureStub(KdCliTestCase):
    def test_write_missing_base_sha_exit_7_zero_writes(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="原文。")
        draft = self.write_draft(store, "doc-one", "新正文。")
        before = self.tree(store)
        payload = self.cli_write(store, "doc-one", draft, expected_code=7)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertIn("--base-sha", payload["error"])
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_write_stale_base_sha_exit_4_zero_writes(self):
        store = self.make_store()
        doc = self.write_doc(store, "doc-one", body="原文。")
        stale_sha = kd.file_sha256(doc)
        # 外部编辑（Obsidian 风格）
        doc.write_text(
            make_doc_text(body="人类外部编辑。"), encoding="utf-8"
        )
        before = self.tree(store)
        draft = self.write_draft(store, "doc-one", "Agent 新正文。")
        payload = self.cli_write(
            store, "doc-one", draft, "--base-sha", stale_sha, expected_code=4
        )
        self.assertEqual(payload["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])
        self.assertIn("人类外部编辑", doc.read_text(encoding="utf-8"))

    def test_write_create_existing_doc_exit_4(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="原文。")
        before = self.tree(store)
        draft = self.write_draft(store, "doc-one", "新正文。")
        payload = self.cli_write(store, "doc-one", draft, "--create", expected_code=4)
        self.assertEqual(payload["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)

    def test_capture_onto_invalid_human_doc_exit_7_byte_identical(self):
        store = self.make_store()
        bad = store.docs_dir / "bad.md"
        bad_bytes = b"---\nk_uid: x\nbroken frontmatter without closing\n"
        bad.write_bytes(bad_bytes)
        before = self.tree(store)
        payload = self.cli_capture(store, "bad", expected_code=7)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertEqual(bad.read_bytes(), bad_bytes)
        self.assertEqual(self.tree(store), before)
        self.assertFalse((store.captures_dir / "bad").exists())

    def test_capture_creates_raw_stub_via_o_excl(self):
        store = self.make_store()
        payload = self.cli_capture(
            store, "new-topic", "--title", "新主题", "--category", "python"
        )
        self.assertTrue(payload["created_stub"])
        self.assertEqual(payload["slug"], "new-topic")
        self.assertEqual(payload["pending_captures"], 1)
        self.assertEqual(payload["effective_status"], "raw")
        self.assertEqual(payload["undo_slots_consumed"], 0)
        self.assertEqual(payload["warnings"], [])
        stub = store.docs_dir / "new-topic.md"
        self.assertTrue(stub.is_file())
        doc = kd.parse_doc_text(stub.read_text(encoding="utf-8"), slug="new-topic")
        self.assertEqual(doc.status, "raw")
        self.assertEqual(doc.title, "新主题")
        self.assertEqual(doc.category, "python")
        self.assertEqual(doc.k_uid, payload["target_k_uid"])
        capture_path = store.root / payload["relpath"]
        self.assertTrue(capture_path.is_file())
        capture = kd.parse_capture_text(
            capture_path.read_text(encoding="utf-8"), capture_id=payload["capture_id"]
        )
        self.assertEqual(capture.target_slug, "new-topic")
        self.assertEqual(capture.target_k_uid, doc.k_uid)
        self.assertIn("新素材核心", capture.core)
        self.assertEqual(self.undo_entry_files(store), [])
        # capture_id 语法 <YYYYMMDD-HHMMSS>-<rand4>
        self.assertRegex(payload["capture_id"], r"^[0-9]{8}-[0-9]{6}-[a-z0-9]{4}$")

    def test_o_excl_second_create_loses_cleanly(self):
        store = self.make_store()
        target = store.docs_dir / "race.md"
        self.assertTrue(kd._kd_create_file_exclusive(target, "first\n"))
        self.assertFalse(kd._kd_create_file_exclusive(target, "second\n"))
        self.assertEqual(target.read_text(encoding="utf-8"), "first\n")
        # 已有合法文档时 capture 不重写 stub，直接附着其 k_uid
        doc = self.write_doc(store, "doc-one", k_uid="k-existing", status="curated")
        doc_bytes = doc.read_bytes()
        payload = self.cli_capture(store, "doc-one")
        self.assertFalse(payload["created_stub"])
        self.assertEqual(payload["target_k_uid"], "k-existing")
        self.assertEqual(doc.read_bytes(), doc_bytes)
        self.assertEqual(payload["doc_status"], "curated")
        self.assertEqual(payload["effective_status"], "raw")

    def test_capture_not_gated_by_pending_and_consumes_zero_undo_slots(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        sha = self.doc_sha(store, "a")
        crashed = make_doc_text(body="A2\n")
        self.crash_pending(
            store,
            "write",
            [kd.KdFileChange("docs/a.md", kd.KD_FILE_KIND_REPLACE, sha, crashed)],
        )
        # pending 存在时 capture 仍成功（仅 H1 告警），且不写 undo 条目
        payload = self.cli_capture(store, "b")
        self.assertTrue(payload["created_stub"])
        self.assertEqual(self.undo_entry_files(store), [
            f"{kd.kd_undo_pending_entries(store)[0]['entry_id']}.json"
        ])


# ---- H1：capture 对未解决 pending 交集仅告警 ----


class TestH1CapturePendingWarning(KdCliTestCase):
    def test_capture_intersecting_pending_warns_and_proceeds(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        sha = self.doc_sha(store, "a")
        pending = self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/a.md", kd.KD_FILE_KIND_REPLACE, sha, make_doc_text(body="A2\n")
                )
            ],
        )
        payload = self.cli_capture(store, "a")
        self.assertEqual(payload["status"], "OK")
        self.assertTrue((store.root / payload["relpath"]).is_file())
        self.assertEqual(len(payload["warnings"]), 1)
        warning = payload["warnings"][0]
        self.assertEqual(warning["code"], kd.KD_WARN_PENDING_OVERLAP)
        self.assertEqual(warning["entry_id"], pending["entry_id"])
        self.assertEqual(warning["files"], ["docs/a.md"])
        self.assertEqual(
            warning["resolution_paths"], ["knowledgedock undo", "knowledgedock undo --discard-pending --yes"]
        )
        self.assertIn("knowledgedock undo", warning["message"])
        self.assertIn("knowledgedock undo --discard-pending --yes", warning["message"])
        # 人类模式 banner 同样命名 pending 与解决路径
        code, out = self.run_main(
            [
                "capture",
                "a",
                "--from-file",
                self.input_file("cap-human.md", CAPTURE_INPUT),
                "--store-dir",
                str(store.root),
            ]
        )
        self.assertEqual(code, 0, out)
        self.assertIn("PENDING_OVERLAP", out)
        self.assertIn(pending["entry_id"], out)
        self.assertIn("knowledgedock undo --discard-pending --yes", out)

    def test_capture_non_intersecting_pending_has_no_warning(self):
        store = self.make_store()
        self.write_doc(store, "other", body="O1\n")
        sha = self.doc_sha(store, "other")
        self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/other.md", kd.KD_FILE_KIND_REPLACE, sha, make_doc_text(body="O2\n")
                )
            ],
        )
        payload = self.cli_capture(store, "fresh")
        self.assertEqual(payload["warnings"], [])

    def test_capture_pending_in_captures_and_assets_namespace_intersects(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        cap = self.write_capture(store, "a", capture_id=CAPTURE_ID_1)
        cap_sha = kd.file_sha256(cap)
        self.crash_pending(
            store,
            "capture_delete",
            [
                kd.KdFileChange(
                    f"captures/a/{CAPTURE_ID_1}.md",
                    kd.KD_FILE_KIND_DELETE,
                    cap_sha,
                )
            ],
        )
        payload = self.cli_capture(store, "a")
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertEqual(
            payload["warnings"][0]["files"], [f"captures/a/{CAPTURE_ID_1}.md"]
        )


# ---- H2 CLI：--discard-pending 预览 + --yes 同意门 ----


class TestH2DiscardPendingCli(KdCliTestCase):
    def _setup_mixed(self, store):
        self.write_doc(store, "h", body="H1\n")
        h_v1 = make_doc_text(body="H1\n")
        h_v2 = make_doc_text(body="H2\n")
        sha_h = self.doc_sha(store, "h")
        committed = kd.kd_apply_mutation(
            store,
            "write",
            [kd.KdFileChange("docs/h.md", kd.KD_FILE_KIND_REPLACE, sha_h, h_v2)],
        )
        self.write_doc(store, "a", body="A1\n")
        a_v1 = make_doc_text(body="A1\n")
        a_v2 = make_doc_text(body="A2\n")
        sha_a = self.doc_sha(store, "a")
        pending = self.crash_pending(
            store,
            "write",
            [kd.KdFileChange("docs/a.md", kd.KD_FILE_KIND_REPLACE, sha_a, a_v2)],
        )
        return committed, pending, (a_v1, a_v2, h_v1)

    def test_discard_without_yes_exits_2_preview_rows_zero_changes(self):
        store = self.make_store()
        _committed, pending, (a_v1, a_v2, _h_v1) = self._setup_mixed(store)
        before = self.tree(store)
        payload = self.cli_undo(store, "--discard-pending", expected_code=2)
        self.assertEqual(payload["status"], "USAGE_ERROR")
        self.assertTrue(payload["consent_required"])
        self.assertFalse(payload["discarded"])
        self.assertEqual(payload["entry_id"], pending["entry_id"])
        self.assertEqual(len(payload["files"]), 1)
        row = payload["files"][0]
        self.assertEqual(row["relpath"], "docs/a.md")
        self.assertEqual(row["live_sha256"], kd.sha256_text(a_v2))
        self.assertEqual(row["pre_sha"], kd.sha256_text(a_v1))
        self.assertEqual(row["intended_post_sha"], kd.sha256_text(a_v2))
        self.assertEqual(row["match"], kd.KD_UNDO_MATCH_POST)
        self.assertIn("hint", payload)
        self.assertEqual(self.tree(store), before)
        self.assertFalse((store.undo_dir / kd.KD_UNDO_DISCARD_LOG_NAME).exists())
        # 人类模式同样打印预览行并退出 2
        code, out = self.run_main(
            ["undo", "--discard-pending", "--store-dir", str(store.root)]
        )
        self.assertEqual(code, 2, out)
        self.assertIn("docs/a.md", out)
        self.assertIn("match=post", out)
        self.assertIn("knowledgedock: USAGE_ERROR", out)

    def test_discard_with_yes_removes_logs_and_unblocks_committed_history(self):
        store = self.make_store()
        committed, pending, (a_v1, a_v2, h_v1) = self._setup_mixed(store)
        payload = self.cli_undo(store, "--discard-pending", "--yes")
        self.assertEqual(payload["status"], "OK")
        self.assertTrue(payload["discarded"])
        self.assertFalse(payload["consent_required"])
        self.assertEqual(payload["entry_id"], pending["entry_id"])
        self.assertEqual(payload["remaining_pending"], 0)
        # 工作区文件 0 改动
        self.assertEqual(
            (store.docs_dir / "a.md").read_text(encoding="utf-8"), a_v2
        )
        log_path = store.undo_dir / kd.KD_UNDO_DISCARD_LOG_NAME
        self.assertTrue(log_path.is_file())
        lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["entry_id"], pending["entry_id"])
        # 下一次 undo 触达 committed 历史
        resolved = self.cli_undo(store)
        self.assertEqual(resolved["resolved"][0]["entry_id"], committed["undo_entry_id"])
        self.assertEqual(resolved["resolved"][0]["from_state"], "committed")
        self.assertEqual(
            (store.docs_dir / "h.md").read_text(encoding="utf-8"), h_v1
        )
        # a 仍保留崩溃后内容 A2（非破坏）
        self.assertEqual((store.docs_dir / "a.md").read_text(encoding="utf-8"), a_v2)

    def test_discard_without_pending_exit_5(self):
        store = self.make_store()
        self.cli_undo(store, "--discard-pending", expected_code=5)

    def test_undo_usage_conflicts_exit_2(self):
        store = self.make_store()
        self.cli_undo(store, "--force", "--discard-pending", expected_code=2)
        self.cli_undo(store, "--yes", expected_code=2)
        self.cli_undo(store, expected_code=5)


# ---- AC5：多文件 plan_token 外部变更 → STALE_BASE 0 写入 ----


class TestMultiFileStaleBase(KdCliTestCase):
    def _rename_fixture(self):
        store = self.make_store()
        self.write_doc(store, "old-slug", body="旧文档 [[old-slug]]。\n")
        self.write_doc(store, "inbound", body="见 [[old-slug]]。\n")
        self.write_book(store, "bk", entries=(("old-slug", "", "旧", ""),))
        self.write_capture(store, "old-slug", capture_id=CAPTURE_ID_1)
        asset_dir = store.assets_dir / "old-slug"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "diag.svg").write_text("<svg/>", encoding="utf-8")
        return store

    def test_rename_apply_without_token_or_yes_exit_2(self):
        store = self._rename_fixture()
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        before = self.tree(store)
        for extra in ([], ["--yes"], ["--plan-token", dry["plan_token"]]):
            code, out = self.run_main(
                ["rename", "old-slug", "new-slug", *extra, "--store-dir", str(store.root), "--json"]
            )
            self.assertEqual(code, 2, (extra, out))
        self.assertEqual(self.tree(store), before)

    def test_rename_stale_base_zero_files_modified(self):
        store = self._rename_fixture()
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue(dry["dry_run"])
        self.assertIn("plan_token", dry)
        # 外部编辑入链文档（books/inbound/captures/assets 任一目标）
        inbound = store.docs_dir / "inbound.md"
        inbound.write_text(make_doc_text(body="见 [[old-slug]] 外部改。\n"), encoding="utf-8")
        before = self.tree(store)
        code, out = self.run_main(
            ["rename", "old-slug", "new-slug", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)

    def test_merge_stale_base_zero_files_modified(self):
        store = self.make_store()
        self.write_doc(store, "src-doc", body="源。\n")
        self.write_doc(store, "dst-doc", body="目标。\n")
        self.write_doc(store, "inbound", body="见 [[src-doc]]。\n")
        self.write_book(store, "bk", entries=(("src-doc", "", "源", ""),))
        draft = self.write_draft(store, "dst-doc", "合并后正文 [[dst-doc]]。\n")
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        # 外部编辑被引用的书籍
        book = store.books_dir / "bk.md"
        book.write_text(
            make_book_text(book_id="bk", entries=(("src-doc", "", "源", "外部改 gloss"),)),
            encoding="utf-8",
        )
        before = self.tree(store)
        code, out = self.run_main(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)

    def test_delete_stale_base_zero_files_modified(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        self.write_doc(store, "inbound", body="见 [[victim]]。\n")
        self.write_book(store, "bk", entries=(("victim", "", "受害", ""),))
        self.write_capture(store, "victim", capture_id=CAPTURE_ID_1)
        asset_dir = store.assets_dir / "victim"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "only.svg").write_text("<svg/>", encoding="utf-8")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        (store.books_dir / "bk.md").write_text(
            make_book_text(book_id="bk", entries=(("victim", "", "受害", "外部改"),)),
            encoding="utf-8",
        )
        before = self.tree(store)
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)


# ---- AC6：滚动 undo / consume / pending 门控 ----


class TestRollingUndoAndInterruptedGate(KdCliTestCase):
    def test_consume_five_captures_four_edits_five_undos_restore(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1 正文内容。\n")
        cap_path = self.write_capture(store, "a", capture_id=CAPTURE_ID_1, core="待消费")
        cap_bytes = cap_path.read_bytes()
        draft = self.write_draft(store, "a", "A2 整理后正文内容。\n")
        written = self.cli_write(
            store, "a", draft, "--base-sha", self.doc_sha(store, "a"),
            "--consume", "all",
        )
        self.assertEqual(written["consumed_captures"], [CAPTURE_ID_1])
        self.assertEqual(written["doc_status"], "curated")
        self.assertEqual(written["effective_status"], "curated")
        self.assertFalse((store.captures_dir / "a").exists())
        self.assertEqual(len(self.undo_entry_files(store)), 1)
        # 5 次 capture 不占 undo 槽
        for _index in range(5):
            self.cli_capture(store, "a")
        self.assertEqual(len(self.undo_entry_files(store)), 1)
        self.assertEqual(kd.count_pending_captures(store, "a"), 5)
        # 4 次受保护写入 → 环满 5 committed
        body = "A2 整理后正文内容。\n"
        for version in range(3, 7):
            sha = self.doc_sha(store, "a")
            draft = self.write_draft(store, "a", f"A{version} 正文版本内容。\n")
            self.cli_write(store, "a", draft, "--base-sha", sha)
            body = f"A{version} 正文版本内容。\n"
        self.assertEqual(len(kd.kd_undo_committed_entries(store)), 5)
        self.assertIn("A6", (store.docs_dir / "a.md").read_text(encoding="utf-8"))
        # 5 次 undo 依次回退（第 5 次还原被消费的 capture）
        for expected_version in (5, 4, 3, 2, 1):
            payload = self.cli_undo(store)
            self.assertEqual(payload["resolved"][0]["from_state"], "committed")
            self.assertIn(
                f"A{expected_version}", (store.docs_dir / "a.md").read_text(encoding="utf-8")
            )
        self.assertEqual(cap_path.read_bytes(), cap_bytes)
        # 被消费的 capture 还原 + 之后新增的 5 条仍在场
        self.assertEqual(kd.count_pending_captures(store, "a"), 6)
        self.assertEqual(self.undo_entry_files(store), [])
        self.cli_undo(store, expected_code=5)

    def test_pending_pinned_gate_and_doctor(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        sha = self.doc_sha(store, "a")
        pending = self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/a.md", kd.KD_FILE_KIND_REPLACE, sha, make_doc_text(body="A2\n")
                )
            ],
        )
        # 6 次 --ignore-interrupted 写入不驱逐 pending
        for index in range(1, 7):
            self.write_doc(store, "b", body=f"B{index}\n")
            draft = self.write_draft(store, "b", f"B{index + 1} 改。\n")
            self.cli_write(
                store, "b", draft, "--base-sha", self.doc_sha(store, "b"),
                "--ignore-interrupted",
            )
        pending_now = kd.kd_undo_pending_entries(store)
        self.assertEqual([e["entry_id"] for e in pending_now], [pending["entry_id"]])
        self.assertEqual(len(kd.kd_undo_committed_entries(store)), 5)
        self.assertEqual(len(self.undo_entry_files(store)), 6)
        # doctor 只读且报 interrupted_ops
        before = self.tree(store)
        doctor = self.cli_doctor(store)
        self.assertEqual(self.tree(store), before)
        self.assertEqual(len(doctor["interrupted_ops"]), 1)
        self.assertEqual(doctor["interrupted_ops"][0]["entry_id"], pending["entry_id"])
        self.assertEqual(doctor["interrupted_ops"][0]["files"], ["docs/a.md"])
        # INTERRUPTED_OP 门控：write 拒绝、0 写入
        draft_a = self.write_draft(store, "a", "A3 新内容。\n")
        before = self.tree(store)
        blocked = self.cli_write(
            store, "a", draft_a, "--base-sha", self.doc_sha(store, "a"),
            expected_code=7,
        )
        self.assertEqual(blocked["status"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", blocked["error"])
        self.assertEqual(self.tree(store), before)
        # --ignore-interrupted 放行
        allowed = self.cli_write(
            store, "a", draft_a, "--base-sha", self.doc_sha(store, "a"),
            "--ignore-interrupted",
        )
        self.assertEqual(allowed["status"], "OK")
        self.assertIn("A3", (store.docs_dir / "a.md").read_text(encoding="utf-8"))

    def test_capture_delete_gated_and_undo_restores(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        cap = self.write_capture(store, "a", capture_id=CAPTURE_ID_1)
        cap_bytes = cap.read_bytes()
        deleted = self.run_json(
            ["capture", "--delete", CAPTURE_ID_1, "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(deleted["slug"], "a")
        self.assertEqual(deleted["undo_state"], "committed")
        self.assertFalse(cap.exists())
        self.assertEqual(deleted["effective_status"], "curated")
        payload = self.cli_undo(store)
        self.assertEqual(payload["resolved"][0]["op"], "capture_delete")
        self.assertEqual(cap.read_bytes(), cap_bytes)
        # 未知 capture_id → 5；非法语法 → 7
        self.run_json(
            ["capture", "--delete", "20990101-000000-ffff", "--store-dir", str(store.root), "--json"],
            expected_code=5,
        )
        self.run_json(
            ["capture", "--delete", "BadId", "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )

    def test_capture_delete_warns_empty_raw_stub(self):
        store = self.make_store()
        created = self.cli_capture(store, "stub-only")
        capture_id = created["capture_id"]
        deleted = self.run_json(
            ["capture", "--delete", capture_id, "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(deleted["effective_status"], "raw")
        self.assertEqual(
            [w["code"] for w in deleted["warnings"]], [kd.KD_WARN_EMPTY_RAW_STUB]
        )

    def test_capture_delete_gated_by_interrupted_op(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        self.write_capture(store, "a", capture_id=CAPTURE_ID_1)
        sha = self.doc_sha(store, "a")
        self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/a.md", kd.KD_FILE_KIND_REPLACE, sha, make_doc_text(body="A2\n")
                )
            ],
        )
        before = self.tree(store)
        blocked = self.run_json(
            ["capture", "--delete", CAPTURE_ID_1, "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )
        self.assertIn("INTERRUPTED_OP", blocked["error"])
        self.assertEqual(self.tree(store), before)
        self.run_json(
            ["capture", "--delete", CAPTURE_ID_1, "--ignore-interrupted", "--no-undo",
             "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse((store.captures_dir / "a" / f"{CAPTURE_ID_1}.md").exists())
        # --no-undo 不新增 undo 条目（仅保留原 pending）
        self.assertEqual(len(self.undo_entry_files(store)), 1)

    def test_write_consume_subset_keeps_other_captures(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        self.write_capture(store, "a", capture_id="20261221-101500-aa11", core="一")
        self.write_capture(store, "a", capture_id="20261221-101600-bb22", core="二")
        draft = self.write_draft(store, "a", "A2 整理。\n")
        payload = self.cli_write(
            store, "a", draft, "--base-sha", self.doc_sha(store, "a"),
            "--consume", "20261221-101500-aa11",
        )
        self.assertEqual(payload["consumed_captures"], ["20261221-101500-aa11"])
        self.assertEqual(payload["pending_captures"], 1)
        self.assertEqual(payload["effective_status"], "raw")
        self.assertTrue((store.captures_dir / "a" / "20261221-101600-bb22.md").is_file())
        # 未知 capture_id → 7
        draft2 = self.write_draft(store, "a", "A3 整理。\n", name="draft-a2.md")
        self.cli_write(
            store, "a", draft2, "--base-sha", self.doc_sha(store, "a"),
            "--consume", "20990101-000000-ffff", expected_code=7,
        )

    def test_post_commit_sync_failure_fail_soft(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        original = kd._kd_sync_locked

        def boom(_store, rebuild=False):
            raise RuntimeError("simulated derived sync failure")

        kd._kd_sync_locked = boom
        try:
            draft = self.write_draft(store, "a", "A2 更新。\n")
            payload = self.cli_write(
                store, "a", draft, "--base-sha", self.doc_sha(store, "a")
            )
            self.assertIn("derived_sync_warning", payload)
            self.assertIn("simulated derived sync failure", payload["derived_sync_warning"])
            self.assertTrue(store.dirty_path.exists())
            captured = self.cli_capture(store, "b")
            self.assertIn("derived_sync_warning", captured)
        finally:
            kd._kd_sync_locked = original

    def test_new_commands_uninitialized_store_exit_3(self):
        draft = self.input_file("d.md", make_doc_text(body="x\n"))
        for argv in (
            ["capture", "a", "--from-file", draft, "--json"],
            ["write", "a", "--from-file", draft, "--create", "--json"],
            ["rename", "a", "b", "--dry-run", "--json"],
            ["delete", "a", "--dry-run", "--json"],
            ["undo", "--json"],
            ["doctor", "--json"],
            ["book", "create", "bk", "--from-file", draft, "--json"],
        ):
            code, out = self.run_main(argv)
            self.assertEqual(code, 3, (argv, out))
            self.assertEqual(json.loads(out)["status"], "UNINITIALIZED_STORE")


# ---- AC7：SHRINK_GUARD 与 warnings[] ----


class TestShrinkGuardAndWarnings(KdCliTestCase):
    def test_shrink_guard_blocks_without_allow_shrink_and_allows_with(self):
        store = self.make_store()
        long_body = "> [!卡点] 重要卡点\n\n" + "".join(
            f"第 {index} 段知识内容，用于防止压缩丢失。\n\n" for index in range(20)
        )
        self.write_doc(store, "long-doc", body=long_body, status="curated")
        draft = self.write_draft(
            store, "long-doc", "> [!卡点] 只剩一句。\n\n被压缩成一句话。\n",
            k_uid="k-uid-1",
        )
        before = self.tree(store)
        blocked = self.cli_write(
            store, "long-doc", draft, "--base-sha", self.doc_sha(store, "long-doc"),
            expected_code=7,
        )
        self.assertEqual(blocked["status"], "INVALID_INPUT")
        self.assertIn("SHRINK_GUARD", blocked["error"])
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])
        allowed = self.cli_write(
            store, "long-doc", draft, "--base-sha", self.doc_sha(store, "long-doc"),
            "--allow-shrink",
        )
        self.assertEqual(allowed["status"], "OK")
        self.assertIn("被压缩成一句话", (store.docs_dir / "long-doc.md").read_text(encoding="utf-8"))

    def test_shrink_guard_small_drop_allowed(self):
        store = self.make_store()
        body = "".join(f"第 {index} 段内容。\n\n" for index in range(20))
        self.write_doc(store, "doc-one", body=body, status="curated")
        # 下降 10%（<=30%）不触发
        new_body = "".join(f"第 {index} 段内容。\n\n" for index in range(18))
        draft = self.write_draft(store, "doc-one", new_body)
        payload = self.cli_write(
            store, "doc-one", draft, "--base-sha", self.doc_sha(store, "doc-one")
        )
        self.assertEqual(payload["status"], "OK")

    def test_write_warnings_structured(self):
        store = self.make_store()
        self.write_doc(store, "exists", body="已有文档。\n")
        wall = "长" * 500
        draft = self.write_draft(
            store, "new-doc",
            f"{wall}\n\n参见 [[missing-doc]]。\n",
            status="curated",
        )
        payload = self.cli_write(
            store, "new-doc", draft, "--create", expected_code=0
        )
        codes = {warning["code"]: warning for warning in payload["warnings"]}
        self.assertEqual(
            set(codes),
            {
                kd.KD_WARN_MISSING_CALLOUT,
                kd.KD_WARN_TEXT_WALL,
                kd.KD_WARN_DANGLING_LINKS,
            },
        )
        self.assertEqual(codes[kd.KD_WARN_DANGLING_LINKS]["targets"], ["missing-doc"])
        self.assertTrue(codes[kd.KD_WARN_TEXT_WALL]["lines"])
        # 干净草稿：有 [!卡点]、无长行、链接存在 → 无告警
        clean = self.write_draft(
            store, "new-doc",
            "> [!卡点] 卡点说明\n\n参见 [[exists]]。\n",
            status="curated",
            name="clean-draft.md",
        )
        payload = self.cli_write(
            store, "new-doc", clean, "--base-sha", self.doc_sha(store, "new-doc"),
            "--allow-shrink",
        )
        self.assertEqual(payload["warnings"], [])

    def test_write_warnings_ignore_fenced_code(self):
        store = self.make_store()
        body = "> [!卡点] 有\n\n```text\n" + ("x" * 500) + "\n[[missing-doc]]\n```\n\n短正文。\n"
        draft = self.write_draft(store, "fenced", body, status="curated")
        payload = self.cli_write(store, "fenced", draft, "--create")
        self.assertEqual(payload["warnings"], [])


# ---- AC8：slug 校验与 rename ----


class TestSlugValidationAndRename(KdCliTestCase):
    def test_invalid_slugs_exit_7(self):
        store = self.make_store()
        self.write_doc(store, "ok-doc", body="正文。\n")
        draft = self.write_draft(store, "ok-doc", "新正文。\n")
        for bad in ("Foo", "a~b", "a,b", "中文", "a#b"):
            self.run_json(
                ["capture", bad, "--from-file", self.input_file("c.md", CAPTURE_INPUT),
                 "--store-dir", str(store.root), "--json"],
                expected_code=7,
            )
            self.run_json(
                ["write", bad, "--from-file", draft, "--create",
                 "--store-dir", str(store.root), "--json"],
                expected_code=7,
            )
            self.run_json(
                ["delete", bad, "--dry-run", "--store-dir", str(store.root), "--json"],
                expected_code=7,
            )
            self.run_json(
                ["rename", bad, "ok-doc", "--dry-run", "--store-dir", str(store.root), "--json"],
                expected_code=7,
            )
            self.run_json(
                ["rename", "ok-doc", bad, "--dry-run", "--store-dir", str(store.root), "--json"],
                expected_code=7,
            )
        # 未写入任何文件
        self.assertFalse((store.docs_dir / "Foo.md").exists())

    def _rename_store(self):
        store = self.make_store()
        body = (
            "引言段落，参见 [[old-slug]] 与 [[other-doc]]。\n\n"
            "```python\n"
            'print("[[old-slug]]")\n'
            "```\n\n"
            "行内代码 `[[old-slug]]` 保持不变。\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  A[[old-slug]] --> B[[other-doc]]\n"
            "```\n\n"
            "图片：![diag](assets/old-slug/diag.svg)\n"
        )
        self.write_doc(store, "old-slug", k_uid="k-old", body=body, status="curated")
        self.write_doc(
            store, "other-doc", k_uid="k-other",
            body="见 [[old-slug]] 与 ![diag](assets/old-slug/diag.svg)。\n",
        )
        self.write_book(
            store, "bk",
            entries=(("old-slug", "", "旧文档", "配合 [[old-slug]] 阅读"),),
        )
        self.write_capture(
            store, "old-slug", capture_id=CAPTURE_ID_1, target_k_uid="k-old",
            core="核心 [[old-slug]]",
        )
        asset_dir = store.assets_dir / "old-slug"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "diag.svg").write_text("<svg>diag</svg>", encoding="utf-8")
        return store

    def test_rename_fence_aware_mermaid_legacy_and_dangling_zero(self):
        store = self._rename_store()
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        targets = set(dry["targets"])
        self.assertIn("docs/new-slug.md", targets)
        self.assertIn("docs/old-slug.md", targets)
        self.assertIn("docs/other-doc.md", targets)
        self.assertIn("books/bk.md", targets)
        self.assertIn(f"captures/old-slug/{CAPTURE_ID_1}.md", targets)
        self.assertIn(f"captures/new-slug/{CAPTURE_ID_1}.md", targets)
        self.assertIn("assets/old-slug/diag.svg", targets)
        self.assertIn("assets/new-slug/diag.svg", targets)
        before = self.tree(store)
        applied = self.run_json(
            ["rename", "old-slug", "new-slug", "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(applied["undo_state"], "committed")
        self.assertEqual(applied["legacy_slugs"], ["old-slug"])
        # 文档迁移 + legacy_slugs + 围栏感知重写
        self.assertFalse((store.docs_dir / "old-slug.md").exists())
        new_doc = kd.parse_doc_text(
            (store.docs_dir / "new-slug.md").read_text(encoding="utf-8"), slug="new-slug"
        )
        self.assertEqual(new_doc.legacy_slugs, ["old-slug"])
        self.assertEqual(new_doc.k_uid, "k-old")
        self.assertIn("参见 [[new-slug]] 与 [[other-doc]]", new_doc.body)
        self.assertIn('print("[[old-slug]]")', new_doc.body)  # 围栏代码块不动
        self.assertIn("行内代码 `[[old-slug]]` 保持不变", new_doc.body)  # 行内代码不动
        self.assertIn("A[[new-slug]] --> B[[other-doc]]", new_doc.body)  # Mermaid 更新
        self.assertIn("assets/new-slug/diag.svg", new_doc.body)
        self.assertNotIn("assets/old-slug/", new_doc.body)
        # 入链文档 + 书籍重写
        other = kd.parse_doc_text(
            (store.docs_dir / "other-doc.md").read_text(encoding="utf-8"), slug="other-doc"
        )
        self.assertIn("[[new-slug]]", other.body)
        self.assertIn("assets/new-slug/diag.svg", other.body)
        book = kd.parse_book_text(
            (store.books_dir / "bk.md").read_text(encoding="utf-8"), book_id="bk"
        )
        self.assertEqual(book.parts[0][1][0].target_slug, "new-slug")
        self.assertIn("[[new-slug]]", book.parts[0][1][0].gloss)
        # captures + assets 迁移
        self.assertFalse((store.captures_dir / "old-slug").exists())
        moved_cap = kd.parse_capture_text(
            (store.captures_dir / "new-slug" / f"{CAPTURE_ID_1}.md").read_text(encoding="utf-8"),
            capture_id=CAPTURE_ID_1,
        )
        self.assertEqual(moved_cap.target_slug, "new-slug")
        self.assertEqual(moved_cap.target_k_uid, "k-old")
        self.assertIn("[[new-slug]]", moved_cap.core)
        self.assertFalse((store.assets_dir / "old-slug").exists())
        self.assertEqual(
            (store.assets_dir / "new-slug" / "diag.svg").read_text(encoding="utf-8"),
            "<svg>diag</svg>",
        )
        # dangling_links == 0
        doctor = self.cli_doctor(store)
        self.assertEqual(doctor["dangling_links"], [])
        # 旧路径全部消失（除 before 快照对照）
        self.assertNotEqual(self.tree(store), before)

    def test_rename_undo_restores_old_layout(self):
        store = self._rename_store()
        before = self.tree(store)
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        self.run_json(
            ["rename", "old-slug", "new-slug", "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        payload = self.cli_undo(store)
        self.assertEqual(payload["resolved"][0]["op"], "rename")
        self.assertEqual(self.tree(store), before)


# ---- AC9：merge ----


class TestMerge(KdCliTestCase):
    def _merge_store(self, with_capture=True):
        store = self.make_store()
        self.write_doc(store, "src-doc", k_uid="k-src", body="源正文 [[src-doc]]。\n")
        self.write_doc(store, "dst-doc", k_uid="k-dst", body="目标正文。\n")
        self.write_doc(store, "inbound", body="见 [[src-doc]]。\n")
        self.write_book(store, "bk", entries=(("src-doc", "", "源", ""),))
        if with_capture:
            self.write_capture(
                store, "src-doc", capture_id=CAPTURE_ID_1, target_k_uid="k-src"
            )
        asset_dir = store.assets_dir / "src-doc"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.svg").write_text("<svg>src</svg>", encoding="utf-8")
        draft = self.write_draft(
            store, "dst-doc", "合并后正文，见 [[src-doc]] 与 [[dst-doc]]。\n",
            k_uid="k-dst", title="目标标题",
        )
        return store, draft

    def test_merge_no_flag_pending_captures_zero_writes(self):
        store, draft = self._merge_store(with_capture=True)
        before = self.tree(store)
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--dry-run",
             "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )
        self.assertEqual(dry["status"], "INVALID_INPUT")
        self.assertIn("PENDING_CAPTURES", dry["error"])
        self.assertEqual(self.tree(store), before)

    def test_merge_apply_guard_catches_capture_added_after_dry_run(self):
        store, draft = self._merge_store(with_capture=False)
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        # dry-run 之后 src 新增一条 capture：apply 的 PENDING_CAPTURES 守卫拒绝
        self.write_capture(
            store, "src-doc", capture_id=CAPTURE_ID_1, target_k_uid="k-src"
        )
        before = self.tree(store)
        blocked = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )
        self.assertIn("PENDING_CAPTURES", blocked["error"])
        self.assertEqual(self.tree(store), before)

    def test_merge_move_captures_updates_target_and_assets(self):
        store, draft = self._merge_store(with_capture=True)
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        applied = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(applied["undo_state"], "committed")
        # src 删除、dst 保留并记录 legacy_slugs
        self.assertFalse((store.docs_dir / "src-doc.md").exists())
        dst = kd.parse_doc_text(
            (store.docs_dir / "dst-doc.md").read_text(encoding="utf-8"), slug="dst-doc"
        )
        self.assertEqual(dst.k_uid, "k-dst")
        self.assertEqual(dst.legacy_slugs, ["src-doc"])
        self.assertIn("[[dst-doc]]", dst.body)
        self.assertNotIn("[[src-doc]]", dst.body)
        # capture 迁移并更新 target_slug + target_k_uid
        self.assertFalse((store.captures_dir / "src-doc").exists())
        moved = kd.parse_capture_text(
            (store.captures_dir / "dst-doc" / f"{CAPTURE_ID_1}.md").read_text(encoding="utf-8"),
            capture_id=CAPTURE_ID_1,
        )
        self.assertEqual(moved.target_slug, "dst-doc")
        self.assertEqual(moved.target_k_uid, "k-dst")
        # assets 迁移、入链重写
        self.assertFalse((store.assets_dir / "src-doc").exists())
        self.assertTrue((store.assets_dir / "dst-doc" / "pic.svg").is_file())
        inbound = kd.parse_doc_text(
            (store.docs_dir / "inbound.md").read_text(encoding="utf-8"), slug="inbound"
        )
        self.assertIn("[[dst-doc]]", inbound.body)
        book = kd.parse_book_text(
            (store.books_dir / "bk.md").read_text(encoding="utf-8"), book_id="bk"
        )
        self.assertEqual(book.parts[0][1][0].target_slug, "dst-doc")
        doctor = self.cli_doctor(store)
        self.assertEqual(doctor["dangling_links"], [])

    def test_merge_consume_removes_captures(self):
        store, draft = self._merge_store(with_capture=True)
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--consume",
             "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        applied = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--consume",
             "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(applied["consumed_captures"], [f"captures/src-doc/{CAPTURE_ID_1}.md"])
        self.assertFalse((store.captures_dir / "src-doc").exists())
        self.assertFalse((store.captures_dir / "dst-doc").exists())
        self.assertFalse((store.docs_dir / "src-doc.md").exists())

    def test_merge_mutually_exclusive_flags_exit_7(self):
        store, draft = self._merge_store(with_capture=True)
        self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft,
             "--move-captures", "--consume", "--dry-run",
             "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )


# ---- AC10：delete 影响面 + 自动裁剪 book + capture 新 slug + doctor ----


class TestDeleteAndDoctor(KdCliTestCase):
    def _delete_store(self):
        store = self.make_store()
        self.write_doc(store, "victim", k_uid="k-victim", body="将被删除。\n")
        self.write_doc(
            store, "other",
            body="见 [[victim]] 与 ![shared](assets/victim/shared.svg)。\n",
        )
        self.write_book(
            store, "bk",
            entries=(("victim", "", "受害", ""), ("other", "", "其他", "")),
        )
        self.write_capture(
            store, "victim", capture_id=CAPTURE_ID_1, target_k_uid="k-victim"
        )
        asset_dir = store.assets_dir / "victim"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "only.svg").write_text("<svg>only</svg>", encoding="utf-8")
        (asset_dir / "shared.svg").write_text("<svg>shared</svg>", encoding="utf-8")
        return store

    def test_delete_dry_run_impact_and_apply_prunes_book(self):
        store = self._delete_store()
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue(dry["dry_run"])
        self.assertIn("plan_token", dry)
        self.assertIn("bk", dry["impacted_books"])
        self.assertEqual([item["slug"] for item in dry["inbound_docs"]], ["other"])
        self.assertEqual(dry["captures"], [f"captures/victim/{CAPTURE_ID_1}.md"])
        self.assertEqual(dry["exclusive_assets"], ["assets/victim/only.svg"])
        self.assertEqual(dry["left_assets"], ["assets/victim/shared.svg"])
        self.assertEqual(
            [item["book_id"] for item in dry["pruned_books"]], ["bk"]
        )
        self.assertEqual(
            dry["degenerate_books"], [{"book_id": "bk", "chapters": 1}]
        )
        before = self.tree(store)
        applied = self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue(applied["deleted"])
        self.assertEqual(applied["undo_state"], "committed")
        self.assertNotEqual(self.tree(store), before)
        # doc / captures / 独占资产删除；共享资产保留
        self.assertFalse((store.docs_dir / "victim.md").exists())
        self.assertFalse((store.captures_dir / "victim").exists())
        self.assertFalse((store.assets_dir / "victim" / "only.svg").exists())
        self.assertTrue((store.assets_dir / "victim" / "shared.svg").is_file())
        # book 自动裁剪到 1 章并标记 degenerate
        book = kd.parse_book_text(
            (store.books_dir / "bk.md").read_text(encoding="utf-8"), book_id="bk"
        )
        entries = [e.target_slug for _pt, es in book.parts for e in es]
        self.assertEqual(entries, ["other"])
        self.assertEqual(
            applied["degenerate_books"], [{"book_id": "bk", "chapters": 1}]
        )
        # 入链文档被 surface 供 Agent 清理
        self.assertEqual([item["slug"] for item in applied["inbound_docs"]], ["other"])
        doctor = self.cli_doctor(store)
        self.assertEqual(
            doctor["degenerate_books"], [{"book_id": "bk", "chapters": 1}]
        )
        self.assertIn(
            {"relpath": "docs/other.md", "target": "victim"}, doctor["dangling_links"]
        )
        # undo 还原完整现场
        payload = self.cli_undo(store)
        self.assertEqual(payload["resolved"][0]["op"], "delete")
        self.assertEqual(self.tree(store), before)

    def test_delete_index_rejected_exit_7(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="正文。\n")
        self.run_json(
            ["delete", "index", "--dry-run", "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )

    def test_capture_new_slug_creates_raw_stub_orphan_zero(self):
        store = self.make_store()
        created = self.cli_capture(store, "fresh-slug", "--title", "新主题")
        self.assertTrue(created["created_stub"])
        doctor = self.cli_doctor(store)
        self.assertEqual(doctor["orphan_captures"], [])
        self.assertEqual(doctor["dangling_links"], [])
        shelf = self.run_json(
            ["shelf", "--store-dir", str(store.root), "--json"]
        )
        by_slug = {item["slug"]: item for item in shelf["items"]}
        self.assertEqual(by_slug["fresh-slug"]["status"], "raw")
        self.assertEqual(by_slug["fresh-slug"]["pending_captures"], 1)
        read = self.run_json(
            ["read", "fresh-slug", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(read["effective_status"], "raw")

    def test_book_create_o_excl_not_gated_and_book_delete_dissolves_only(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="正文。\n")
        self.write_doc(store, "doc-two", body="正文二。\n")
        # 制造 pending：book create 仍不被 INTERRUPTED_OP 门控
        sha = self.doc_sha(store, "doc-one")
        self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/doc-one.md", kd.KD_FILE_KIND_REPLACE, sha,
                    make_doc_text(body="改。\n"),
                )
            ],
        )
        book_text = make_book_text(
            book_id="bk-new", entries=(("doc-one", "", "一", ""), ("doc-two", "", "二", ""))
        )
        book_file = self.input_file("book-new.md", book_text)
        created = self.run_json(
            ["book", "create", "bk-new", "--from-file", book_file,
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(created["action"], "create")
        self.assertTrue((store.books_dir / "bk-new.md").is_file())
        # O_EXCL 再创建 → STALE_BASE 4
        self.run_json(
            ["book", "create", "bk-new", "--from-file", book_file,
             "--store-dir", str(store.root), "--json"],
            expected_code=4,
        )
        # 受门控的 book update 在 pending 存在时 exit 7
        updated_text = make_book_text(
            book_id="bk-new", entries=(("doc-one", "", "一改", ""), ("doc-two", "", "二", ""))
        )
        updated_file = self.input_file("book-updated.md", updated_text)
        blocked = self.run_json(
            ["book", "update", "bk-new", "--from-file", updated_file,
             "--base-sha", kd.file_sha256(store.books_dir / "bk-new.md"),
             "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )
        self.assertIn("INTERRUPTED_OP", blocked["error"])
        # --ignore-interrupted 放行
        self.run_json(
            ["book", "update", "bk-new", "--from-file", updated_file,
             "--base-sha", kd.file_sha256(store.books_dir / "bk-new.md"),
             "--ignore-interrupted", "--store-dir", str(store.root), "--json"]
        )
        # book delete：先 --dry-run 取 plan_token，再 --yes 应用
        dry = self.run_json(
            ["book", "delete", "bk-new", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        self.assertIn("plan_token", dry)
        deleted = self.run_json(
            ["book", "delete", "bk-new", "--yes", "--plan-token", dry["plan_token"],
             "--ignore-interrupted", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(deleted["action"], "delete")
        self.assertFalse((store.books_dir / "bk-new.md").exists())
        # docs 保持 standalone 不变
        self.assertTrue((store.docs_dir / "doc-one.md").is_file())
        self.assertTrue((store.docs_dir / "doc-two.md").is_file())

    def test_book_edit_base_sha_stale_exit_4(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="正文。\n")
        self.write_book(store, "bk", entries=(("doc-one", "", "一", ""),))
        stale = kd.file_sha256(store.books_dir / "bk.md")
        (store.books_dir / "bk.md").write_text(
            make_book_text(book_id="bk", entries=(("doc-one", "", "一", "外部改"),)),
            encoding="utf-8",
        )
        updated = self.input_file(
            "bk-up.md",
            make_book_text(book_id="bk", entries=(("doc-one", "", "一", "新"),)),
        )
        before = self.tree(store)
        payload = self.run_json(
            ["book", "update", "bk", "--from-file", updated, "--base-sha", stale,
             "--store-dir", str(store.root), "--json"],
            expected_code=4,
        )
        self.assertEqual(payload["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)

    def test_doctor_read_only_diagnostics(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="见 [[ghost-doc]]。\n")
        self.write_doc(
            store, "big-doc",
            body="长" * (kd.KD_DOCTOR_OVERSIZED_DOC_CHARS + 5),
        )
        (store.docs_dir / "bad.md").write_text("not a doc\n", encoding="utf-8")
        self.write_book(store, "solo", entries=(("doc-one", "", "一", ""),))
        # 手工 Obsidian 改名留下的 orphan capture：target_k_uid 命中现有 doc
        self.write_capture(
            store, "renamed-old", capture_id=CAPTURE_ID_1,
            target_k_uid="k-uid-1",
        )
        before = self.tree(store)
        doctor = self.cli_doctor(store)
        self.assertEqual(self.tree(store), before)  # 只读、0 写入
        self.assertIn(
            {"relpath": "docs/doc-one.md", "target": "ghost-doc"},
            doctor["dangling_links"],
        )
        self.assertEqual(
            [item["slug"] for item in doctor["oversized_docs"]], ["big-doc"]
        )
        self.assertEqual(
            [item["relpath"] for item in doctor["invalid_files"]], ["docs/bad.md"]
        )
        self.assertEqual(
            doctor["degenerate_books"], [{"book_id": "solo", "chapters": 1}]
        )
        self.assertEqual(len(doctor["orphan_captures"]), 1)
        orphan = doctor["orphan_captures"][0]
        self.assertEqual(orphan["target_slug"], "renamed-old")
        self.assertEqual(orphan["suggested_slug"], "doc-one")
        self.assertFalse(doctor["clean"])

    def test_doctor_sync_conflicts_coarse_mtime(self):
        store = self.make_store()
        doc = self.write_doc(store, "doc-one", body="原始内容 1234。\n")
        self.run_json(["index", "--store-dir", str(store.root), "--json"])
        info = doc.stat()
        original = doc.read_bytes()
        replacement = original.replace("原始内容".encode("utf-8"), "改动内容".encode("utf-8"))
        self.assertEqual(len(replacement), len(original))
        doc.write_bytes(replacement)
        os.utime(doc, ns=(info.st_atime_ns, info.st_mtime_ns))
        doctor = self.cli_doctor(store)
        self.assertEqual(
            [item["relpath"] for item in doctor["sync_conflicts"]],
            ["docs/doc-one.md"],
        )

    def test_doctor_clean_store(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="> [!卡点] 有\n\n正文。\n")
        doctor = self.cli_doctor(store)
        self.assertEqual(doctor["dangling_links"], [])
        self.assertEqual(doctor["orphan_captures"], [])
        self.assertEqual(doctor["degenerate_books"], [])
        self.assertEqual(doctor["oversized_docs"], [])
        self.assertEqual(doctor["invalid_files"], [])
        self.assertEqual(doctor["interrupted_ops"], [])
        self.assertTrue(doctor["clean"])


# ---- I1：多文件 plan/apply 锁内线性化 + delete token 覆盖只读受影响目标 ----


class TestPlanApplyLockLinearization(KdCliTestCase):
    def test_delete_stale_inbound_doc_token_refused_zero_writes(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        self.write_doc(store, "inbound", body="见 [[victim]]。\n")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        # 只读受影响目标（入链 doc / impacted book）也纳入 token
        self.assertIn("docs/inbound.md", dry["targets"])
        (store.docs_dir / "inbound.md").write_text(
            make_doc_text(body="见 [[victim]] 外部改。\n"), encoding="utf-8"
        )
        before = self.tree(store)
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)

    def test_delete_new_inbound_doc_after_dry_run_refused(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.write_doc(store, "late-linker", body="新入链 [[victim]]。\n")
        before = self.tree(store)
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(self.tree(store), before)

    def test_rename_capture_added_after_dry_run_refused(self):
        store = self.make_store()
        self.write_doc(store, "old-slug", body="旧 [[old-slug]]。\n")
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        # dry-run 之后注入 capture（captures/old-slug/ 新文件不在 token 目标集合）
        self.cli_capture(store, "old-slug")
        before = self.tree(store)
        code, out = self.run_main(
            ["rename", "old-slug", "new-slug", "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)
        self.assertTrue((store.docs_dir / "old-slug.md").is_file())
        self.assertFalse((store.docs_dir / "new-slug.md").exists())

    def test_delete_capture_added_after_dry_run_refused(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.cli_capture(store, "victim")
        before = self.tree(store)
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(self.tree(store), before)
        self.assertTrue((store.docs_dir / "victim.md").is_file())

    def test_merge_move_captures_capture_added_after_dry_run_refused(self):
        store = self.make_store()
        self.write_doc(store, "src-doc", body="源。\n")
        self.write_doc(store, "dst-doc", body="目标。\n")
        draft = self.write_draft(store, "dst-doc", "合并后正文。\n")
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.cli_capture(store, "src-doc")
        before = self.tree(store)
        code, out = self.run_main(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--yes", "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(self.tree(store), before)
        self.assertTrue((store.docs_dir / "src-doc.md").is_file())

    def test_interrupted_op_precedes_stale_token(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        self.write_doc(store, "inbound", body="见 [[victim]]。\n")
        self.write_doc(store, "other", body="O1\n")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        # token 已过期（入链 doc 外部改动）+ 存在未解决 pending：门控先于 SHA 失败
        (store.docs_dir / "inbound.md").write_text(
            make_doc_text(body="见 [[victim]] 外部改。\n"), encoding="utf-8"
        )
        sha = self.doc_sha(store, "other")
        self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/other.md", kd.KD_FILE_KIND_REPLACE, sha, make_doc_text(body="O2\n")
                )
            ],
        )
        before = self.tree(store)
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 7, out)
        payload = json.loads(out)
        self.assertIn("INTERRUPTED_OP", payload["error"])
        self.assertNotIn("STALE_BASE", payload["error"])
        self.assertEqual(self.tree(store), before)

    def test_prepare_runs_inside_exclusive_lock(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        observed = {"ran": False, "lock_free": None}

        def prepare(current):
            observed["ran"] = True
            probe = kd.FileLock(current.lock_path)
            observed["lock_free"] = probe.try_exclusive(timeout_ms=0)
            if observed["lock_free"]:
                probe.release()
            raise kd.KdGuardError("PROBE", "prepare probe refusal")

        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", None, prepare=prepare)
        self.assertEqual(ctx.exception.code, "PROBE")
        self.assertTrue(observed["ran"])
        self.assertIs(observed["lock_free"], False)

    # ---- J4：在锁入口注入 capture（计划生成后、取得排他锁前）----

    def _assert_lock_entry_injection_refused(self, store, before, state, injected_rel):
        self.assertTrue(state["fired"])
        expected = dict(before)
        expected[injected_rel] = hashlib.sha256(
            (store.root / injected_rel).read_bytes()
        ).hexdigest()
        self.assertEqual(self.tree(store), expected)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_rename_lock_entry_capture_injection_refused(self):
        store = self.make_store()
        self.write_doc(store, "old-slug", body="旧 [[old-slug]]。\n")
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        before = self.tree(store)
        state, injected_rel = self.inject_capture_at_lock_entry("old-slug")
        code, out = self.run_main(
            ["rename", "old-slug", "new-slug", "--yes",
             "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self._assert_lock_entry_injection_refused(store, before, state, injected_rel)
        self.assertTrue((store.docs_dir / "old-slug.md").is_file())
        self.assertFalse((store.docs_dir / "new-slug.md").exists())

    def test_delete_lock_entry_capture_injection_refused(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="被删。\n")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        before = self.tree(store)
        state, injected_rel = self.inject_capture_at_lock_entry("victim")
        code, out = self.run_main(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self._assert_lock_entry_injection_refused(store, before, state, injected_rel)
        self.assertTrue((store.docs_dir / "victim.md").is_file())

    def test_merge_move_captures_lock_entry_capture_injection_refused(self):
        store = self.make_store()
        self.write_doc(store, "src-doc", body="源。\n")
        self.write_doc(store, "dst-doc", body="目标。\n")
        draft = self.write_draft(store, "dst-doc", "合并后正文。\n")
        dry = self.run_json(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        before = self.tree(store)
        state, injected_rel = self.inject_capture_at_lock_entry("src-doc")
        code, out = self.run_main(
            ["merge", "src-doc", "dst-doc", "--from-file", draft, "--move-captures",
             "--yes", "--plan-token", dry["plan_token"], "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self._assert_lock_entry_injection_refused(store, before, state, injected_rel)
        self.assertTrue((store.docs_dir / "src-doc.md").is_file())
        self.assertFalse((store.captures_dir / "dst-doc").exists())


# ---- I2：delete 独占资产基于「删除后存活源集合」判定 ----


class TestDeleteAssetSurvivorSet(KdCliTestCase):
    def _delete_with_asset(self, store, asset_name, text="<svg/>"):
        asset_dir = store.assets_dir / "victim"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / asset_name).write_text(text, encoding="utf-8")

    def test_asset_referenced_only_by_own_capture_deleted(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self.write_capture(
            store, "victim", capture_id=CAPTURE_ID_1,
            core="素材引用 ![x](assets/victim/own-cap.svg)",
        )
        self._delete_with_asset(store, "own-cap.svg")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(dry["exclusive_assets"], ["assets/victim/own-cap.svg"])
        self.assertEqual(dry["left_assets"], [])
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse((store.assets_dir / "victim" / "own-cap.svg").exists())

    def test_asset_referenced_by_invalid_human_files_kept(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self._delete_with_asset(store, "shared-doc.svg")
        self._delete_with_asset(store, "shared-book.svg")
        self._delete_with_asset(store, "orphan.svg")
        # 无效人类 docs / books（解析失败）仍引用资产 → 不得误删
        (store.docs_dir / "weird.md").write_text(
            "非 frontmatter 文本 ![x](assets/victim/shared-doc.svg)\n",
            encoding="utf-8",
        )
        (store.books_dir / "badbk.md").write_text(
            "乱码书籍 ![y](assets/victim/shared-book.svg)\n", encoding="utf-8"
        )
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(dry["exclusive_assets"], ["assets/victim/orphan.svg"])
        self.assertEqual(
            dry["left_assets"],
            ["assets/victim/shared-book.svg", "assets/victim/shared-doc.svg"],
        )
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse((store.assets_dir / "victim" / "orphan.svg").exists())
        self.assertTrue((store.assets_dir / "victim" / "shared-doc.svg").is_file())
        self.assertTrue((store.assets_dir / "victim" / "shared-book.svg").is_file())

    def test_asset_referenced_only_by_pruned_book_entry_deleted(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self.write_doc(store, "other", body="其他。\n")
        self.write_book(
            store, "bk",
            intro="导言 ![k](assets/victim/keep.svg)",
            entries=(
                ("victim", "", "受害", "见 ![x](assets/victim/gloss.svg)"),
                ("other", "", "其他", ""),
            ),
        )
        self._delete_with_asset(store, "gloss.svg")
        self._delete_with_asset(store, "keep.svg")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(dry["exclusive_assets"], ["assets/victim/gloss.svg"])
        self.assertEqual(dry["left_assets"], ["assets/victim/keep.svg"])
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse((store.assets_dir / "victim" / "gloss.svg").exists())
        self.assertTrue((store.assets_dir / "victim" / "keep.svg").is_file())

    def test_asset_referenced_by_invalid_utf8_unpruned_book_kept(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self.write_doc(store, "other", body="其他。\n")
        self._delete_with_asset(store, "utf8.svg")
        book_text = make_book_text(
            book_id="badutf8",
            entries=(
                ("victim", "", "受害", "见 ![x](assets/victim/utf8.svg)"),
                ("other", "", "其他", ""),
            ),
        )
        # 非法 UTF-8 字节：scan_books 严格解码失败 → 真实 delete 计划不裁剪该书
        (store.books_dir / "badutf8.md").write_bytes(
            book_text.encode("utf-8") + b"\xff\xfe\n"
        )
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(dry["exclusive_assets"], [])
        self.assertEqual(dry["left_assets"], ["assets/victim/utf8.svg"])
        self.assertEqual(dry["pruned_books"], [])
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue((store.assets_dir / "victim" / "utf8.svg").is_file())
        self.assertIn(
            "assets/victim/utf8.svg",
            (store.books_dir / "badutf8.md").read_bytes().decode("utf-8", "ignore"),
        )

    def test_asset_referenced_by_surviving_part_title_kept(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self.write_doc(store, "other", body="其他。\n")
        book_text = (
            "---\n"
            "book_id: bk\n"
            "title: 书\n"
            "category: algorithms\n"
            "summary: 摘要\n"
            "updated_at: 2026-12-21\n"
            "---\n\n"
            "导言。\n\n"
            "## 阅读目录\n\n"
            "### Part ![p](assets/victim/part.svg)\n\n"
            "1. [[victim|受害]]\n"
            "2. [[other|其他]]\n"
        )
        (store.books_dir / "bk.md").write_text(book_text, encoding="utf-8")
        self._delete_with_asset(store, "part.svg")
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(dry["exclusive_assets"], [])
        self.assertEqual(dry["left_assets"], ["assets/victim/part.svg"])
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue((store.assets_dir / "victim" / "part.svg").is_file())
        # 分段标题在裁剪后被保留重发
        self.assertIn(
            "### Part ![p](assets/victim/part.svg)",
            (store.books_dir / "bk.md").read_text(encoding="utf-8"),
        )


# ---- I3：book create 走受保护变更核心（跳过 INTERRUPTED_OP，记 committed undo） ----


class TestBookCreateUndo(KdCliTestCase):
    def test_book_create_records_committed_undo_and_undo_removes(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="正文。\n")
        book_file = self.input_file(
            "bk-new.md",
            make_book_text(book_id="bk-new", entries=(("doc-one", "", "一", ""),)),
        )
        created = self.run_json(
            ["book", "create", "bk-new", "--from-file", book_file,
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(created["undo_state"], "committed")
        self.assertTrue(created["undo_entry_id"])
        self.assertTrue((store.books_dir / "bk-new.md").is_file())
        payload = self.cli_undo(store)
        self.assertEqual(payload["resolved"][0]["op"], "book")
        self.assertEqual(payload["resolved"][0]["from_state"], "committed")
        self.assertFalse((store.books_dir / "bk-new.md").exists())
        self.assertTrue((store.docs_dir / "doc-one.md").is_file())

    def test_book_create_succeeds_while_unrelated_pending_exists(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="正文。\n")
        sha = self.doc_sha(store, "doc-one")
        pending = self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/doc-one.md", kd.KD_FILE_KIND_REPLACE, sha,
                    make_doc_text(body="改。\n"),
                )
            ],
        )
        book_file = self.input_file(
            "bk-new.md",
            make_book_text(book_id="bk-new", entries=(("doc-one", "", "一", ""),)),
        )
        created = self.run_json(
            ["book", "create", "bk-new", "--from-file", book_file,
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(created["undo_state"], "committed")
        self.assertTrue((store.books_dir / "bk-new.md").is_file())
        # 仅跳过 INTERRUPTED_OP：unrelated pending 条目仍钉死在场
        self.assertEqual(
            [e["entry_id"] for e in kd.kd_undo_pending_entries(store)],
            [pending["entry_id"]],
        )
        self.assertEqual(len(self.undo_entry_files(store)), 2)


# ---- I4：plain undo 后 fail-soft 派生同步 ----


class TestUndoDerivedSync(KdCliTestCase):
    def test_undo_restores_index_rows_without_manual_sync(self):
        store = self.make_store()
        self.write_doc(store, "victim", body="正文。\n")
        self.write_capture(store, "victim", capture_id=CAPTURE_ID_1)
        dry = self.run_json(
            ["delete", "victim", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.run_json(
            ["delete", "victim", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(
            self.db_rows(store, "SELECT slug FROM docs WHERE slug = 'victim'"), []
        )
        self.assertEqual(
            self.db_rows(store, "SELECT capture_id FROM captures WHERE slug = 'victim'"),
            [],
        )
        self.cli_undo(store)
        self.assertEqual(
            self.db_rows(store, "SELECT slug FROM docs WHERE slug = 'victim'"),
            [{"slug": "victim"}],
        )
        self.assertEqual(
            self.db_rows(store, "SELECT capture_id FROM captures WHERE slug = 'victim'"),
            [{"capture_id": CAPTURE_ID_1}],
        )

    def test_undo_sync_failure_fail_soft(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        draft = self.write_draft(store, "a", "A2 更新。\n")
        self.cli_write(store, "a", draft, "--base-sha", self.doc_sha(store, "a"))
        original = kd._kd_sync_locked

        def boom(_store, rebuild=False):
            raise RuntimeError("simulated undo sync failure")

        kd._kd_sync_locked = boom
        try:
            payload = self.cli_undo(store)
            self.assertEqual(payload["status"], "OK")
            self.assertIn("simulated undo sync failure", payload["derived_sync_warning"])
            self.assertTrue(store.dirty_path.exists())
        finally:
            kd._kd_sync_locked = original
        self.assertIn("A1", (store.docs_dir / "a.md").read_text(encoding="utf-8"))


# ---- I5：链接重写不触碰有效代码区域（未闭合围栏到 EOF / 跨行行内代码） ----


class TestRewriteCodeRegions(KdCliTestCase):
    def _rename_body(self, body):
        store = self.make_store()
        self.write_doc(store, "old-slug", body=body)
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        self.run_json(
            ["rename", "old-slug", "new-slug", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        return kd.parse_doc_text(
            (store.docs_dir / "new-slug.md").read_text(encoding="utf-8"), slug="new-slug"
        ).body

    def test_unclosed_fence_protected_through_eof(self):
        store = self.make_store()
        body = (
            "正文见 [[old-slug]]。\n\n"
            "```python\n"
            "print('[[old-slug]]')\n"
            "![x](assets/old-slug/diag.svg)\n"
        )
        self.write_doc(store, "old-slug", body=body)
        asset_dir = store.assets_dir / "old-slug"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "diag.svg").write_text("<svg/>", encoding="utf-8")
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        self.run_json(
            ["rename", "old-slug", "new-slug", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        new_doc = kd.parse_doc_text(
            (store.docs_dir / "new-slug.md").read_text(encoding="utf-8"), slug="new-slug"
        )
        self.assertIn("正文见 [[new-slug]]。", new_doc.body)
        # 未闭合围栏（CommonMark 延续到 EOF）内的链接/资产路径逐字保留
        self.assertIn("print('[[old-slug]]')", new_doc.body)
        self.assertIn("![x](assets/old-slug/diag.svg)", new_doc.body)

    def test_multiline_inline_code_span_protected(self):
        store = self.make_store()
        body = (
            "行内代码 `[[old-slug]]\n"
            "仍属代码 [[old-slug]]` 结束，正文 [[old-slug]]。\n"
        )
        self.write_doc(store, "old-slug", body=body)
        dry = self.run_json(
            ["rename", "old-slug", "new-slug", "--dry-run",
             "--store-dir", str(store.root), "--json"]
        )
        self.run_json(
            ["rename", "old-slug", "new-slug", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"]
        )
        new_doc = kd.parse_doc_text(
            (store.docs_dir / "new-slug.md").read_text(encoding="utf-8"), slug="new-slug"
        )
        self.assertEqual(
            new_doc.body,
            "行内代码 `[[old-slug]]\n仍属代码 [[old-slug]]` 结束，正文 [[new-slug]]。\n",
        )

    def test_heading_interrupts_inline_code_paragraph(self):
        body = (
            "`code [[old-slug]]`\n"
            "## Heading [[old-slug]]\n"
            "`open\n"
            "## Heading2 [[old-slug]]`\n"
        )
        expected = (
            "`code [[old-slug]]`\n"
            "## Heading [[new-slug]]\n"
            "`open\n"
            "## Heading2 [[new-slug]]`\n"
        )
        self.assertEqual(self._rename_body(body), expected)

    def test_blockquote_interrupts_inline_code_paragraph(self):
        body = (
            "`open\n"
            "> quote [[old-slug]]\n"
            "`[[old-slug]]`\n"
            "> quoted [[old-slug]]\n"
        )
        expected = (
            "`open\n"
            "> quote [[new-slug]]\n"
            "`[[old-slug]]`\n"
            "> quoted [[new-slug]]\n"
        )
        self.assertEqual(self._rename_body(body), expected)

    def test_list_item_interrupts_and_lazy_continuation_grouped(self):
        body = (
            "`open\n"
            "- item [[old-slug]]\n"
            "- item `[[old-slug]]\n"
            "  continued [[old-slug]]` tail [[old-slug]]\n"
        )
        expected = (
            "`open\n"
            "- item [[new-slug]]\n"
            "- item `[[old-slug]]\n"
            "  continued [[old-slug]]` tail [[new-slug]]\n"
        )
        self.assertEqual(self._rename_body(body), expected)

    def test_thematic_break_interrupts_inline_code_paragraph(self):
        body = (
            "`open\n"
            "---\n"
            "after [[old-slug]]`\n"
        )
        expected = (
            "`open\n"
            "---\n"
            "after [[new-slug]]`\n"
        )
        self.assertEqual(self._rename_body(body), expected)

    def test_blank_line_ends_inline_code_span(self):
        body = "`open\n\n[[old-slug]]`\n"
        expected = "`open\n\n[[new-slug]]`\n"
        self.assertEqual(self._rename_body(body), expected)


# ---- J2：O_EXCL 碰撞不得留下虚假 pending 门控 ----


class TestCreateCollisionPendingCleanup(KdCliTestCase):
    def test_o_excl_collision_between_recheck_and_open_cleans_pending(self):
        store = self.make_store()
        original_recheck = kd._kd_recheck_before_mutate
        injected = {"done": False}

        def racing_recheck(store_arg, change):
            original_recheck(store_arg, change)
            if change.relpath == "books/race.md" and not injected["done"]:
                injected["done"] = True
                target = store_arg.root / "books/race.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"external-bytes\n")

        kd._kd_recheck_before_mutate = racing_recheck
        try:
            with self.assertRaises(kd.KdStaleBaseError):
                kd.kd_apply_mutation(
                    store,
                    "book",
                    [
                        kd.KdFileChange(
                            "books/race.md",
                            kd.KD_FILE_KIND_CREATE,
                            post_text="ours\n",
                        )
                    ],
                )
        finally:
            kd._kd_recheck_before_mutate = original_recheck
        self.assertTrue(injected["done"])
        self.assertEqual(
            (store.root / "books/race.md").read_bytes(), b"external-bytes\n"
        )
        self.assertEqual(self.undo_entry_files(store), [])
        self.assertEqual(kd.kd_undo_pending_entries(store), [])
        # 无虚假门控：后续受保护写入不被 INTERRUPTED_OP 拒绝
        self.write_doc(store, "a", body="A1\n")
        result = kd.kd_apply_mutation(
            store,
            "write",
            [
                kd.KdFileChange(
                    "docs/a.md",
                    kd.KD_FILE_KIND_REPLACE,
                    self.doc_sha(store, "a"),
                    make_doc_text(body="A2\n"),
                )
            ],
        )
        self.assertEqual(result["undo_state"], "committed")

    def test_o_excl_collision_after_earlier_mutation_retains_pending(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        original_recheck = kd._kd_recheck_before_mutate

        def racing_recheck(store_arg, change):
            original_recheck(store_arg, change)
            if change.relpath == "books/race.md":
                target = store_arg.root / "books/race.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"external\n")

        kd._kd_recheck_before_mutate = racing_recheck
        try:
            with self.assertRaises(kd.KdStaleBaseError):
                kd.kd_apply_mutation(
                    store,
                    "book",
                    [
                        kd.KdFileChange(
                            "docs/a.md",
                            kd.KD_FILE_KIND_REPLACE,
                            self.doc_sha(store, "a"),
                            make_doc_text(body="A2\n"),
                        ),
                        kd.KdFileChange(
                            "books/race.md",
                            kd.KD_FILE_KIND_CREATE,
                            post_text="ours\n",
                        ),
                    ],
                )
        finally:
            kd._kd_recheck_before_mutate = original_recheck
        # 首个目标已被本 op 改写 → pending 保留供恢复
        self.assertIn("A2", (store.docs_dir / "a.md").read_text(encoding="utf-8"))
        self.assertEqual((store.root / "books/race.md").read_bytes(), b"external\n")
        pending = kd.kd_undo_pending_entries(store)
        self.assertEqual(len(pending), 1)
        self.assertEqual(
            sorted(pending[0]["files"]), ["books/race.md", "docs/a.md"]
        )
        # 门控生效：后续受保护写入被 INTERRUPTED_OP 拒绝
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(
                store,
                "write",
                [
                    kd.KdFileChange(
                        "docs/a.md",
                        kd.KD_FILE_KIND_REPLACE,
                        self.doc_sha(store, "a"),
                        make_doc_text(body="A3\n"),
                    )
                ],
            )
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)

    def test_stale_after_completed_replace_retains_pending_and_resolves(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        pre_bytes = (store.docs_dir / "a.md").read_bytes()
        original_apply = kd._kd_apply_change

        def apply_then_stale(store_arg, change):
            original_apply(store_arg, change)  # os.replace 已完成
            raise kd.KdStaleBaseError("post-write failure")

        kd._kd_apply_change = apply_then_stale
        try:
            with self.assertRaises(kd.KdStaleBaseError):
                kd.kd_apply_mutation(
                    store,
                    "write",
                    [
                        kd.KdFileChange(
                            "docs/a.md",
                            kd.KD_FILE_KIND_REPLACE,
                            self.doc_sha(store, "a"),
                            make_doc_text(body="A2\n"),
                        )
                    ],
                )
        finally:
            kd._kd_apply_change = original_apply
        # 磁盘已是新内容，pending 记录必须保留（不得被 STALE_BASE 快速清理抹掉）
        self.assertIn("A2", (store.docs_dir / "a.md").read_text(encoding="utf-8"))
        pending = kd.kd_undo_pending_entries(store)
        self.assertEqual(len(pending), 1)
        self.assertEqual(sorted(pending[0]["files"]), ["docs/a.md"])
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(
                store,
                "write",
                [
                    kd.KdFileChange(
                        "docs/a.md",
                        kd.KD_FILE_KIND_REPLACE,
                        self.doc_sha(store, "a"),
                        make_doc_text(body="A3\n"),
                    )
                ],
            )
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)
        kd.kd_undo_resolve(store)
        self.assertEqual((store.docs_dir / "a.md").read_bytes(), pre_bytes)
        self.assertEqual(kd.kd_undo_pending_entries(store), [])


# ---- 链接重写/提取：容器感知分组（块引用 / setext / 列表打断规则） ----


class TestInlineCodeContainerGrouping(KdCliTestCase):
    def rewrite(self, body):
        return kd._kd_rewrite_links_in_text(body, "old-slug", "new-slug")

    def assert_rewrite(self, body, expected, hits):
        new_body, count = self.rewrite(body)
        self.assertEqual(new_body, expected)
        self.assertEqual(count, hits)

    def assert_links(self, body, expected):
        self.assertEqual(kd._kd_extract_wikilinks(body), expected)

    # -- 块引用内多行代码跨度 --
    def test_blockquote_multiline_code_span_preserved_tail_rewritten(self):
        body = "> `[[old-slug]]\n> continued` tail [[old-slug]]\n"
        self.assert_rewrite(
            body, "> `[[old-slug]]\n> continued` tail [[new-slug]]\n", 1
        )

    def test_blockquote_multiline_code_span_extraction(self):
        body = "> `[[alpha-one]]\n> continued` tail [[beta-two]]\n"
        self.assert_links(body, ["beta-two"])

    def test_nested_blockquote_multiline_code_span(self):
        body = ">> `[[old-slug]]\n>> continued` tail [[old-slug]]\n"
        self.assert_rewrite(
            body, ">> `[[old-slug]]\n>> continued` tail [[new-slug]]\n", 1
        )
        spaced = "> > `[[alpha-one]]\n> > continued` tail [[beta-two]]\n"
        self.assert_links(spaced, ["beta-two"])
        self.assert_links(">> `[[alpha-one]]\n>> c` [[beta-two]]\n", ["beta-two"])

    def test_list_item_inside_blockquote_multiline_code_span(self):
        body = "> - `[[old-slug]]\n>   continued` tail [[old-slug]]\n"
        self.assert_rewrite(
            body, "> - `[[old-slug]]\n>   continued` tail [[new-slug]]\n", 1
        )
        self.assert_links(
            "> - `[[alpha-one]]\n>   continued` tail [[beta-two]]\n", ["beta-two"]
        )

    def test_blockquote_lazy_continuation_pairs_code_span(self):
        body = "> `[[old-slug]]\ncontinued` tail [[old-slug]]\n"
        self.assert_rewrite(
            body, "> `[[old-slug]]\ncontinued` tail [[new-slug]]\n", 1
        )

    def test_blockquote_boundaries_still_split_paragraphs(self):
        # 进入 / 离开引用块、嵌套深度变化均终止分组
        body = (
            "`open\n"
            "> quote [[old-slug]]`\n"
            "\n"
            "> `open2\n"
            "> > nested [[old-slug]]`\n"
        )
        expected = (
            "`open\n"
            "> quote [[new-slug]]`\n"
            "\n"
            "> `open2\n"
            "> > nested [[new-slug]]`\n"
        )
        self.assert_rewrite(body, expected, 2)

    # -- setext 下划线终止分组 --
    def test_setext_equals_underline_terminates_grouping(self):
        body = "`open\n===\n[[old-slug]]`\n"
        self.assert_rewrite(body, "`open\n===\n[[new-slug]]`\n", 1)
        self.assert_links("`open\n===\n[[alpha-one]]`\n", ["alpha-one"])

    def test_setext_dash_underline_terminates_grouping(self):
        body = "`open\n---\n[[old-slug]]`\n"
        self.assert_rewrite(body, "`open\n---\n[[new-slug]]`\n", 1)
        self.assert_links("`open\n---\n[[alpha-one]]`\n", ["alpha-one"])
        short = "`open\n--\n[[old-slug]]`\n"
        self.assert_rewrite(short, "`open\n--\n[[new-slug]]`\n", 1)
        single = "`open\n-\n[[old-slug]]`\n"
        self.assert_rewrite(single, "`open\n-\n[[new-slug]]`\n", 1)

    def test_code_span_inside_setext_heading_content_still_pairs(self):
        body = "`[[old-slug]]\ncontinued [[old-slug]]` x [[old-slug]]\n===\n[[old-slug]]\n"
        expected = (
            "`[[old-slug]]\ncontinued [[old-slug]]` x [[new-slug]]\n===\n[[new-slug]]\n"
        )
        self.assert_rewrite(body, expected, 2)
        self.assert_links(
            "`[[alpha-one]]\nc [[alpha-one]]` x [[beta-two]]\n===\n[[gamma-three]]\n",
            ["beta-two", "gamma-three"],
        )

    def test_equals_line_without_paragraph_is_plain_text(self):
        # 无活动段落时 `===` 只是普通文本行，不终止后续段落分组
        body = "===\n`open\n[[old-slug]]`\n"
        self.assert_rewrite(body, body, 0)

    # -- 无法打断段落的列表标记 --
    def test_ordered_list_not_starting_at_one_cannot_interrupt(self):
        body = "`open\n2. [[old-slug]]\nclose`\n"
        self.assert_rewrite(body, body, 0)
        self.assert_links("`open\n2. [[alpha-one]]\nclose`\n", [])

    def test_empty_list_item_cannot_interrupt_paragraph(self):
        for marker in ("*", "+", "1."):
            body = f"`open\n{marker} \n[[old-slug]]`\n"
            self.assert_rewrite(body, body, 0)
            self.assert_links(f"`open\n{marker}\n[[alpha-one]]`\n", [])

    def test_ordered_list_starting_at_one_interrupts(self):
        body = "`open\n1. [[old-slug]]\nclose`\n"
        self.assert_rewrite(body, "`open\n1. [[new-slug]]\nclose`\n", 1)

    def test_list_starting_at_two_without_active_paragraph_is_normal(self):
        body = "2. item [[old-slug]]\n3. item `[[old-slug]]\n   cont` [[old-slug]]\n"
        expected = (
            "2. item [[new-slug]]\n3. item `[[old-slug]]\n   cont` [[new-slug]]\n"
        )
        self.assert_rewrite(body, expected, 2)
        self.assert_links(
            "2. item [[alpha-one]]\n3. item `[[x-one]]\n   cont` [[beta-two]]\n",
            ["alpha-one", "beta-two"],
        )

    def test_sibling_items_after_list_item_start_fresh_paragraphs(self):
        # 同级后续项（含 `2.` / 空项）不受「打断段落」限制
        body = "1. `open\n2. [[old-slug]]`\n"
        self.assert_rewrite(body, "1. `open\n2. [[new-slug]]`\n", 1)
        bare = "- `open\n-\n[[old-slug]]`\n"
        self.assert_rewrite(bare, "- `open\n-\n[[new-slug]]`\n", 1)


# ---- I6：补充 CLI 级 AC 腿 ----


class TestAdditionalCliLegs(KdCliTestCase):
    def test_undo_third_hash_exit_4_then_force(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        draft = self.write_draft(store, "a", "A2 更新。\n")
        self.cli_write(store, "a", draft, "--base-sha", self.doc_sha(store, "a"))
        # 外部第三哈希人类编辑
        (store.docs_dir / "a.md").write_text(
            make_doc_text(body="A3 人类编辑。\n"), encoding="utf-8"
        )
        before = self.tree(store)
        code, out = self.run_main(
            ["undo", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 4, out)
        self.assertEqual(json.loads(out)["status"], "STALE_BASE")
        self.assertEqual(self.tree(store), before)
        forced = self.cli_undo(store, "--force")
        self.assertEqual(forced["resolved"][0]["from_state"], "committed")
        self.assertIn("A1", (store.docs_dir / "a.md").read_text(encoding="utf-8"))

    def test_delete_oversized_undo_too_large_and_no_undo_escape(self):
        store = self.make_store()
        self.write_doc(store, "big", body="x" * (4 * 1024 * 1024))
        dry = self.run_json(
            ["delete", "big", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        before = self.tree(store)
        blocked = self.run_json(
            ["delete", "big", "--yes", "--plan-token", dry["plan_token"],
             "--store-dir", str(store.root), "--json"],
            expected_code=7,
        )
        self.assertIn("UNDO_TOO_LARGE", blocked["error"])
        self.assertEqual(self.tree(store), before)
        applied = self.run_json(
            ["delete", "big", "--yes", "--plan-token", dry["plan_token"],
             "--no-undo", "--store-dir", str(store.root), "--json"]
        )
        self.assertIsNone(applied["undo_entry_id"])
        self.assertIsNone(applied["undo_state"])
        self.assertFalse((store.docs_dir / "big.md").exists())

    def test_book_add_reorder_remove_actions(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", body="一。\n")
        self.write_doc(store, "doc-two", body="二。\n")
        self.write_doc(store, "doc-three", body="三。\n")
        self.write_book(
            store, "bk",
            entries=(("doc-one", "", "一", ""), ("doc-two", "", "二", "")),
        )

        def apply_book(action, entries, name):
            path = self.input_file(
                name, make_book_text(book_id="bk", entries=entries)
            )
            return self.run_json(
                ["book", action, "bk", "--from-file", path,
                 "--base-sha", kd.file_sha256(store.books_dir / "bk.md"),
                 "--store-dir", str(store.root), "--json"]
            )

        added = apply_book(
            "add",
            (
                ("doc-one", "", "一", ""),
                ("doc-two", "", "二", ""),
                ("doc-three", "", "三", ""),
            ),
            "bk-add.md",
        )
        self.assertEqual(added["action"], "add")
        self.assertEqual(self.book_entries(store, "bk"), ["doc-one", "doc-two", "doc-three"])
        reordered = apply_book(
            "reorder",
            (
                ("doc-two", "", "二", ""),
                ("doc-one", "", "一", ""),
                ("doc-three", "", "三", ""),
            ),
            "bk-reorder.md",
        )
        self.assertEqual(reordered["action"], "reorder")
        self.assertEqual(self.book_entries(store, "bk"), ["doc-two", "doc-one", "doc-three"])
        removed = apply_book(
            "remove",
            (("doc-two", "", "二", ""), ("doc-three", "", "三", "")),
            "bk-remove.md",
        )
        self.assertEqual(removed["action"], "remove")
        self.assertEqual(self.book_entries(store, "bk"), ["doc-two", "doc-three"])

    def test_h1_assets_namespace_intersection_warning(self):
        store = self.make_store()
        self.write_doc(store, "a", body="A1\n")
        pending = self.crash_pending(
            store,
            "write",
            [
                kd.KdFileChange(
                    "assets/a/x.svg", kd.KD_FILE_KIND_CREATE, post_text="<svg/>"
                )
            ],
        )
        payload = self.cli_capture(store, "a")
        self.assertEqual(len(payload["warnings"]), 1)
        warning = payload["warnings"][0]
        self.assertEqual(warning["code"], kd.KD_WARN_PENDING_OVERLAP)
        self.assertEqual(warning["entry_id"], pending["entry_id"])
        self.assertEqual(warning["files"], ["assets/a/x.svg"])
        self.assertEqual(
            warning["resolution_paths"], ["knowledgedock undo", "knowledgedock undo --discard-pending --yes"]
        )


class TestCategoryCli(KdCliTestCase):
    """C1/AC1/AC3：`knowledgedock category list|set|remove` 全链、fail-closed 与人类模式输出。"""

    def category_argv(self, store, *rest):
        return ["category", *rest, "--store-dir", str(store.root), "--json"]

    def test_ac1_set_list_undo_full_chain(self):
        store = self.make_store()
        payload = self.run_json(
            self.category_argv(
                store, "set", "retrieval-and-algorithms", "信息检索与图算法"
            )
        )
        self.assertEqual(payload["action"], "set")
        self.assertEqual(payload["category"], "retrieval-and-algorithms")
        self.assertEqual(payload["label"], "信息检索与图算法")
        self.assertEqual(payload["relpath"], "categories.json")
        self.assertEqual(payload["undo_state"], "committed")
        raw = store.categories_path.read_bytes()
        self.assertEqual(
            raw.decode("utf-8"),
            kd.kd_render_categories_text(
                {"retrieval-and-algorithms": "信息检索与图算法"}
            ),
        )
        self.assertEqual(payload["file_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(
            json.loads(raw.decode("utf-8")),
            {
                "schema_version": 1,
                "labels": {"retrieval-and-algorithms": "信息检索与图算法"},
            },
        )
        self.assertEqual(
            [entry["op"] for entry in kd.kd_undo_committed_entries(store)],
            ["category"],
        )

        listed = self.run_json(self.category_argv(store, "list"))
        self.assertEqual(listed["action"], "list")
        self.assertEqual(listed["count"], len(listed["categories"]))
        by_cat = {row["category"]: row for row in listed["categories"]}
        self.assertEqual(
            by_cat["retrieval-and-algorithms"],
            {
                "category": "retrieval-and-algorithms",
                "label": "信息检索与图算法",
                "custom": True,
            },
        )
        self.assertEqual(by_cat["llm-engineering"]["label"], "大模型与 Agent 工程")
        self.assertFalse(by_cat["llm-engineering"]["custom"])
        self.assertEqual(len(by_cat), 12)

        undone = self.run_json(["undo", "--store-dir", str(store.root), "--json"])
        self.assertEqual(undone["resolved"][0]["op"], "category")
        self.assertFalse(store.categories_path.exists())
        listed_after = self.run_json(self.category_argv(store, "list"))
        by_cat_after = {row["category"]: row for row in listed_after["categories"]}
        self.assertFalse(by_cat_after["retrieval-and-algorithms"]["custom"])
        self.assertEqual(
            by_cat_after["retrieval-and-algorithms"]["label"], "信息检索与图算法"
        )

    def test_set_remove_validation_zero_writes(self):
        store = self.make_store()
        before = self.tree(store)
        for argv in (
            self.category_argv(store, "set", "BadCat", "标签"),
            self.category_argv(store, "set", "cat-a", "行1\n行2"),
            self.category_argv(store, "set", "cat-a", "x" * 65),
            self.category_argv(store, "set", "cat-a", ""),
            self.category_argv(store, "set", "cat-a", "   "),
            self.category_argv(store, "set", "cat-a", "带\t制表"),
            self.category_argv(store, "set", "cat-a", "控\x00制"),
            self.category_argv(store, "remove", "BadCat"),
        ):
            code, out = self.run_main(argv)
            self.assertEqual(code, 7, (argv, out))
            self.assertEqual(json.loads(out)["status"], "INVALID_INPUT")
            self.assertFalse(store.categories_path.exists())
            self.assertEqual(self.tree(store), before, argv)
        for argv in (
            self.category_argv(store, "set", "cat-a"),
            self.category_argv(store, "set"),
            self.category_argv(store, "remove"),
            self.category_argv(store, "remove", "cat-a", "多余"),
            self.category_argv(store, "list", "多余"),
        ):
            code, out = self.run_main(argv)
            self.assertEqual(code, 2, (argv, out))
        self.assertFalse(store.categories_path.exists())

    def test_remove_missing_key_exit_5_and_last_key_keeps_empty_labels(self):
        store = self.make_store()
        code, out = self.run_main(self.category_argv(store, "remove", "general"))
        self.assertEqual(code, 5, out)
        self.assertEqual(json.loads(out)["status"], "NOT_FOUND")
        self.assertFalse(store.categories_path.exists())

        self.run_json(self.category_argv(store, "set", "general", "通用"))
        self.run_json(self.category_argv(store, "set", "concurrency", "并发编程"))
        before = store.categories_path.read_bytes()
        code, out = self.run_main(
            self.category_argv(store, "remove", "llm-engineering")
        )
        self.assertEqual(code, 5, out)
        self.assertEqual(store.categories_path.read_bytes(), before)

        removed = self.run_json(self.category_argv(store, "remove", "general"))
        self.assertEqual(removed["action"], "remove")
        self.assertEqual(
            json.loads(store.categories_path.read_text(encoding="utf-8"))["labels"],
            {"concurrency": "并发编程"},
        )
        removed_last = self.run_json(
            self.category_argv(store, "remove", "concurrency")
        )
        self.assertEqual(removed_last["action"], "remove")
        self.assertEqual(
            json.loads(store.categories_path.read_text(encoding="utf-8")),
            {"schema_version": 1, "labels": {}},
        )

    def test_ac3_fail_closed_corrupt_and_high_version_zero_writes(self):
        cases = (
            ("{not json", 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": {"x": "y"}', 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": []}', 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": {"Bad": "y"}}', 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": {"ok": "a\\nb"}}', 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": {}', 7, "INVALID_INPUT"),
            ('{"schema_version": 1, "labels": {}, "extra": 1}', 7, "INVALID_INPUT"),
            ('{"schema_version": 2, "labels": {}}', 6, "SCHEMA_VERSION"),
            ('{"schema_version": 2, "labels": {"general": "覆盖"}}', 6, "SCHEMA_VERSION"),
        )
        for index, (content, expected_code, expected_status) in enumerate(cases):
            store = self.make_store(name=f"store-failclosed-{index}")
            store.categories_path.write_text(content, encoding="utf-8")
            before_tree = self.tree(store)
            before_bytes = store.categories_path.read_bytes()
            for argv in (
                self.category_argv(store, "list"),
                self.category_argv(store, "set", "general", "通用"),
                self.category_argv(store, "remove", "general"),
                self.category_argv(store, "remove", "missing-cat"),
            ):
                code, out = self.run_main(argv)
                self.assertEqual(code, expected_code, (content, argv, out))
                payload = json.loads(out)
                self.assertEqual(payload["schema_version"], 1)
                self.assertEqual(payload["status"], expected_status)
                self.assertIn("knowledgedock doctor", payload["error"])
                self.assertEqual(self.tree(store), before_tree, (content, argv))
                self.assertEqual(store.categories_path.read_bytes(), before_bytes)
                self.assertEqual(self.undo_entry_files(store), [])

    def test_human_mode_output_exposes_category_payload_keys(self):
        store = self.make_store()
        code, out = self.run_main(
            [
                "category",
                "set",
                "retrieval-and-algorithms",
                "信息检索与图算法",
                "--store-dir",
                str(store.root),
            ]
        )
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("knowledgedock: OK"))
        self.assertIn("  action: set", lines)
        self.assertIn("  category: retrieval-and-algorithms", lines)
        self.assertIn("  label: 信息检索与图算法", lines)
        self.assertIn("  relpath: categories.json", lines)
        self.assertTrue(any(line.strip().startswith("undo_entry_id:") for line in lines))
        self.assertIn("  undo_state: committed", lines)

        code, out = self.run_main(["category", "list", "--store-dir", str(store.root)])
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertIn("  action: list", lines)
        self.assertIn("  categories: 12", lines)
        self.assertTrue(
            any(
                "retrieval-and-algorithms" in line and "信息检索与图算法" in line
                for line in lines
            ),
            out,
        )

        code, out = self.run_main(
            [
                "category",
                "remove",
                "retrieval-and-algorithms",
                "--store-dir",
                str(store.root),
            ]
        )
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertIn("  action: remove", lines)
        self.assertIn("  category: retrieval-and-algorithms", lines)
        self.assertIn("  relpath: categories.json", lines)
        self.assertFalse(any(line.strip().startswith("label:") for line in lines))

    def test_external_replacement_after_category_snapshot_is_stale_base(self):
        """锁内快照读取 A 后、应用前外部替换为 B（合法 / 损坏 / 高版本）：
        base SHA 绑定 A，SHA_PLAN 守卫见 live=SHA(B) != expected SHA(A) → exit 4
        STALE_BASE，0 写入，B 字节原样保留（绝不静默覆写 B，也不误报 7/6）。"""
        replacements = (
            ("valid-b", kd.kd_render_categories_text({"llm-engineering": "外部覆盖"})),
            ("corrupt-b", "{broken external write"),
            (
                "high-version-b",
                '{"schema_version": 2, "labels": {"general": "覆盖"}}',
            ),
        )
        for case_name, replacement in replacements:
            with self.subTest(case=case_name):
                store = self.make_store(name=f"store-race-{case_name}")
                self.run_json(
                    self.category_argv(store, "set", "general", "通用")
                )
                undo_before = self.undo_entry_files(store)
                original = kd.kd_read_categories_snapshot
                state = {"fired": False, "tree_after_b": None}

                def racing_snapshot(store_arg):
                    snapshot = original(store_arg)  # 读到 A（解析成功）
                    if not state["fired"]:
                        state["fired"] = True
                        store_arg.categories_path.write_text(
                            replacement, encoding="utf-8"
                        )
                        state["tree_after_b"] = self.tree(store_arg)
                    return snapshot  # 返回 A 的快照（A 的标签与 A 的 SHA）

                kd.kd_read_categories_snapshot = racing_snapshot
                try:
                    code, out = self.run_main(
                        self.category_argv(
                            store, "set", "concurrency", "并发编程"
                        )
                    )
                finally:
                    kd.kd_read_categories_snapshot = original
                self.assertTrue(state["fired"])
                self.assertEqual(code, 4, out)
                payload = json.loads(out)
                self.assertEqual(payload["schema_version"], 1)
                self.assertEqual(payload["status"], "STALE_BASE")
                self.assertIn("STALE_BASE", payload["error"])
                self.assertNotIn("knowledgedock doctor", payload["error"])
                self.assertEqual(
                    store.categories_path.read_text(encoding="utf-8"), replacement
                )
                self.assertEqual(self.tree(store), state["tree_after_b"])
                self.assertEqual(self.undo_entry_files(store), undo_before)


class TestDoctorAdvisoryAndLegacyMarkers(KdCliTestCase):
    """C4/AC8 + AC3-doctor：只读建议字段、损坏 categories.json 与 write 告警。"""

    def _advisory_store(self):
        store = self.make_store()
        self.write_doc(
            store,
            "alpha-1",
            k_uid="k-uid-alpha-1",
            category="alpha",
            legacy=["alpha-old"],
            body=(
                "> [!卡点] 有\n\n"
                "## 机制 [sec_id=S1 · role=mechanism]\n\n正文一。\n"
            ),
        )
        self.write_doc(
            store,
            "alpha-2",
            k_uid="k-uid-alpha-2",
            category="alpha",
            body=(
                "> [!卡点] 有\n\n"
                "## 陷阱 [role=pitfall]\n\n正文二。\n\n"
                "```markdown\n"
                "## 代码样例 [sec_id=S9 · role=mechanism]\n"
                "```\n"
            ),
        )
        self.write_doc(
            store,
            "alpha-3",
            k_uid="k-uid-alpha-3",
            category="alpha",
            body="正文三。\n",
        )
        self.write_doc(
            store, "beta-1", k_uid="k-uid-beta-1", category="beta", body="乙一。\n"
        )
        self.write_doc(
            store, "beta-2", k_uid="k-uid-beta-2", category="beta", body="乙二。\n"
        )
        self.write_doc(
            store,
            "gamma-1",
            k_uid="k-uid-gamma-1",
            category="gamma",
            legacy=["gamma-old"],
            body="丙一。\n",
        )
        self.write_doc(
            store, "gamma-2", k_uid="k-uid-gamma-2", category="gamma", body="丙二。\n"
        )
        self.write_doc(
            store, "gamma-3", k_uid="k-uid-gamma-3", category="gamma", body="丙三。\n"
        )
        self.write_book(
            store,
            "bk-alpha",
            entries=(("alpha-old", "", "", ""), ("alpha-2", "", "", "")),
        )
        self.write_book(
            store,
            "bk-gamma",
            entries=(
                ("gamma-old", "", "", ""),
                ("gamma-2", "", "", ""),
                ("gamma-3", "", "", ""),
            ),
        )
        return store

    def test_ac8_doctor_advisory_fields_and_clean_semantics(self):
        store = self._advisory_store()
        before = self.tree(store)
        doctor = self.cli_doctor(store)
        self.assertEqual(self.tree(store), before)
        markers = {
            item["slug"]: item for item in doctor["legacy_heading_markers"]
        }
        self.assertEqual(sorted(markers), ["alpha-1", "alpha-2"])
        self.assertEqual(markers["alpha-1"]["relpath"], "docs/alpha-1.md")
        self.assertEqual(len(markers["alpha-1"]["headings"]), 1)
        self.assertIn("sec_id=S1", markers["alpha-1"]["headings"][0])
        self.assertIn("role=mechanism", markers["alpha-1"]["headings"][0])
        self.assertEqual(
            markers["alpha-2"]["headings"], ["## 陷阱 [role=pitfall]"]
        )
        # 代码块内同名示例文本绝不进入报告
        self.assertNotIn(
            "S9", json.dumps(doctor["legacy_heading_markers"], ensure_ascii=False)
        )
        self.assertEqual(
            doctor["unbooked_clusters"],
            [
                {
                    "category": "alpha",
                    "total_docs": 3,
                    "unbooked_slugs": ["alpha-3"],
                }
            ],
        )
        for key in (
            "dangling_links",
            "orphan_captures",
            "degenerate_books",
            "oversized_docs",
            "invalid_files",
            "interrupted_ops",
            "sync_conflicts",
        ):
            self.assertEqual(doctor[key], [], key)
        # 只读建议字段非空不翻转既有 clean 判定
        self.assertTrue(doctor["clean"])
        # 人类输出白名单：两个新字段在非 --json 模式同样可见
        code, out = self.run_main(["doctor", "--store-dir", str(store.root)])
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertIn("  legacy_heading_markers: 2", lines)
        self.assertIn("  unbooked_clusters: 1", lines)

    def test_ac3_doctor_corrupt_categories_json_in_invalid_files(self):
        cases = (
            "{broken categories",
            json.dumps(
                {
                    "schema_version": 2,
                    "labels": {"general": "覆盖"},
                },
                ensure_ascii=False,
            ),
        )
        for index, content in enumerate(cases):
            store = self.make_store(name=f"store-cat-invalid-{index}")
            self.write_doc(
                store,
                "doc-ok",
                k_uid="k-uid-ok",
                body="> [!卡点] 有\n\n正文。\n",
            )
            store.categories_path.write_text(content, encoding="utf-8")
            before_bytes = store.categories_path.read_bytes()
            before_tree = self.tree(store)
            doctor = self.cli_doctor(store)
            self.assertEqual(self.tree(store), before_tree)
            self.assertEqual(store.categories_path.read_bytes(), before_bytes)
            invalid = {
                item["relpath"]: item for item in doctor["invalid_files"]
            }
            self.assertIn("categories.json", invalid, content)
            self.assertTrue(invalid["categories.json"]["reason"])
            self.assertFalse(doctor["clean"])

    def test_write_legacy_heading_markers_warning_non_blocking(self):
        store = self.make_store()
        body = (
            "> [!卡点] 注意\n\n"
            "## 机制 [sec_id=S1 · role=mechanism]\n\n"
            "短正文。\n\n"
            "```markdown\n"
            "## 示例 [sec_id=S9 · role=mechanism]\n"
            "```\n"
        )
        draft = self.write_draft(store, "legacy-doc", body, status="curated")
        payload = self.cli_write(store, "legacy-doc", draft, "--create")
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(
            [warning["code"] for warning in payload["warnings"]],
            [kd.KD_WARN_LEGACY_HEADING_MARKERS],
        )
        headings = payload["warnings"][0]["headings"]
        self.assertEqual(headings, ["## 机制 [sec_id=S1 · role=mechanism]"])
        self.assertNotIn("S9", " ".join(headings))
        self.assertTrue((store.docs_dir / "legacy-doc.md").is_file())
        self.assertEqual(
            payload["file_sha256"], self.doc_sha(store, "legacy-doc")
        )
        # 仅代码块内含旧标记不告警
        clean_body = (
            "> [!卡点] 注意\n\n"
            "## 普通标题\n\n"
            "短正文。\n\n"
            "```markdown\n"
            "## 代码内 [sec_id=S9 · role=mechanism]\n"
            "```\n"
        )
        clean_draft = self.write_draft(
            store, "clean-doc", clean_body, name="clean-doc-draft.md"
        )
        clean_payload = self.cli_write(
            store, "clean-doc", clean_draft, "--create"
        )
        self.assertEqual(clean_payload["warnings"], [])


if __name__ == "__main__":
    unittest.main()
