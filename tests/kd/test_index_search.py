"""KnowledgeDock L3 测试：派生 SQLite FTS5 索引、增量/冷重建同步、
`.dirty` 语义、非阻塞读同步策略（try_shared + 200ms try_exclusive 升级）、
CJK 1 字/多字/混合检索与 3,000 文档延迟、`index`/`search`/`shelf`/`read`
子命令、全局 `--store-dir`、退出码与 `knowledgedock doctor` 粗粒度 mtime 钩子。

每个测试隔离 HOME 与 cwd（临时目录）并清洗 KNOWLEDGEDOCK_DIR，收尾断言
真实 HOME 顶层条目无变更、且真实 HOME 未新建 .knowledgedock / .agents。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import knowledgedock as kd

_REAL_HOME = Path.home()
_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"


# ---- fixture builders ----


def make_doc_text(
    *,
    k_uid="k-uid-1",
    title="测试标题",
    category="python",
    tags=("alpha", "beta"),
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
        lines.append(
            "legacy_slugs: [" + ", ".join(f'"{slug}"' for slug in legacy) + "]"
        )
    lines.extend(["---", "", body])
    return "\n".join(lines)


def make_book_text(
    *,
    book_id="algo-book",
    title="算法书",
    category="algorithms",
    summary="一本测试书",
    updated_at="2026-12-21",
    entries=(("doc-one", "", "显示", ""),),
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
        "这是导言。",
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
    examples="示例段落",
    confusion="困惑点",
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


CAPTURE_ID_1 = "20261221-101500-ab12"
CAPTURE_ID_2 = "20261221-102000-cd34"


class KdTestCase(unittest.TestCase):
    """隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self.tmp_root = Path(tempfile.mkdtemp(prefix="knowledgedock-kd-idx-")).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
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
        self.assertEqual(
            (_REAL_HOME / ".knowledgedock").exists(), self._real_had_kd
        )
        self.assertEqual((_REAL_HOME / ".agents").exists(), self._real_had_agents)

    def run_main(self, argv):
        """进程内跑 kd.main；argparse SystemExit 归一为整数退出码。"""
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
        return payload

    def make_store(self, name=None):
        root = self.workspace_dir / (name or kd.KD_STORE_DIRNAME)
        store, _created = kd.initialize_store(root)
        return store

    def write_doc(self, store, slug, **kwargs):
        path = store.docs_dir / f"{slug}.md"
        path.write_text(make_doc_text(**kwargs), encoding="utf-8")
        return path

    def write_book(self, store, book_id="algo-book", **kwargs):
        path = store.books_dir / f"{book_id}.md"
        path.write_text(
            make_book_text(book_id=book_id, **kwargs), encoding="utf-8"
        )
        return path

    def write_capture(
        self, store, slug, capture_id=CAPTURE_ID_1, **kwargs
    ):
        slug_dir = store.captures_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        path = slug_dir / f"{capture_id}.md"
        path.write_text(
            make_capture_text(target_slug=slug, **kwargs), encoding="utf-8"
        )
        return path

    def cli_index(self, root, *extra):
        payload = self.run_json(
            ["index", "--store-dir", str(root), *extra, "--json"]
        )
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["schema_version"], 1)
        return payload

    def shelf_items(self, root, *extra):
        payload = self.run_json(
            ["shelf", "--store-dir", str(root), *extra, "--json"]
        )
        return payload

    # ---- 并发锁持有子进程（跨进程 flock） ----

    def hold_lock(self, root, mode):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import knowledgedock as kd; "
            "mode = sys.argv[2]; "
            "lock = kd.FileLock("
            "kd.Path(sys.argv[3]) / '.kd' / '.lock', shared=(mode == 'shared')); "
            "ok = lock.try_shared() if mode == 'shared' "
            "else lock.try_exclusive(timeout_ms=5000); "
            "assert ok, 'lock not acquired'; "
            "print('LOCKED', flush=True); "
            "sys.stdin.readline(); lock.release()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(_SCRIPTS_DIR), mode, str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        line = proc.stdout.readline().strip()
        if line != "LOCKED":
            stderr = proc.stderr.read() if proc.stderr else ""
            proc.kill()
            proc.wait(timeout=5)
            self.fail(f"锁持有子进程未就绪: {line!r} stderr={stderr!r}")
        self.addCleanup(self._kill_proc, proc)
        return proc

    @staticmethod
    def _close_pipes(proc) -> None:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def _kill_proc(self, proc) -> None:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._close_pipes(proc)

    def release_lock(self, proc):
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            stderr = ""
            if proc.stderr is not None and not proc.stderr.closed:
                stderr = proc.stderr.read()
            self._close_pipes(proc)
        self.assertEqual(proc.returncode, 0, stderr)

    # ---- 直接读取派生 DB（只读） ----

    def db_path(self, store):
        return store.root / kd.KD_STATE_DIRNAME / "knowledgedock.db"

    def db_query(self, root, sql, params=()):
        conn = sqlite3.connect(
            (Path(root) / kd.KD_STATE_DIRNAME / "knowledgedock.db").as_uri()
            + "?mode=ro",
            uri=True,
        )
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def db_snapshot(self, root):
        db_file = Path(root) / kd.KD_STATE_DIRNAME / "knowledgedock.db"
        conn = sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)
        try:
            out = {}
            for table, order in (
                ("docs", "slug"),
                ("books", "book_id"),
                ("captures", "slug, capture_id"),
            ):
                out[table] = conn.execute(
                    f"SELECT * FROM {table} ORDER BY {order}"
                ).fetchall()
            out["kd_fts"] = conn.execute(
                "SELECT kind, ref, category, text FROM kd_fts ORDER BY kind, ref"
            ).fetchall()
            out["meta"] = conn.execute(
                "SELECT key, value FROM meta ORDER BY key"
            ).fetchall()
            return out
        finally:
            conn.close()


class TestIncrementalSyncIndex(KdTestCase):
    def test_incremental_sync_add_update_remove_preserves_untouched(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            k_uid="k-a",
            title="Alpha 初始词",
            body="alpha 旧正文内容",
        )
        self.write_doc(
            store,
            "doc-b",
            k_uid="k-b",
            title="Beta 独有词",
            body="beta 正文",
        )
        self.write_doc(
            store,
            "doc-c",
            k_uid="k-c",
            title="Gamma 稳定词",
            body="gamma 正文",
        )
        self.write_book(
            store,
            "book-one",
            title="算法书",
            entries=(("doc-a", "", "A", "gloss"), ("doc-b", "", "", "")),
        )
        self.write_capture(store, "doc-b", target_k_uid="k-b", core="捕获内容")

        first = self.cli_index(store.root)
        self.assertEqual(first["mode"], "rebuild")
        self.assertEqual(first["docs"]["added"], 3)
        self.assertEqual(first["books"]["added"], 1)
        self.assertEqual(first["captures"]["added"], 1)
        self.assertFalse(store.dirty_path.exists())

        # 用列名定位，避免依赖列序
        before_c_row = self.db_query(
            store.root, "SELECT * FROM docs WHERE slug = ?", ("doc-c",)
        )[0]

        # 修改 a（新标题/新正文）、删除 b、新增 d；同时改 capture 目标目录
        self.write_doc(
            store,
            "doc-a",
            k_uid="k-a",
            title="Alpha 更新后新词",
            body="alpha 新正文 rewritten content",
        )
        (store.docs_dir / "doc-b.md").unlink()
        self.write_doc(
            store,
            "doc-d",
            k_uid="k-d",
            title="Delta 新增词",
            body="delta 正文",
        )
        # 删除 b 的 capture 目录（触发 capture-dir change）
        shutil.rmtree(store.captures_dir / "doc-b")

        second = self.cli_index(store.root)
        self.assertEqual(second["mode"], "incremental")
        self.assertEqual(second["docs"]["added"], 1)
        self.assertEqual(second["docs"]["updated"], 1)
        self.assertEqual(second["docs"]["removed"], 1)
        self.assertEqual(second["books"]["updated"], 0)
        self.assertEqual(second["books"]["added"], 0)
        self.assertEqual(second["captures"]["removed"], 1)

        after_c_row = self.db_query(
            store.root, "SELECT * FROM docs WHERE slug = ?", ("doc-c",)
        )[0]
        self.assertEqual(after_c_row, before_c_row)

        after_a = self.db_query(
            store.root, "SELECT * FROM docs WHERE slug = ?", ("doc-a",)
        )[0]
        self.assertEqual(after_a["title"], "Alpha 更新后新词")
        self.assertNotEqual(after_a["sha256"], before_c_row["sha256"])
        self.assertEqual(
            self.db_query(
                store.root, "SELECT * FROM docs WHERE slug = ?", ("doc-b",)
            ),
            [],
        )
        self.assertEqual(
            len(
                self.db_query(
                    store.root,
                    "SELECT * FROM docs WHERE slug = ?",
                    ("doc-d",),
                )
            ),
            1,
        )

        # FTS 反映新旧更替
        old_hit = self.run_json(
            ["search", "独有词", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(old_hit["results"], [])
        new_hit = self.run_json(
            ["search", "新增词", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "doc-d", [card["slug"] for card in new_hit["results"]]
        )
        a_hit = self.run_json(
            ["search", "rewritten", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(
            [card["slug"] for card in a_hit["results"]], ["doc-a"]
        )

    def test_incremental_sync_handles_file_turning_invalid(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="有效文档")
        self.cli_index(store.root)
        (store.docs_dir / "doc-one.md").write_text(
            "---\nnot a key line\n---\n\nx\n", encoding="utf-8"
        )
        result = self.cli_index(store.root)
        self.assertEqual(result["mode"], "incremental")
        self.assertEqual(result["docs"]["removed"], 1)
        self.assertEqual(result["docs"]["skipped_invalid"], 1)
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM docs"), []
        )

    def test_rebuild_equals_incremental_state(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="Alpha 知识")
        self.write_doc(store, "doc-b", title="Beta 图谱")
        self.write_doc(store, "doc-c", title="Gamma 系统")
        self.write_book(
            store,
            "book-one",
            entries=(("doc-a", "核心", "A", "gloss"), ("doc-b", "", "", "")),
        )
        self.write_capture(store, "doc-b", core="捕获要点")
        self.cli_index(store.root)

        # 演化: 改 a、加 d、删 c
        self.write_doc(
            store, "doc-a", title="Alpha 演化", body="演化后的正文"
        )
        self.write_doc(store, "doc-d", k_uid="k-d", title="Delta 新增")
        (store.docs_dir / "doc-c.md").unlink()
        self.cli_index(store.root)
        incremental_snapshot = self.db_snapshot(store.root)

        rebuilt = self.cli_index(store.root, "--rebuild")
        self.assertEqual(rebuilt["mode"], "rebuild")
        self.assertEqual(rebuilt["docs"]["added"], 3)
        rebuild_snapshot = self.db_snapshot(store.root)
        self.assertEqual(incremental_snapshot, rebuild_snapshot)

    def test_capture_dir_change_updates_pending_and_effective_status(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="待整理", status="curated")
        self.cli_index(store.root)
        item = self.shelf_items(store.root)["items"][0]
        self.assertEqual(item["status"], "curated")
        self.assertEqual(item["pending_captures"], 0)

        self.write_capture(store, "doc-one", core="新捕获")
        result = self.cli_index(store.root)
        self.assertEqual(result["captures"]["added"], 1)
        self.assertEqual(result["docs"]["pending_updated"], 1)
        item = self.shelf_items(store.root)["items"][0]
        self.assertEqual(item["status"], "raw")
        self.assertEqual(item["pending_captures"], 1)

        shutil.rmtree(store.captures_dir / "doc-one")
        result = self.cli_index(store.root)
        self.assertEqual(result["captures"]["removed"], 1)
        self.assertEqual(result["docs"]["pending_updated"], 1)
        item = self.shelf_items(store.root)["items"][0]
        self.assertEqual(item["status"], "curated")
        self.assertEqual(item["pending_captures"], 0)

    def test_corrupt_db_file_is_replaced_on_index(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="损坏恢复")
        self.db_path(store).write_bytes(b"this is not a sqlite database")
        result = self.cli_index(store.root)
        self.assertEqual(result["mode"], "rebuild")
        self.assertEqual(
            len(self.db_query(store.root, "SELECT * FROM docs")), 1
        )


class TestDirtyMarkerSemantics(KdTestCase):
    def test_dirty_written_on_external_edit_cleared_by_index(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-one", title="原始标题")
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())

        doc_path.write_text(
            make_doc_text(k_uid="k-uid-1", title="外部编辑新标题"),
            encoding="utf-8",
        )
        self.assertFalse(store.dirty_path.exists())

        # read 触发读同步（检出漂移 → 写 .dirty 并升级同步 SQLite）
        read_payload = self.run_json(
            ["read", "doc-one", "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse(read_payload["index_sync_deferred"])
        self.assertTrue(store.dirty_path.exists())
        row = self.db_query(
            store.root, "SELECT * FROM docs WHERE slug = ?", ("doc-one",)
        )[0]
        self.assertEqual(row["title"], "外部编辑新标题")

        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())

    def test_search_detects_external_edit_and_syncs(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-one", title="旧标题", body="旧内容")
        self.cli_index(store.root)
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-1",
                title="新标题外部词",
                body="完全改写的新正文 unique-token-xyz",
            ),
            encoding="utf-8",
        )
        payload = self.run_json(
            ["search", "unique-token-xyz", "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse(payload["index_sync_deferred"])
        self.assertEqual(
            [card["slug"] for card in payload["results"]], ["doc-one"]
        )
        self.assertTrue(store.dirty_path.exists())
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())

    def test_capture_dir_change_marks_dirty_and_clears_by_index(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="捕获目录变化")
        self.cli_index(store.root)
        self.write_capture(store, "doc-one", core="追加捕获")
        shelf = self.shelf_items(store.root)
        self.assertFalse(shelf["index_sync_deferred"])
        self.assertEqual(shelf["items"][0]["status"], "raw")
        self.assertEqual(shelf["items"][0]["pending_captures"], 1)
        self.assertTrue(store.dirty_path.exists())
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())


class TestReadSyncConcurrency(KdTestCase):
    def test_exclusive_writer_falls_back_immediately_to_snapshot(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-one", title="快照旧词")
        self.write_book(
            store,
            "book-one",
            entries=(("doc-one", "", "A", ""),),
        )
        self.cli_index(store.root)
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-1",
                title="写者锁定新词",
                body="写者锁定后的正文",
            ),
            encoding="utf-8",
        )
        holder = self.hold_lock(store.root, "exclusive")
        try:
            started = time.perf_counter()
            search = self.run_json(
                ["search", "写者锁定新词", "--store-dir", str(store.root), "--json"]
            )
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 1.0)
            self.assertTrue(search["index_sync_deferred"])
            self.assertEqual(search["results"], [])

            started = time.perf_counter()
            read_payload = self.run_json(
                ["read", "doc-one", "--store-dir", str(store.root), "--json"]
            )
            self.assertLess(time.perf_counter() - started, 1.0)
            self.assertTrue(read_payload["index_sync_deferred"])
            # Markdown SSOT：读路径仍立刻看到磁盘新正文
            self.assertEqual(read_payload["body"], "写者锁定后的正文")
            self.assertEqual(len(read_payload["book_neighbors"]), 1)

            started = time.perf_counter()
            shelf = self.run_json(
                ["shelf", "--store-dir", str(store.root), "--json"]
            )
            self.assertLess(time.perf_counter() - started, 1.0)
            self.assertTrue(shelf["index_sync_deferred"])
            # 上次提交的 SQLite 快照（旧标题）
            self.assertEqual(shelf["items"][0]["title"], "快照旧词")
        finally:
            self.release_lock(holder)
        # 写者释放后，下一次读同步检出漂移并升级同步
        search = self.run_json(
            ["search", "写者锁定新词", "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse(search["index_sync_deferred"])
        self.assertEqual(
            [card["slug"] for card in search["results"]], ["doc-one"]
        )
        self.assertTrue(store.dirty_path.exists())

    def test_contended_upgrade_200ms_falls_back_deferred(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-one", title="旧快照")
        self.cli_index(store.root)
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-1",
                title="争用新词",
                body="争用升级路径正文 contended-upgrade",
            ),
            encoding="utf-8",
        )
        # 另一读者持共享锁：本进程 try_shared 成功并检出漂移，但释放后
        # try_exclusive(timeout_ms=200) 因共享锁争用而超时回落。
        holder = self.hold_lock(store.root, "shared")
        try:
            started = time.perf_counter()
            search = self.run_json(
                ["search", "contended-upgrade", "--store-dir", str(store.root), "--json"]
            )
            elapsed = time.perf_counter() - started
            self.assertGreaterEqual(elapsed, 0.15)
            self.assertLess(elapsed, 1.0)
            self.assertTrue(search["index_sync_deferred"])
            self.assertEqual(search["results"], [])
            self.assertTrue(store.dirty_path.exists())
        finally:
            self.release_lock(holder)
        search = self.run_json(
            ["search", "contended-upgrade", "--store-dir", str(store.root), "--json"]
        )
        self.assertFalse(search["index_sync_deferred"])
        self.assertEqual(
            [card["slug"] for card in search["results"]], ["doc-one"]
        )
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())

    def test_read_transaction_pins_single_snapshot_across_card_load(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="旧标题", body="oldtoken")
        self.cli_index(store.root)
        db_file = self.db_path(store)
        original_card = kd._kd_card_for_key
        committed = {"done": False}

        def card_with_concurrent_commit(conn, kind, ref):
            if not committed["done"]:
                committed["done"] = True
                writer = sqlite3.connect(
                    str(db_file), timeout=5.0, isolation_level=None
                )
                try:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "UPDATE docs SET title = ?, sha256 = ? WHERE slug = ?",
                        ("新标题", "f" * 64, "doc-one"),
                    )
                    writer.execute(
                        "DELETE FROM kd_fts WHERE kind = 'doc' AND ref = ?",
                        ("doc-one",),
                    )
                    writer.execute(
                        "INSERT INTO kd_fts (kind, ref, category, text)"
                        " VALUES (?, ?, ?, ?)",
                        ("doc", "doc-one", "python", "newtoken"),
                    )
                    writer.execute("COMMIT")
                finally:
                    writer.close()
            return original_card(conn, kind, ref)

        kd._kd_card_for_key = card_with_concurrent_commit
        try:
            payload = self.run_json(
                ["search", "oldtoken", "--store-dir", str(store.root), "--json"]
            )
        finally:
            kd._kd_card_for_key = original_card
        self.assertTrue(committed["done"])
        self.assertEqual(len(payload["results"]), 1)
        card = payload["results"][0]
        self.assertEqual(card["slug"], "doc-one")
        # 同一 WAL 快照：旧 FTS 命中必须配旧 docs 行，绝不混入新标题
        self.assertEqual(card["title"], "旧标题")
        self.assertFalse(payload["index_sync_deferred"])
        # 新连接看到新提交状态
        new_payload = self.run_json(
            ["search", "newtoken", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "doc-one", [card["slug"] for card in new_payload["results"]]
        )
        row = self.db_query(
            store.root, "SELECT title FROM docs WHERE slug = ?", ("doc-one",)
        )[0]
        self.assertEqual(row["title"], "新标题")

    def test_search_multi_term_matches_one_snapshot(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-one", title="快照多词", body="alpha beta oldtoken"
        )
        self.cli_index(store.root)
        db_file = self.db_path(store)
        original_card = kd._kd_card_for_key
        committed = {"done": False}

        def card_with_concurrent_commit(conn, kind, ref):
            if not committed["done"]:
                committed["done"] = True
                writer = sqlite3.connect(
                    str(db_file), timeout=5.0, isolation_level=None
                )
                try:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute(
                        "DELETE FROM kd_fts WHERE kind = 'doc' AND ref = ?",
                        ("doc-one",),
                    )
                    writer.execute(
                        "INSERT INTO kd_fts (kind, ref, category, text)"
                        " VALUES (?, ?, ?, ?)",
                        ("doc", "doc-one", "python", "gamma delta"),
                    )
                    writer.execute(
                        "UPDATE docs SET title = ? WHERE slug = ?",
                        ("新标题", "doc-one"),
                    )
                    writer.execute("COMMIT")
                finally:
                    writer.close()
            return original_card(conn, kind, ref)

        kd._kd_card_for_key = card_with_concurrent_commit
        try:
            payload = self.run_json(
                ["search", "alpha", "beta", "--store-dir", str(store.root), "--json"]
            )
        finally:
            kd._kd_card_for_key = original_card
        self.assertTrue(committed["done"])
        self.assertEqual(
            [card["slug"] for card in payload["results"]], ["doc-one"]
        )
        self.assertEqual(payload["results"][0]["title"], "快照多词")
        self.assertEqual(payload["results"][0]["matched_terms"], 2)


class TestCjkSearchRecallAndTiers(KdTestCase):
    def _build_small(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-rich",
            k_uid="k-rich",
            title="知识管理系统设计",
            category="python",
            tags=("算法", "图谱"),
            summary="系统学习笔记",
            body="正文提到量子纠缠与 Python 实现。",
        )
        self.write_doc(
            store,
            "doc-body-only",
            k_uid="k-body",
            title="普通标题",
            category="misc",
            tags=("其他",),
            summary="简短",
            body="这里有孤立词特辛在正文中。",
        )
        self.write_doc(
            store,
            "doc-python",
            k_uid="k-py",
            title="Python 入门",
            category="python",
            tags=("python",),
            summary="基础内容",
            body="英文内容。",
        )
        self.write_doc(
            store,
            "doc-cjk-en",
            k_uid="k-mix",
            title="Python 知识图谱",
            category="python",
            tags=("python", "知识"),
            summary="混合查询示例",
            body="混合示例正文。",
        )
        self.write_book(
            store,
            "book-one",
            title="算法书",
            category="algorithms",
            summary="含知识图谱章节",
            entries=(("doc-rich", "核心", "富文档", "gloss"), ("doc-python", "", "", "")),
        )
        self.write_capture(
            store,
            "doc-rich",
            target_k_uid="k-rich",
            source_hint="聊天摘要",
            core="知识管理补充要点",
            examples="示例",
            confusion="困惑",
        )
        self.cli_index(store.root)
        return store

    def test_one_char_cjk_matches_title_and_tag_unigrams(self):
        store = self._build_small()
        # 1 字 CJK（位于 >=3 字标题/标签词内部）
        payload = self.run_json(
            ["search", "识", "--store-dir", str(store.root), "--json"]
        )
        doc_slugs = [
            card["slug"] for card in payload["results"] if card["kind"] == "doc"
        ]
        self.assertIn("doc-rich", doc_slugs)
        self.assertIn("doc-cjk-en", doc_slugs)
        # 标签内单字（算法→算）
        payload = self.run_json(
            ["search", "算", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "doc-rich",
            [card["slug"] for card in payload["results"] if card["kind"] == "doc"],
        )

    def test_one_char_only_in_body_is_not_indexed_as_unigram(self):
        store = self._build_small()
        payload = self.run_json(
            ["search", "辛", "--store-dir", str(store.root), "--json"]
        )
        self.assertNotIn(
            "doc-body-only",
            [card["slug"] for card in payload["results"]],
        )

    def test_two_char_cjk_bigram_covers_body(self):
        store = self._build_small()
        payload = self.run_json(
            ["search", "纠缠", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "doc-rich",
            [card["slug"] for card in payload["results"] if card["kind"] == "doc"],
        )
        payload = self.run_json(
            ["search", "特辛", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(
            [card["slug"] for card in payload["results"]],
            ["doc-body-only"],
        )

    def test_multi_term_mixed_cjk_english_and_tiers(self):
        store = self._build_small()
        # 3 个词元: python / 算法 / 图谱
        all_payload = self.run_json(
            [
                "search",
                "python",
                "算法",
                "图谱",
                "--tier",
                "all",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        all_slugs = [card["slug"] for card in all_payload["results"]]
        self.assertIn("doc-rich", all_slugs)
        self.assertNotIn("doc-python", all_slugs)
        self.assertNotIn("doc-cjk-en", all_slugs)
        self.assertTrue(
            all(card["tier"] == "all" for card in all_payload["results"])
        )
        self.assertTrue(
            all(card["matched_terms"] == 3 for card in all_payload["results"])
        )

        partial_payload = self.run_json(
            [
                "search",
                "python",
                "算法",
                "图谱",
                "--tier",
                "partial",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        partial_slugs = [card["slug"] for card in partial_payload["results"]]
        self.assertIn("doc-cjk-en", partial_slugs)
        self.assertNotIn("doc-python", partial_slugs)

        any_payload = self.run_json(
            [
                "search",
                "python",
                "算法",
                "图谱",
                "--tier",
                "any",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertIn(
            "doc-python", [card["slug"] for card in any_payload["results"]]
        )
        by_kind = {}
        for card in any_payload["results"]:
            by_kind.setdefault(card["kind"], []).append(card)
        self.assertIn("doc", by_kind)
        required = {
            "slug",
            "title",
            "category",
            "updated_at",
            "valid_for",
            "status",
            "pending_captures",
            "score",
        }
        for card in any_payload["results"]:
            self.assertTrue(required.issubset(card.keys()), card)

    def test_search_contract_and_category_filter(self):
        store = self._build_small()
        payload = self.run_json(
            [
                "search",
                "知识",
                "--category",
                "python",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["epistemic_role"], "reference_only")
        self.assertFalse(payload["index_sync_deferred"])
        self.assertLessEqual(len(payload["results"]), 5)
        for card in payload["results"]:
            self.assertEqual(card["category"], "python")
            for key in (
                "slug",
                "title",
                "category",
                "updated_at",
                "valid_for",
                "status",
                "pending_captures",
                "score",
            ):
                self.assertIn(key, card)
        # 书籍与 captures 均被索引覆盖
        book_payload = self.run_json(
            ["search", "算法书", "--store-dir", str(store.root), "--json"]
        )
        books = [
            card for card in book_payload["results"] if card["kind"] == "book"
        ]
        self.assertTrue(books)
        self.assertEqual(books[0]["slug"], "book-one")
        capture_payload = self.run_json(
            ["search", "补充要点", "--store-dir", str(store.root), "--json"]
        )
        captures = [
            card
            for card in capture_payload["results"]
            if card["kind"] == "capture"
        ]
        self.assertTrue(captures)
        self.assertEqual(captures[0]["capture_id"], CAPTURE_ID_1)
        self.assertEqual(captures[0]["slug"], "doc-rich")

    def test_search_top_five_bound(self):
        store = self.make_store()
        for index in range(7):
            self.write_doc(
                store,
                f"doc-{index}",
                k_uid=f"k-{index}",
                title=f"批量关键词文档 {index}",
                body="共同检索词 batch-keyword",
            )
        self.cli_index(store.root)
        payload = self.run_json(
            ["search", "batch-keyword", "--store-dir", str(store.root), "--json"]
        )
        self.assertLessEqual(len(payload["results"]), 5)
        self.assertEqual(len(payload["results"]), 5)

    def test_capture_source_hint_has_no_cjk_unigrams(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-one", title="普通文档", summary="简短", body="正文。"
        )
        self.write_capture(
            store,
            "doc-one",
            CAPTURE_ID_1,
            source_hint="聊天记录",
            core="核心",
        )
        self.write_capture(
            store,
            "doc-one",
            CAPTURE_ID_2,
            source_hint="闲聊",
            core="另一核心",
        )
        self.cli_index(store.root)

        def capture_ids(keyword):
            payload = self.run_json(
                ["search", keyword, "--store-dir", str(store.root), "--json"]
            )
            return [
                card["capture_id"]
                for card in payload["results"]
                if card["kind"] == "capture"
            ]

        # 1 字位于 >=3 字 source_hint run 内部：capture 无 CJK 一元补强 → 不命中
        self.assertEqual(capture_ids("聊"), [])
        # 2 字 bigram 正常命中
        self.assertIn(CAPTURE_ID_1, capture_ids("聊天"))
        self.assertEqual(capture_ids("天记"), [CAPTURE_ID_1])
        # len<=2 整词仍由共享分词保留
        self.assertIn(CAPTURE_ID_2, capture_ids("闲聊"))
        self.assertEqual(capture_ids("闲"), [])


class TestReadAndShelf(KdTestCase):
    def test_read_renders_from_markdown_with_captures_and_neighbors(self):
        store = self.make_store()
        body = (
            "## 第一节\n\n"
            "第一节内容。\n\n"
            "## 第二节\n\n"
            "```python\n"
            "## 假标题\n"
            "print(1)\n"
            "```\n\n"
            "第二节内容 unique-read-body。\n"
        )
        doc_path = self.write_doc(
            store,
            "doc-one",
            k_uid="k-uid-1",
            title="读取测试",
            tags=("alpha",),
            body=body,
            status="curated",
        )
        self.write_book(
            store,
            "book-one",
            title="阅读书",
            entries=(("doc-one", "第二节", "第一章", "入门"),),
        )
        self.write_capture(
            store,
            "doc-one",
            target_k_uid="k-uid-1",
            core="待消费核心",
        )
        self.cli_index(store.root)

        payload = self.run_json(
            ["read", "doc-one", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["slug"], "doc-one")
        self.assertEqual(payload["title"], "读取测试")
        self.assertEqual(payload["doc_status"], "curated")
        self.assertEqual(payload["effective_status"], "raw")
        self.assertEqual(payload["pending_captures"], 1)
        self.assertEqual(
            payload["file_sha256"], kd.file_sha256(doc_path)
        )
        self.assertIn("unique-read-body", payload["body"])
        self.assertNotIn("captures", payload)
        self.assertEqual(len(payload["book_neighbors"]), 1)
        neighbor = payload["book_neighbors"][0]
        self.assertEqual(neighbor["book_id"], "book-one")
        self.assertEqual(neighbor["target_slug"], "doc-one")

        with_caps = self.run_json(
            [
                "read",
                "doc-one",
                "--with-captures",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(len(with_caps["captures"]), 1)
        self.assertEqual(with_caps["captures"][0]["capture_id"], CAPTURE_ID_1)
        self.assertEqual(with_caps["captures"][0]["core"], "待消费核心")

        section = self.run_json(
            [
                "read",
                "doc-one",
                "--section",
                "第二节",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertIn("## 第二节", section["body"])
        self.assertIn("## 假标题", section["body"])
        self.assertIn("unique-read-body", section["body"])
        self.assertNotIn("第一节内容", section["body"])
        self.assertEqual(section["section"], "第二节")

        code, out = self.run_main(
            [
                "read",
                "doc-one",
                "--section",
                "不存在的小节",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(code, 5, out)
        self.assertEqual(json.loads(out)["status"], "NOT_FOUND")

    def test_read_index_and_shelf_filters(self):
        store = self.make_store()
        self.write_doc(
            store, "curated-doc", title="精选文档", category="python", status="curated"
        )
        self.write_doc(
            store, "raw-doc", title="原始文档", category="python", status="raw"
        )
        self.write_doc(
            store,
            "cap-doc",
            title="带捕获精选",
            category="algorithms",
            status="curated",
        )
        self.write_capture(store, "cap-doc", core="捕获")
        self.write_book(
            store,
            "book-one",
            title="算法书",
            category="algorithms",
            entries=(("cap-doc", "", "", ""),),
        )
        self.cli_index(store.root)

        shelf = self.shelf_items(store.root)
        self.assertEqual(shelf["schema_version"], 1)
        self.assertEqual(shelf["total"], 3)
        by_slug = {item["slug"]: item for item in shelf["items"]}
        self.assertEqual(by_slug["curated-doc"]["status"], "curated")
        self.assertEqual(by_slug["raw-doc"]["status"], "raw")
        self.assertEqual(by_slug["cap-doc"]["status"], "raw")
        self.assertEqual(by_slug["cap-doc"]["pending_captures"], 1)
        self.assertEqual(len(shelf["books"]), 1)

        raw_only = self.shelf_items(store.root, "--status", "raw")
        self.assertEqual(
            sorted(item["slug"] for item in raw_only["items"]),
            ["cap-doc", "raw-doc"],
        )
        curated_only = self.shelf_items(store.root, "--status", "curated")
        self.assertEqual(
            [item["slug"] for item in curated_only["items"]], ["curated-doc"]
        )
        cat_only = self.shelf_items(store.root, "--category", "algorithms")
        self.assertEqual(
            [item["slug"] for item in cat_only["items"]], ["cap-doc"]
        )
        self.assertEqual(
            [book["book_id"] for book in cat_only["books"]], ["book-one"]
        )

        index_payload = self.run_json(
            ["read", "index", "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue(index_payload["is_index"])
        self.assertEqual(index_payload["slug"], "index")
        self.assertEqual(index_payload["total"], 3)

    def test_shelf_cold_scans_when_db_absent_and_lock_held(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="冷扫描文档", status="curated")
        # 从未 index（DB 为空占位）；持排他锁使读同步无法升级
        holder = self.hold_lock(store.root, "exclusive")
        try:
            started = time.perf_counter()
            payload = self.run_json(
                ["shelf", "--store-dir", str(store.root), "--json"]
            )
            self.assertLess(time.perf_counter() - started, 1.0)
        finally:
            self.release_lock(holder)
        self.assertTrue(payload["index_sync_deferred"])
        self.assertEqual(
            [item["slug"] for item in payload["items"]], ["doc-one"]
        )
        self.assertEqual(payload["items"][0]["status"], "curated")


class TestInvalidSourcesDoNotCauseDrift(KdTestCase):
    def _run_read_without_sync(self, store, *read_args):
        original_sync = kd._kd_sync_locked
        sync_calls = []

        def guard_sync(store_arg, rebuild=False):
            sync_calls.append(rebuild)
            raise AssertionError("读路径不应触发同步")

        kd._kd_sync_locked = guard_sync
        try:
            read_payload = self.run_json(
                ["read", *read_args, "--store-dir", str(store.root), "--json"]
            )
            shelf_payload = self.run_json(
                ["shelf", "--store-dir", str(store.root), "--json"]
            )
        finally:
            kd._kd_sync_locked = original_sync
        self.assertEqual(sync_calls, [])
        self.assertFalse(read_payload["index_sync_deferred"])
        self.assertFalse(shelf_payload["index_sync_deferred"])
        self.assertFalse(store.dirty_path.exists())
        return read_payload, shelf_payload

    @staticmethod
    def _break_key(text, key):
        """把首个已知 frontmatter 键替换为同字节长度的非法行（不改文件尺寸）。"""
        replacement = "!" * len(key)
        return text.replace(key, replacement, 1)

    def _repair_same_stat(self, path, valid_text, original_stat):
        path.write_text(valid_text, encoding="utf-8")
        os.utime(
            path,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )
        repaired_stat = path.stat()
        self.assertEqual(repaired_stat.st_size, original_stat.st_size)
        self.assertEqual(
            repaired_stat.st_mtime_ns, original_stat.st_mtime_ns
        )

    def test_same_stat_repaired_doc_indexed_by_ordinary_index(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        valid_text = make_doc_text(
            k_uid="k-bad", title="修复文档", body="正文内容"
        )
        bad_path = store.docs_dir / "doc-bad.md"
        bad_path.write_text(
            self._break_key(valid_text, "k_uid:"), encoding="utf-8"
        )
        self.cli_index(store.root)
        original_stat = bad_path.stat()
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM docs WHERE slug = 'doc-bad'"),
            [],
        )
        self._repair_same_stat(bad_path, valid_text, original_stat)

        repaired = self.cli_index(store.root)
        self.assertEqual(repaired["mode"], "incremental")
        self.assertEqual(repaired["docs"]["added"], 1)
        self.assertEqual(
            self.db_query(
                store.root,
                "SELECT * FROM invalid_sources"
                " WHERE kind = 'doc' AND key = 'doc-bad'",
            ),
            [],
        )
        self.assertEqual(
            len(
                self.db_query(
                    store.root,
                    "SELECT * FROM docs WHERE slug = 'doc-bad'",
                )
            ),
            1,
        )
        search = self.run_json(
            ["search", "修复文档", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "doc-bad", [card["slug"] for card in search["results"]]
        )
        self.assertFalse(store.dirty_path.exists())
        self._run_read_without_sync(store, "doc-bad")

    def test_same_stat_repaired_book_indexed_by_ordinary_index(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        valid_text = make_book_text(
            book_id="book-bad",
            title="修复书",
            entries=(("doc-good", "", "显示", ""),),
        )
        bad_path = store.books_dir / "book-bad.md"
        bad_path.write_text(
            self._break_key(valid_text, "book_id:"), encoding="utf-8"
        )
        self.cli_index(store.root)
        original_stat = bad_path.stat()
        self.assertEqual(self.db_query(store.root, "SELECT * FROM books"), [])
        self._repair_same_stat(bad_path, valid_text, original_stat)

        repaired = self.cli_index(store.root)
        self.assertEqual(repaired["mode"], "incremental")
        self.assertEqual(repaired["books"]["added"], 1)
        self.assertEqual(
            self.db_query(
                store.root,
                "SELECT * FROM invalid_sources"
                " WHERE kind = 'book' AND key = 'book-bad'",
            ),
            [],
        )
        search = self.run_json(
            ["search", "修复书", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            "book-bad", [card["slug"] for card in search["results"]]
        )
        self.assertFalse(store.dirty_path.exists())
        _, shelf = self._run_read_without_sync(store, "doc-good")
        self.assertEqual(
            [book["book_id"] for book in shelf["books"]], ["book-bad"]
        )

    def test_same_stat_repaired_capture_indexed_by_ordinary_index(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        valid_text = make_capture_text(
            target_slug="doc-good",
            source_hint="聊天",
            core="修复捕获",
        )
        cap_dir = store.captures_dir / "doc-good"
        cap_dir.mkdir(parents=True)
        bad_path = cap_dir / f"{CAPTURE_ID_1}.md"
        bad_path.write_text(
            self._break_key(valid_text, "captured_at:"), encoding="utf-8"
        )
        self.cli_index(store.root)
        original_stat = bad_path.stat()
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM captures"), []
        )
        self._repair_same_stat(bad_path, valid_text, original_stat)

        repaired = self.cli_index(store.root)
        self.assertEqual(repaired["mode"], "incremental")
        self.assertEqual(repaired["captures"]["added"], 1)
        self.assertEqual(
            self.db_query(
                store.root,
                "SELECT * FROM invalid_sources"
                " WHERE kind = 'capture' AND key = ?",
                (f"doc-good/{CAPTURE_ID_1}",),
            ),
            [],
        )
        search = self.run_json(
            ["search", "修复捕获", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn(
            CAPTURE_ID_1,
            [
                card["capture_id"]
                for card in search["results"]
                if card["kind"] == "capture"
            ],
        )
        self.assertFalse(store.dirty_path.exists())
        read_payload, _ = self._run_read_without_sync(
            store, "doc-good", "--with-captures"
        )
        self.assertEqual(
            [cap["capture_id"] for cap in read_payload["captures"]],
            [CAPTURE_ID_1],
        )

    def test_invalid_doc_is_recorded_and_does_not_cause_drift(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        bad_path = store.docs_dir / "doc-bad.md"
        bad_path.write_text(
            "---\nnot a key line\n---\n\nbroken\n", encoding="utf-8"
        )
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM docs WHERE slug = 'doc-bad'"),
            [],
        )
        ledger = self.db_query(
            store.root,
            "SELECT * FROM invalid_sources WHERE kind = 'doc' AND key = 'doc-bad'",
        )
        self.assertEqual(len(ledger), 1)

        _, shelf = self._run_read_without_sync(store, "doc-good")
        self.assertEqual(
            [item["slug"] for item in shelf["items"]], ["doc-good"]
        )

        # 无效文件被修复为有效：下一次 index 转为 searchable 条目并清除账本
        bad_path.write_text(
            make_doc_text(k_uid="k-bad", title="修复后的文档"),
            encoding="utf-8",
        )
        fixed = self.cli_index(store.root)
        self.assertEqual(fixed["mode"], "incremental")
        self.assertEqual(fixed["docs"]["added"], 1)
        self.assertEqual(
            len(
                self.db_query(
                    store.root,
                    "SELECT * FROM docs WHERE slug = 'doc-bad'",
                )
            ),
            1,
        )
        self.assertEqual(
            self.db_query(
                store.root,
                "SELECT * FROM invalid_sources"
                " WHERE kind = 'doc' AND key = 'doc-bad'",
            ),
            [],
        )
        self.assertFalse(store.dirty_path.exists())
        self._run_read_without_sync(store, "doc-bad")

    def test_invalid_book_is_recorded_and_survives_rebuild(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        bad_book = store.books_dir / "book-bad.md"
        bad_book.write_text(
            "---\nbook_id: book-bad\ntitle: 坏书\n---\n\n没有阅读目录\n",
            encoding="utf-8",
        )
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM books"), []
        )
        ledger = self.db_query(
            store.root,
            "SELECT * FROM invalid_sources"
            " WHERE kind = 'book' AND key = 'book-bad'",
        )
        self.assertEqual(len(ledger), 1)

        _, shelf = self._run_read_without_sync(store, "doc-good")
        self.assertEqual(shelf["books"], [])

        rebuilt = self.cli_index(store.root, "--rebuild")
        self.assertEqual(rebuilt["mode"], "rebuild")
        self.assertFalse(store.dirty_path.exists())
        self.assertEqual(
            len(
                self.db_query(
                    store.root,
                    "SELECT * FROM invalid_sources"
                    " WHERE kind = 'book' AND key = 'book-bad'",
                )
            ),
            1,
        )
        self._run_read_without_sync(store, "doc-good")

    def test_invalid_capture_is_recorded_and_does_not_cause_drift(self):
        store = self.make_store()
        self.write_doc(store, "doc-good", title="有效文档")
        cap_dir = store.captures_dir / "doc-good"
        cap_dir.mkdir(parents=True)
        (cap_dir / f"{CAPTURE_ID_1}.md").write_text(
            "---\nbad frontmatter line\n---\n\nno sections\n",
            encoding="utf-8",
        )
        self.cli_index(store.root)
        self.assertFalse(store.dirty_path.exists())
        self.assertEqual(
            self.db_query(store.root, "SELECT * FROM captures"), []
        )
        ledger = self.db_query(
            store.root,
            "SELECT * FROM invalid_sources"
            " WHERE kind = 'capture' AND key = ?",
            (f"doc-good/{CAPTURE_ID_1}",),
        )
        self.assertEqual(len(ledger), 1)

        read_payload, shelf = self._run_read_without_sync(
            store, "doc-good", "--with-captures"
        )
        self.assertEqual(read_payload["captures"], [])
        self.assertEqual(read_payload["pending_captures"], 1)
        self.assertEqual(shelf["items"][0]["pending_captures"], 1)
        result = self.run_json(
            ["search", "核心", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(result["results"], [])


class TestStoreDirAndExitCodes(KdTestCase):
    def test_store_dir_accepted_by_every_subcommand_both_positions(self):
        store = self.make_store(self.tmp_root / "custom-store")
        self.write_doc(store, "doc-one", title="store-dir 测试", body="keyword-x")
        self.cli_index(store.root)
        root = str(store.root)
        commands = [
            ["init"],
            ["index"],
            ["search", "keyword-x"],
            ["shelf"],
            ["read", "doc-one"],
        ]
        for command in commands:
            after = self.run_main([*command, "--store-dir", root, "--json"])
            self.assertEqual(after[0], 0, (command, after))
            before = self.run_main(
                ["--store-dir", root, *command, "--json"]
            )
            self.assertEqual(before[0], 0, (command, before))
        # 无 --store-dir 时（隔离环境无 store）应 exit 3，证明显式根生效
        code, out = self.run_main(["shelf", "--json"])
        self.assertEqual(code, 3, out)

    def test_init_with_store_dir_initializes_explicit_root(self):
        root = self.tmp_root / "explicit-init"
        payload = self.run_json(
            ["init", "--scope", "local", "--store-dir", str(root), "--json"]
        )
        self.assertEqual(Path(payload["store_root"]), root.resolve())
        self.assertTrue((root / ".kd" / "store.json").is_file())
        self.assertFalse((self.workspace_dir / ".knowledgedock").exists())
        # 探测模式同样接受 --store-dir
        probe = self.run_json(["init", "--store-dir", str(root), "--json"])
        self.assertEqual(probe["status"], "OK")
        self.assertEqual(Path(probe["store_root"]), root.resolve())
        self.assertEqual(probe["source"], "explicit")

    def test_uninitialized_store_exit_3_all_commands(self):
        for argv in (
            ["index", "--json"],
            ["search", "kw", "--json"],
            ["shelf", "--json"],
            ["read", "doc-one", "--json"],
        ):
            code, out = self.run_main(argv)
            self.assertEqual(code, 3, (argv, out))
            payload = json.loads(out)
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["status"], "UNINITIALIZED_STORE")
        # 显式指向未初始化目录同样 exit 3
        code, out = self.run_main(
            ["shelf", "--store-dir", str(self.tmp_root / "missing"), "--json"]
        )
        self.assertEqual(code, 3, out)

    def test_unknown_slug_exit_5_not_found(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="存在")
        self.cli_index(store.root)
        code, out = self.run_main(
            ["read", "no-such-slug", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 5, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "NOT_FOUND")
        self.assertEqual(payload["schema_version"], 1)

    def test_invalid_input_exit_7(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="存在")
        self.cli_index(store.root)
        cases = [
            ["read", "Bad_Slug", "--store-dir", str(store.root), "--json"],
            [
                "search",
                "x",
                "--category",
                "Bad_Category",
                "--store-dir",
                str(store.root),
                "--json",
            ],
            [
                "shelf",
                "--category",
                "Bad_Category",
                "--store-dir",
                str(store.root),
                "--json",
            ],
        ]
        for argv in cases:
            code, out = self.run_main(argv)
            self.assertEqual(code, 7, (argv, out))
            self.assertEqual(json.loads(out)["status"], "INVALID_INPUT")

    def test_usage_errors_exit_2(self):
        cases = [
            ["search", "--json"],
            ["search", "kw", "--tier", "bogus"],
            ["shelf", "--status", "bogus"],
            ["unknown-command"],
        ]
        for argv in cases:
            code, _out = self.run_main(argv)
            self.assertEqual(code, 2, argv)

    def test_human_output_for_new_commands(self):
        store = self.make_store()
        self.write_doc(store, "doc-one", title="人类输出", body="正文。")
        self.cli_index(store.root)
        root = str(store.root)
        for argv in (
            ["search", "人类输出", "--store-dir", root],
            ["shelf", "--store-dir", root],
            ["read", "doc-one", "--store-dir", root],
            ["index", "--store-dir", root],
        ):
            code, out = self.run_main(argv)
            self.assertEqual(code, 0, (argv, out))
            self.assertTrue(out.startswith("knowledgedock: OK"), out)


class TestDoctorCoarseMtimeHook(KdTestCase):
    def test_detect_same_size_same_mtime_content_change(self):
        store = self.make_store()
        doc_path = self.write_doc(
            store,
            "doc-one",
            k_uid="k-uid-1",
            title="标题",
            body="AAAA",
        )
        book_path = self.write_book(
            store,
            "book-one",
            title="书",
            entries=(("doc-one", "", "显示", ""),),
        )
        cap_path = self.write_capture(store, "doc-one", core="CCCC")
        self.cli_index(store.root)

        clean = kd.detect_coarse_mtime_content_changes(store)
        self.assertFalse(clean["unavailable"])
        self.assertEqual(clean["changed"], [])
        self.assertEqual(clean["checked"], 3)

        # 同尺寸改写并恢复 mtime_ns：stat 漂移检测看不到，SHA-256 钩子可见
        for path, old, new in (
            (doc_path, b"AAAA", b"BBBB"),
            (book_path, "显示".encode("utf-8"), "暗示".encode("utf-8")),
            (cap_path, b"CCCC", b"DDDD"),
        ):
            info = path.stat()
            raw = path.read_bytes()
            self.assertIn(old, raw)
            path.write_bytes(raw.replace(old, new, 1))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(path.stat().st_mtime_ns, info.st_mtime_ns)
            self.assertEqual(path.stat().st_size, info.st_size)

        # 纯 stat 漂移检测确实认为是干净的
        self.assertFalse(kd._kd_detect_drift(store))
        report = kd.detect_coarse_mtime_content_changes(store)
        self.assertFalse(report["unavailable"])
        self.assertEqual(report["checked"], 3)
        changed = {entry["relpath"]: entry for entry in report["changed"]}
        self.assertEqual(
            sorted(changed),
            [
                f"books/book-one.md",
                f"captures/doc-one/{CAPTURE_ID_1}.md",
                "docs/doc-one.md",
            ],
        )
        self.assertEqual(changed["docs/doc-one.md"]["kind"], "doc")
        self.assertEqual(changed["books/book-one.md"]["kind"], "book")
        self.assertEqual(
            changed[f"captures/doc-one/{CAPTURE_ID_1}.md"]["kind"], "capture"
        )
        for entry in changed.values():
            self.assertNotEqual(
                entry["recorded_sha256"], entry["live_sha256"]
            )

    def test_hook_unavailable_without_db(self):
        store = self.make_store()
        report = kd.detect_coarse_mtime_content_changes(store)
        self.assertTrue(report["unavailable"])
        self.assertEqual(report["checked"], 0)
        self.assertEqual(report["changed"], [])


class TestCjkSearchPerformance3000(KdTestCase):
    """3,000 文档 CJK fixture（avg 15 字标题、25 字符 ASCII slug、8 categories）。"""

    fixture_root = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture_root = Path(
            tempfile.mkdtemp(prefix="knowledgedock-kd-perf3000-")
        ).resolve()
        store, _created = kd.initialize_store(cls.fixture_root)
        pool = [
            "知识图谱",
            "算法设计",
            "数据系统",
            "网络模型",
            "优化方法",
            "学习架构",
            "工程实践",
            "检索索引",
            "缓存并发",
            "分布事务",
            "协议解析",
            "编译链接",
            "存储引擎",
            "测试验证",
            "安全审计",
            "性能调优",
            "异步调度",
            "内存管理",
            "类型系统",
            "查询优化",
        ]
        categories = (
            "algorithms",
            "databases",
            "networks",
            "systems",
            "ml",
            "security",
            "tooling",
            "misc",
        )
        rng = random.Random(20261221)
        lines = []
        for index in range(3000):
            if index == 0:
                title = "量子鑫能系统"
                tags = ("鑫量", "算法设计")
                summary = "鑫量纠缠摘要"
                body = "正文内容 纠缠 与 python 示例。"
            elif index == 1:
                title = "拓扑排序引擎"
                tags = ("排序", "sortedge")
                summary = "python 混合检索"
                body = "拓扑 与 sortedge python 说明。"
            else:
                title = "".join(
                    rng.choice(pool) for _ in range(rng.randint(3, 4))
                )
                tags = tuple(rng.choice(pool)[:2] for _ in range(2))
                summary = "".join(rng.choice(pool) for _ in range(2))
                if index % 10 == 0:
                    summary += " python"
                body = "".join(rng.choice(pool) for _ in range(6))
                if index % 7 == 0:
                    body += " python"
            slug = f"kb-doc-{index:05d}-base-{index % 97:02d}-ref"
            text = (
                "---\n"
                f"k_uid: kd-{index:05d}\n"
                f"title: {title}\n"
                "tags:\n"
                f"  - {tags[0]}\n"
                f"  - {tags[1]}\n"
                f"category: {categories[index % 8]}\n"
                f"summary: {summary}\n"
                "valid_for: 通用\n"
                "status: curated\n"
                "updated_at: 2026-12-21\n"
                "---\n\n"
                f"{body}\n"
            )
            (store.docs_dir / f"{slug}.md").write_text(text, encoding="utf-8")
        # 用真实 CLI 路径建立索引（显式 --store-dir，不触碰 HOME）
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = kd.main(
                ["index", "--store-dir", str(cls.fixture_root), "--json"]
            )
        if code != 0:
            raise AssertionError(f"fixture index failed: {buffer.getvalue()}")
        payload = json.loads(buffer.getvalue())
        if payload["docs"]["added"] != 3000:
            raise AssertionError(f"fixture docs mismatch: {payload}")
        cls.slug_doc0 = "kb-doc-00000-base-00-ref"
        cls.slug_doc1 = "kb-doc-00001-base-01-ref"

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.fixture_root is not None:
            shutil.rmtree(cls.fixture_root, ignore_errors=True)

    def _timed_search(self, keywords, label):
        argv = [
            "search",
            *keywords,
            "--store-dir",
            str(self.fixture_root),
            "--json",
        ]
        started = time.perf_counter()
        code, out = self.run_main(argv)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        print(
            f"knowledgedock search timing [{sys.version.split()[0]}] {label}: "
            f"{elapsed_ms:.2f} ms (hits={payload['count']})"
        )
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["epistemic_role"], "reference_only")
        self.assertFalse(payload["index_sync_deferred"])
        self.assertLessEqual(payload["count"], 5)
        self.assertLess(
            elapsed_ms,
            100.0,
            f"{label} 检索超过 100ms: {elapsed_ms:.2f}ms",
        )
        return payload

    def test_one_char_cjk_latency_and_recall(self):
        payload = self._timed_search(["鑫"], "1char-cjk-rare")
        self.assertIn(
            self.slug_doc0, [card["slug"] for card in payload["results"]]
        )
        common = self._timed_search(["知"], "1char-cjk-common")
        self.assertGreater(common["count"], 0)

    def test_two_char_cjk_latency_and_recall(self):
        payload = self._timed_search(["拓扑"], "2char-cjk")
        self.assertIn(
            self.slug_doc1, [card["slug"] for card in payload["results"]]
        )

    def test_multi_term_mixed_cjk_english_latency_and_recall(self):
        payload = self._timed_search(
            ["拓扑", "sortedge"], "multi-mixed-cjk-en"
        )
        self.assertIn(
            self.slug_doc1, [card["slug"] for card in payload["results"]]
        )


if __name__ == "__main__":
    unittest.main()
