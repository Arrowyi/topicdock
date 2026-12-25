"""KnowledgeDock M5 写守卫与有界滚动 undo 环测试（直接调 library API，不走 CLI）。

覆盖：守卫优先（0 磁盘写入 / 0 孤儿 pending）、base-SHA 与多元文件 plan_token、
5 步 / 5 MB 环上限与 pending 钉死、UNDO_TOO_LARGE、崩溃窗口（写 pending 后未改
文件 → 干净 unlink；已改文件后崩溃 → pending 留存 + INTERRUPTED_OP 门控）、
pending/comitted 解析引擎与第三哈希 STALE_BASE / force、H2 `--discard-pending`
预览/consent/非破坏 abandon、5 步滚动撤销。

每个测试隔离 HOME / cwd / KNOWLEDGEDOCK_DIR，收尾断言真实 HOME 顶层条目无变更。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import knowledgedock as kd

_REAL_HOME = Path.home()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class GuardUndoTestCase(unittest.TestCase):
    """隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self.tmp_root = Path(tempfile.mkdtemp(prefix="knowledgedock-kd-undo-")).resolve()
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

    # ---- 构造与观测辅助 ----

    def run_main(self, argv):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = kd.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        return code, buf.getvalue()

    def make_store(self):
        store, _created = kd.initialize_store(
            self.workspace_dir / kd.KD_STORE_DIRNAME
        )
        return store

    def put_doc(self, store, slug, text):
        """写入 docs/<slug>.md 并返回 (relpath, live_sha)。"""
        rel = f"docs/{slug}.md"
        path = store.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return rel, kd.file_sha256(path)

    def read_rel(self, store, rel):
        """读 store 相对路径文本；文件缺失返回 None。"""
        path = store.root / rel
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")

    def replace(self, rel, base_sha, text):
        return kd.KdFileChange(
            relpath=rel,
            kind=kd.KD_FILE_KIND_REPLACE,
            expected_sha=base_sha,
            post_text=text,
        )

    def create(self, rel, text):
        return kd.KdFileChange(
            relpath=rel, kind=kd.KD_FILE_KIND_CREATE, post_text=text
        )

    def delete(self, rel, base_sha):
        return kd.KdFileChange(
            relpath=rel, kind=kd.KD_FILE_KIND_DELETE, expected_sha=base_sha
        )

    def tree(self, store):
        """store 根下全部条目（目录 + 文件内容哈希）快照。"""
        state = {}
        for path in sorted(store.root.rglob("*")):
            rel = path.relative_to(store.root).as_posix()
            if path.is_dir():
                state[rel + "/"] = "dir"
            elif path.is_file():
                state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state

    def undo_entry_files(self, store):
        return sorted(p.name for p in store.undo_dir.glob("*.json"))

    def forced_pending_delete(self, store, target_pending_bytes):
        """构造 delete 变更 + op 名，使 pending 态序列化大小恰为 target_pending_bytes 字节。"""
        rel = "assets/guard/bin.dat"
        path = store.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\x00\x89")
        change = self.delete(rel, kd.file_sha256(path))
        snapshot = kd._kd_snapshot_changes(store, [change])
        base_entry = kd._kd_build_undo_entry(store, "delete", [change], snapshot)
        base_size = len(kd._kd_undo_serialize(base_entry).encode("utf-8"))
        delta = target_pending_bytes - base_size
        if delta < 0:
            raise AssertionError(f"target 过小不可达: {target_pending_bytes} < {base_size}")
        op = "delete" + ("x" * delta)
        entry = kd._kd_build_undo_entry(store, op, [change], snapshot)
        self.assertEqual(
            len(kd._kd_undo_serialize(entry).encode("utf-8")),
            target_pending_bytes,
        )
        return change, op

    def crash_pending(self, store, op, changes, **kwargs):
        """模拟「已改目标文件后崩溃」：commit 翻牌抛错，pending 条目遗留。"""

        def boom(_store, _entry):
            raise RuntimeError("simulated crash after mutation")

        original = kd._kd_undo_commit_locked
        kd._kd_undo_commit_locked = boom
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(store, op, changes, **kwargs)
        finally:
            kd._kd_undo_commit_locked = original
        pending = kd.kd_undo_pending_entries(store)
        self.assertGreaterEqual(len(pending), 1)
        self.assertEqual(pending[-1]["state"], "pending")
        return pending[-1]


class TestGuardFirstOrdering(GuardUndoTestCase):
    def test_registered_guards_execution_order(self):
        names = kd.kd_registered_guards()
        self.assertEqual(
            names,
            [
                kd.KD_GUARD_INTERRUPTED_OP,
                kd.KD_GUARD_SHA_PLAN,
                kd.KD_GUARD_UNDO_TOO_LARGE,
            ],
        )

    def test_guards_run_inside_exclusive_lock(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        observed = {"lock_free": None, "ran": False}

        def probing_guard(ctx):
            observed["ran"] = True
            # 同进程另一 fd 的 flock 也会冲突 ⇒ 可探测外层是否已持排他锁。
            probe = kd.FileLock(store.lock_path)
            observed["lock_free"] = probe.try_exclusive(timeout_ms=0)
            if observed["lock_free"]:
                probe.release()
            raise kd.KdGuardError("PROBE", "probe refusal")

        kd.kd_register_guard("PROBE", probing_guard)
        self.addCleanup(lambda: kd._KD_GUARD_REGISTRY.pop("PROBE", None))
        before = self.tree(store)
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        self.assertEqual(ctx.exception.code, "PROBE")
        self.assertTrue(observed["ran"])
        self.assertIs(observed["lock_free"], False)
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_interrupted_op_guard_zero_writes(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        pending = self.crash_pending(store, "write", [self.replace(rel, sha, "A2\n")])
        before = self.tree(store)
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, kd.file_sha256(store.root / rel), "A3\n")])
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)
        self.assertEqual(kd.kd_exit_code(ctx.exception), (7, "INVALID_INPUT"))
        self.assertEqual(self.tree(store), before)
        self.assertEqual(
            [e["entry_id"] for e in kd.kd_undo_pending_entries(store)],
            [pending["entry_id"]],
        )

    def test_interrupted_op_guard_reports_under_lock(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        pending = self.crash_pending(store, "merge", [self.replace(rel, sha, "A2\n")])
        ops = kd.kd_undo_interrupted_ops(store)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["entry_id"], pending["entry_id"])
        self.assertEqual(ops[0]["op"], "merge")
        self.assertEqual(ops[0]["files"], [rel])

    def test_sha_guard_base_mismatch_zero_writes(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        (store.root / rel).write_text("A1-external\n", encoding="utf-8")
        before = self.tree(store)
        with self.assertRaises(kd.KdStaleBaseError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        self.assertEqual(kd.kd_exit_code(ctx.exception), (4, "STALE_BASE"))
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_sha_guard_create_existing_target_zero_writes(self):
        store = self.make_store()
        rel, _sha = self.put_doc(store, "a", "A1\n")
        before = self.tree(store)
        with self.assertRaises(kd.KdStaleBaseError):
            kd.kd_apply_mutation(store, "write", [self.create(rel, "overwrite\n")])
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_undo_too_large_guard_zero_writes(self):
        store = self.make_store()
        big = "x" * (4 * 1024 * 1024)
        rel, sha = self.put_doc(store, "big", big)
        before = self.tree(store)
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "small\n")])
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_UNDO_TOO_LARGE)
        self.assertEqual(kd.kd_exit_code(ctx.exception), (7, "INVALID_INPUT"))
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_custom_registered_guard_zero_writes(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")

        def shrink_guard(ctx):
            raise kd.KdGuardError(kd.KD_GUARD_SHRINK, "body shrunk >30%")

        kd.kd_register_guard(kd.KD_GUARD_SHRINK, shrink_guard)
        self.addCleanup(lambda: kd._KD_GUARD_REGISTRY.pop(kd.KD_GUARD_SHRINK, None))
        self.assertIn(kd.KD_GUARD_SHRINK, kd.kd_registered_guards())
        before = self.tree(store)
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        self.assertEqual(ctx.exception.code, "SHRINK_GUARD")
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_change_plan_validation_and_base_helpers(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath=rel, kind="replace", expected_sha=None, post_text="x")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath=rel, kind="replace", expected_sha="  ", post_text="x")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath=rel, kind="replace", expected_sha=sha, post_text=None)
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath=rel, kind="delete", expected_sha=sha, post_text="x")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath=rel, kind="create", expected_sha=sha, post_text="x")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.KdFileChange(relpath="../escape.md", kind="create", post_text="x")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_apply_mutation(store, "write", [])
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_apply_mutation(
                store, "write", [self.replace(rel, sha, "x"), self.replace(rel, sha, "y")]
            )
        self.assertEqual(kd.kd_verify_base_sha(store, rel, sha), sha)
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_verify_base_sha(store, rel, None)
        with self.assertRaises(kd.KdStaleBaseError):
            kd.kd_verify_base_sha(store, rel, "0" * 64)
        with self.assertRaises(kd.KdStaleBaseError):
            kd.kd_verify_base_sha(store, "docs/missing.md", sha)
        self.assertEqual(self.undo_entry_files(store), [])


class TestPlanTokenAndBaseSha(GuardUndoTestCase):
    def test_plan_token_multi_file_one_externally_changed_zero_files(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_b, sha_b = self.put_doc(store, "b", "B1\n")
        token = kd.kd_plan_token_for(store, [rel_a, rel_b])
        self.assertEqual(token, {rel_a: sha_a, rel_b: sha_b})
        # 外部改动 b（dry-run 之后、apply 之前）
        (store.root / rel_b).write_text("B1-external\n", encoding="utf-8")
        before = self.tree(store)
        with self.assertRaises(kd.KdStaleBaseError) as ctx:
            kd.kd_apply_mutation(
                store,
                "merge",
                [self.replace(rel_a, sha_a, "A2\n"), self.replace(rel_b, sha_b, "B2\n")],
                plan_token=token,
            )
        self.assertEqual(kd.kd_exit_code(ctx.exception), (4, "STALE_BASE"))
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.read_rel(store, rel_a), "A1\n")
        self.assertEqual(self.read_rel(store, rel_b), "B1-external\n")
        self.assertEqual(self.undo_entry_files(store), [])

    def test_plan_token_catches_token_only_target_external_change(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        book_path = store.books_dir / "bk.md"
        book_path.write_text("BOOK1\n", encoding="utf-8")
        book_rel = "books/bk.md"
        token = kd.kd_plan_token_for(store, [rel_a, book_rel])
        book_path.write_text("BOOK1-external\n", encoding="utf-8")
        before = self.tree(store)
        with self.assertRaises(kd.KdStaleBaseError):
            kd.kd_apply_mutation(
                store, "delete", [self.replace(rel_a, sha_a, "A2\n")], plan_token=token
            )
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_plan_token_success_mutates_all_and_commits(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_b, sha_b = self.put_doc(store, "b", "B1\n")
        token = kd.kd_plan_token_for(store, [rel_a, rel_b])
        result = kd.kd_apply_mutation(
            store,
            "merge",
            [self.replace(rel_a, sha_a, "A2\n"), self.replace(rel_b, sha_b, "B2\n")],
            plan_token=token,
        )
        self.assertEqual(result["undo_state"], "committed")
        self.assertEqual(self.read_rel(store, rel_a), "A2\n")
        self.assertEqual(self.read_rel(store, rel_b), "B2\n")
        committed = kd.kd_undo_committed_entries(store)
        self.assertEqual([e["entry_id"] for e in committed], [result["undo_entry_id"]])
        entry = committed[0]
        self.assertEqual(entry["files"][rel_a]["pre_sha"], sha_a)
        self.assertEqual(entry["files"][rel_a]["intended_post_sha"], _sha_text("A2\n"))
        self.assertEqual(entry["files"][rel_b]["pre_sha"], sha_b)
        self.assertEqual(entry["files"][rel_b]["intended_post_sha"], _sha_text("B2\n"))

    def test_plan_token_for_missing_and_verify(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        token = kd.kd_plan_token_for(store, [rel_a, "docs/new.md"])
        self.assertEqual(token, {rel_a: sha_a, "docs/new.md": None})
        self.assertEqual(kd.kd_verify_plan_token(store, token), token)
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_verify_plan_token(store, {})
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_verify_plan_token(store, {rel_a: 123})
        (store.root / rel_a).write_text("A1-external\n", encoding="utf-8")
        with self.assertRaises(kd.KdStaleBaseError):
            kd.kd_verify_plan_token(store, token)


class TestUndoRing(GuardUndoTestCase):
    def test_entry_schema_fields(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_c, sha_c = self.put_doc(store, "c", "C1\n")
        rel_b = "docs/b.md"
        result = kd.kd_apply_mutation(
            store,
            "write",
            [self.replace(rel_a, sha_a, "A2\n"), self.create(rel_b, "B1\n"), self.delete(rel_c, sha_c)],
        )
        entry_id = result["undo_entry_id"]
        path = store.undo_dir / f"{entry_id}.json"
        self.assertTrue(path.is_file())
        entry = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(entry["schema_version"], 1)
        self.assertEqual(entry["entry_id"], entry_id)
        self.assertEqual(entry["state"], "committed")
        self.assertEqual(entry["op"], "write")
        self.assertTrue(entry["created_at"].endswith("Z"))
        self.assertEqual(
            entry["files"][rel_a],
            {
                "pre_sha": sha_a,
                "intended_post_sha": _sha_text("A2\n"),
                "pre_bytes": base64.b64encode("A1\n".encode("utf-8")).decode("ascii"),
            },
        )
        self.assertEqual(
            entry["files"][rel_b],
            {
                "pre_sha": None,
                "intended_post_sha": _sha_text("B1\n"),
                "pre_bytes": None,
            },
        )
        self.assertEqual(
            entry["files"][rel_c],
            {
                "pre_sha": sha_c,
                "intended_post_sha": None,
                "pre_bytes": base64.b64encode("C1\n".encode("utf-8")).decode("ascii"),
            },
        )
        self.assertEqual(entry["created_paths"], {rel_b: _sha_text("B1\n")})
        # 撤销该 committed 条目：恢复 a、删除新建 b、恢复被删 c。
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["remaining_committed"], 0)
        self.assertEqual(self.read_rel(store, rel_a), "A1\n")
        self.assertIsNone(self.read_rel(store, rel_b))
        self.assertEqual(self.read_rel(store, rel_c), "C1\n")

    def test_six_committed_ops_evict_oldest(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "v1\n")
        ids = []
        for index in range(2, 8):
            result = kd.kd_apply_mutation(
                store, "write", [self.replace(rel, sha, f"v{index}\n")]
            )
            ids.append(result["undo_entry_id"])
            sha = kd.file_sha256(store.root / rel)
        self.assertEqual(len(ids), 6)
        self.assertEqual(len(set(ids)), 6)
        remaining = [e["entry_id"] for e in kd.kd_undo_committed_entries(store)]
        self.assertEqual(len(remaining), kd.KD_UNDO_MAX_COMMITTED)
        self.assertEqual(remaining, ids[1:])
        self.assertEqual(self.undo_entry_files(store), [f"{eid}.json" for eid in ids[1:]])

    def test_total_bytes_cap_evicts_oldest(self):
        store = self.make_store()
        ids = []
        big = "y" * 1_000_000
        for slug in ("d1", "d2", "d3", "d4"):
            rel, sha = self.put_doc(store, slug, big)
            result = kd.kd_apply_mutation(
                store, "write", [self.replace(rel, sha, "small\n")]
            )
            ids.append(result["undo_entry_id"])
        committed = kd.kd_undo_committed_entries(store)
        sizes = [
            (store.undo_dir / f"{e['entry_id']}.json").stat().st_size for e in committed
        ]
        self.assertLessEqual(len(committed), kd.KD_UNDO_MAX_COMMITTED)
        self.assertLessEqual(sum(sizes), kd.KD_UNDO_MAX_BYTES)
        self.assertNotIn(ids[0], [e["entry_id"] for e in committed])
        self.assertEqual([e["entry_id"] for e in committed], ids[1:])

    def test_pending_entries_pinned_under_cap_pressure(self):
        store = self.make_store()
        rel_p, sha_p = self.put_doc(store, "p", "P1\n")
        pending = self.crash_pending(store, "write", [self.replace(rel_p, sha_p, "P2\n")])
        rel, sha = self.put_doc(store, "q", "v1\n")
        for index in range(2, 8):
            kd.kd_apply_mutation(
                store,
                "write",
                [self.replace(rel, sha, f"v{index}\n")],
                flags={"ignore_interrupted": True},
            )
            sha = kd.file_sha256(store.root / rel)
        pending_now = kd.kd_undo_pending_entries(store)
        self.assertEqual([e["entry_id"] for e in pending_now], [pending["entry_id"]])
        self.assertEqual(pending_now[0]["state"], "pending")
        self.assertTrue((store.undo_dir / f"{pending['entry_id']}.json").is_file())
        self.assertEqual(len(kd.kd_undo_committed_entries(store)), kd.KD_UNDO_MAX_COMMITTED)
        self.assertEqual(len(self.undo_entry_files(store)), kd.KD_UNDO_MAX_COMMITTED + 1)

    def test_oversize_boundary_pending_at_cap_and_one_below_refused(self):
        """pending 大小 == 5 MiB 或 1 字节之差时，翻转 committed 后必超限 → 守卫按
        prospective committed 大小拒绝：UNDO_TOO_LARGE、0 工作区改动、0 undo 条目。"""
        for target in (kd.KD_UNDO_MAX_BYTES, kd.KD_UNDO_MAX_BYTES - 1):
            with self.subTest(pending_size=target):
                store = self.make_store()
                change, op = self.forced_pending_delete(store, target)
                target_path = store.root / change.relpath
                content_before = target_path.read_bytes()
                before = self.tree(store)
                with self.assertRaises(kd.KdGuardError) as ctx:
                    kd.kd_apply_mutation(store, op, [change])
                self.assertEqual(ctx.exception.code, kd.KD_GUARD_UNDO_TOO_LARGE)
                self.assertEqual(kd.kd_exit_code(ctx.exception), (7, "INVALID_INPUT"))
                self.assertEqual(self.tree(store), before)
                self.assertEqual(target_path.read_bytes(), content_before)
                self.assertEqual(self.undo_entry_files(store), [])

    def test_committed_at_cap_boundary_accepted_and_not_self_evicted(self):
        """pending == MAX-2 → committed 恰为 MAX（上限内）：允许并保留自身条目。"""
        store = self.make_store()
        change, op = self.forced_pending_delete(store, kd.KD_UNDO_MAX_BYTES - 2)
        result = kd.kd_apply_mutation(store, op, [change])
        entry_id = result["undo_entry_id"]
        self.assertEqual(result["undo_state"], "committed")
        path = store.undo_dir / f"{entry_id}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_size, kd.KD_UNDO_MAX_BYTES)
        self.assertEqual(
            [e["entry_id"] for e in kd.kd_undo_committed_entries(store)], [entry_id]
        )
        self.assertFalse((store.root / change.relpath).exists())

    def test_oversize_with_no_undo_succeeds_without_entry(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "big", "x" * (4 * 1024 * 1024))
        result = kd.kd_apply_mutation(
            store,
            "write",
            [self.replace(rel, sha, "small\n")],
            flags={"no_undo": True},
        )
        self.assertIsNone(result["undo_entry_id"])
        self.assertIsNone(result["undo_state"])
        self.assertEqual(self.read_rel(store, rel), "small\n")
        self.assertEqual(self.undo_entry_files(store), [])


class TestCrashWindow(GuardUndoTestCase):
    def test_error_after_pending_before_mutation_unlinks_pending(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        before = self.tree(store)

        def fail(_store, _change):
            raise RuntimeError("simulated failure before mutation")

        original = kd._kd_apply_change
        kd._kd_apply_change = fail
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        finally:
            kd._kd_apply_change = original
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])
        self.assertEqual(kd.kd_undo_pending_entries(store), [])

    def test_post_write_exception_before_mutation_cleans_pending(self):
        """pending 写入已完成 replace 才抛错（未改目标）→ 按磁盘状态幂等清理，0 孤儿。"""
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        before = self.tree(store)
        original = kd.kd_undo_write_entry

        def write_then_raise(store_arg, entry):
            original(store_arg, entry)
            raise RuntimeError("post-write failure")

        kd.kd_undo_write_entry = write_then_raise
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        finally:
            kd.kd_undo_write_entry = original
        self.assertEqual(self.tree(store), before)
        self.assertEqual(self.undo_entry_files(store), [])

    def test_post_first_target_write_exception_preserves_pending(self):
        """首目标已真实落盘才抛错 → 不得 unlink pending；resolve 还原前像。"""
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        original = kd._kd_apply_change

        def apply_then_raise(store_arg, change):
            original(store_arg, change)
            raise RuntimeError("post-mutation failure")

        kd._kd_apply_change = apply_then_raise
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, "A2\n")])
        finally:
            kd._kd_apply_change = original
        self.assertEqual(self.read_rel(store, rel), "A2\n")
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 1)
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["resolved"][0]["from_state"], "pending")
        self.assertEqual(self.read_rel(store, rel), "A1\n")
        self.assertEqual(self.undo_entry_files(store), [])

    def test_error_on_second_file_leaves_pending_for_recovery(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_b, sha_b = self.put_doc(store, "b", "B1\n")

        def fail_second(_store, change):
            if change.relpath == rel_b:
                raise RuntimeError("simulated failure on second file")
            original(_store, change)

        original = kd._kd_apply_change
        kd._kd_apply_change = fail_second
        try:
            with self.assertRaises(RuntimeError):
                kd.kd_apply_mutation(
                    store,
                    "merge",
                    [self.replace(rel_a, sha_a, "A2\n"), self.replace(rel_b, sha_b, "B2\n")],
                )
        finally:
            kd._kd_apply_change = original
        self.assertEqual(self.read_rel(store, rel_a), "A2\n")
        self.assertEqual(self.read_rel(store, rel_b), "B1\n")
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 1)
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(
                store, "write", [self.replace(rel_a, kd.file_sha256(store.root / rel_a), "A3\n")]
            )
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["resolved"][0]["from_state"], "pending")
        self.assertEqual(self.read_rel(store, rel_a), "A1\n")
        self.assertEqual(self.read_rel(store, rel_b), "B1\n")
        self.assertEqual(self.undo_entry_files(store), [])

    def test_crash_after_mutation_gate_reports_interrupted_op(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "a", "A1\n")
        pending = self.crash_pending(store, "write", [self.replace(rel, sha, "A2\n")])
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(self.read_rel(store, rel), "A2\n")
        ops = kd.kd_undo_interrupted_ops(store)
        self.assertEqual(ops, [
            {
                "entry_id": pending["entry_id"],
                "op": "write",
                "created_at": pending["created_at"],
                "files": [rel],
            }
        ])
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel, _sha_text("A2\n"), "A3\n")])
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)
        self.assertEqual(self.read_rel(store, rel), "A2\n")

    def test_undo_resolve_pending_restores_pre_state(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_c, sha_c = self.put_doc(store, "c", "C1\n")
        rel_b = "docs/b.md"
        pending = self.crash_pending(
            store,
            "write",
            [self.replace(rel_a, sha_a, "A2\n"), self.create(rel_b, "B1\n"), self.delete(rel_c, sha_c)],
        )
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["remaining_pending"], 0)
        resolved = payload["resolved"][0]
        self.assertEqual(resolved["entry_id"], pending["entry_id"])
        self.assertEqual(resolved["from_state"], "pending")
        actions = {row["relpath"]: row["action"] for row in resolved["files"]}
        self.assertEqual(actions, {rel_a: "restored", rel_b: "deleted", rel_c: "restored"})
        self.assertEqual(self.read_rel(store, rel_a), "A1\n")
        self.assertIsNone(self.read_rel(store, rel_b))
        self.assertEqual(self.read_rel(store, rel_c), "C1\n")
        self.assertEqual(self.undo_entry_files(store), [])
        self.assertEqual(kd.kd_undo_pending_entries(store), [])

    def test_undo_resolve_pending_third_hash_stale_unless_force(self):
        store = self.make_store()
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_c, sha_c = self.put_doc(store, "c", "C1\n")
        rel_b = "docs/b.md"
        self.crash_pending(
            store,
            "write",
            [self.replace(rel_a, sha_a, "A2\n"), self.create(rel_b, "B1\n"), self.delete(rel_c, sha_c)],
        )
        # 人在崩溃后外部编辑了 a（第三哈希）。
        (store.root / rel_a).write_text("A3-human\n", encoding="utf-8")
        before = self.tree(store)
        with self.assertRaises(kd.KdStaleBaseError) as ctx:
            kd.kd_undo_resolve(store)
        self.assertEqual(kd.kd_exit_code(ctx.exception), (4, "STALE_BASE"))
        self.assertEqual(self.tree(store), before)
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 1)
        payload = kd.kd_undo_resolve(store, force=True)
        self.assertEqual(payload["resolved"][0]["from_state"], "pending")
        self.assertEqual(self.read_rel(store, rel_a), "A1\n")
        self.assertIsNone(self.read_rel(store, rel_b))
        self.assertEqual(self.read_rel(store, rel_c), "C1\n")
        self.assertEqual(self.undo_entry_files(store), [])

    def test_undo_resolve_empty_raises_not_found(self):
        store = self.make_store()
        with self.assertRaises(kd.KdNotFoundError) as ctx:
            kd.kd_undo_resolve(store)
        self.assertEqual(kd.kd_exit_code(ctx.exception), (5, "NOT_FOUND"))

    def test_overlapping_pending_resolve_newest_first_restores_earliest_pre(self):
        """A→B 与 B→C 两条重叠 pending：一次 resolve 按新→旧还原到 A。"""
        store = self.make_store()
        rel_h, sha_h = self.put_doc(store, "h", "H1\n")
        committed = kd.kd_apply_mutation(
            store, "write", [self.replace(rel_h, sha_h, "H2\n")]
        )
        rel, sha_a = self.put_doc(store, "a", "A\n")
        p1 = self.crash_pending(store, "write", [self.replace(rel, sha_a, "B\n")])
        p2 = self.crash_pending(
            store,
            "write",
            [self.replace(rel, kd.file_sha256(store.root / rel), "C\n")],
            flags={"ignore_interrupted": True},
        )
        self.assertEqual(self.read_rel(store, rel), "C\n")
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 2)
        # 不加 force 也不得误判 STALE_BASE
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(self.read_rel(store, rel), "A\n")
        self.assertEqual(
            [row["entry_id"] for row in payload["resolved"]],
            [p2["entry_id"], p1["entry_id"]],
        )
        self.assertEqual(payload["remaining_pending"], 0)
        self.assertEqual(payload["remaining_committed"], 1)
        self.assertEqual(self.read_rel(store, rel_h), "H2\n")
        self.assertEqual(
            [e["entry_id"] for e in kd.kd_undo_committed_entries(store)],
            [committed["undo_entry_id"]],
        )
        self.assertEqual(
            self.undo_entry_files(store), [f"{committed['undo_entry_id']}.json"]
        )

    def test_overlapping_pending_newest_never_mutated_still_restores(self):
        """最新 pending 从未改目标（live == 其 pre）→ 先按 unchanged 移除，再还原更旧条目。"""
        store = self.make_store()
        rel, sha_a = self.put_doc(store, "a", "A\n")
        p1 = self.crash_pending(store, "write", [self.replace(rel, sha_a, "B\n")])
        change2 = self.replace(rel, kd.file_sha256(store.root / rel), "C\n")
        snapshot = kd._kd_snapshot_changes(store, [change2])
        entry2 = kd._kd_build_undo_entry(store, "write", [change2], snapshot)
        kd.kd_undo_write_entry(store, entry2)
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 2)
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(self.read_rel(store, rel), "A\n")
        self.assertEqual(
            [row["entry_id"] for row in payload["resolved"]],
            [entry2["entry_id"], p1["entry_id"]],
        )
        self.assertEqual(payload["resolved"][0]["files"][0]["action"], "unchanged")
        self.assertEqual(payload["resolved"][1]["files"][0]["action"], "restored")
        self.assertEqual(payload["remaining_pending"], 0)
        self.assertEqual(kd.kd_undo_pending_entries(store), [])

    def test_binary_asset_delete_restored_byte_identical(self):
        """非 UTF-8 二进制资产（assets/ 下 PNG 样字节）：committed 与 pending 均可字节级还原。"""
        store = self.make_store()
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\x00\x80" + bytes(range(256))
        rel1 = "assets/pic/figure.png"
        path1 = store.root / rel1
        path1.parent.mkdir(parents=True, exist_ok=True)
        path1.write_bytes(png)
        sha1 = kd.file_sha256(path1)
        kd.kd_apply_mutation(store, "delete", [self.delete(rel1, sha1)])
        self.assertFalse(path1.exists())
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["resolved"][0]["from_state"], "committed")
        self.assertEqual(path1.read_bytes(), png)
        rel2 = "assets/pic/photo.png"
        path2 = store.root / rel2
        path2.parent.mkdir(parents=True, exist_ok=True)
        path2.write_bytes(png)
        sha2 = kd.file_sha256(path2)
        self.crash_pending(store, "delete", [self.delete(rel2, sha2)])
        self.assertFalse(path2.exists())
        self.assertEqual(len(kd.kd_undo_pending_entries(store)), 1)
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["resolved"][0]["from_state"], "pending")
        self.assertEqual(path2.read_bytes(), png)
        self.assertEqual(kd.kd_undo_pending_entries(store), [])
        self.assertEqual(kd.file_sha256(path2), sha2)


class TestDiscardPendingH2(GuardUndoTestCase):
    def _setup_mixed_pending(self, store):
        """构造一个覆盖 pre / post / absent-mismatch / hash-mismatch 的 pending 崩溃现场。"""
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        rel_c, sha_c = self.put_doc(store, "c", "C1\n")
        rel_d, sha_d = self.put_doc(store, "d", "D1\n")
        rel_e, sha_e = self.put_doc(store, "e", "E1\n")
        rel_g, sha_g = self.put_doc(store, "g", "G1\n")
        rel_b = "docs/b.md"
        rel_f = "docs/f.md"
        pending = self.crash_pending(
            store,
            "merge",
            [
                self.replace(rel_a, sha_a, "A2\n"),
                self.create(rel_b, "B1\n"),
                self.replace(rel_c, sha_c, "C2\n"),
                self.delete(rel_d, sha_d),
                self.replace(rel_e, sha_e, "E2\n"),
                self.create(rel_f, "F1\n"),
                self.replace(rel_g, sha_g, "G2\n"),
            ],
        )
        # 崩溃后外部状态变化：
        (store.root / rel_c).write_text("C1\n", encoding="utf-8")  # 退回 pre
        (store.root / rel_e).unlink()  # 外部删除 → 期望存在却缺失
        (store.root / rel_f).unlink()  # 已创建文件被外部删除 → 回到 pre（不存在）
        (store.root / rel_g).write_text("G3-human\n", encoding="utf-8")  # 第三哈希
        expected_matches = {
            rel_a: kd.KD_UNDO_MATCH_POST,
            rel_b: kd.KD_UNDO_MATCH_POST,
            rel_c: kd.KD_UNDO_MATCH_PRE,
            rel_d: kd.KD_UNDO_MATCH_POST,
            rel_e: kd.KD_UNDO_MATCH_ABSENT_MISMATCH,
            rel_f: kd.KD_UNDO_MATCH_PRE,
            rel_g: kd.KD_UNDO_MATCH_HASH_MISMATCH,
        }
        shas = {
            rel_a: {"pre": sha_a, "post": _sha_text("A2\n"), "live": _sha_text("A2\n")},
            rel_b: {"pre": None, "post": _sha_text("B1\n"), "live": _sha_text("B1\n")},
            rel_c: {"pre": sha_c, "post": _sha_text("C2\n"), "live": sha_c},
            rel_d: {"pre": sha_d, "post": None, "live": None},
            rel_e: {"pre": sha_e, "post": _sha_text("E2\n"), "live": None},
            rel_f: {"pre": None, "post": _sha_text("F1\n"), "live": None},
            rel_g: {"pre": sha_g, "post": _sha_text("G2\n"), "live": _sha_text("G3-human\n")},
        }
        return pending, expected_matches, shas

    def test_preview_rows_and_consent_required_zero_changes(self):
        store = self.make_store()
        pending, expected_matches, shas = self._setup_mixed_pending(store)
        before = self.tree(store)
        payload = kd.kd_undo_discard_preview(store, yes=False)
        self.assertTrue(payload["consent_required"])
        self.assertFalse(payload["discarded"])
        self.assertEqual(payload["entry_id"], pending["entry_id"])
        self.assertEqual(payload["op"], "merge")
        self.assertEqual(payload["remaining_pending"], 1)
        self.assertEqual([row["relpath"] for row in payload["files"]], sorted(shas))
        for row in payload["files"]:
            self.assertEqual(row["match"], expected_matches[row["relpath"]], row)
            self.assertEqual(row["live_sha256"], shas[row["relpath"]]["live"], row)
            self.assertEqual(row["pre_sha"], shas[row["relpath"]]["pre"], row)
            self.assertEqual(
                row["intended_post_sha"], shas[row["relpath"]]["post"], row
            )
        self.assertEqual(self.tree(store), before)
        self.assertFalse((store.undo_dir / kd.KD_UNDO_DISCARD_LOG_NAME).exists())

    def test_discard_yes_logs_and_leaves_workspace_untouched(self):
        store = self.make_store()
        pending, expected_matches, _shas = self._setup_mixed_pending(store)
        workspace_before = {
            rel: self.read_rel(store, rel) for rel in sorted(expected_matches)
        }
        payload = kd.kd_undo_discard_preview(store, yes=True)
        self.assertFalse(payload["consent_required"])
        self.assertTrue(payload["discarded"])
        self.assertEqual(payload["entry_id"], pending["entry_id"])
        self.assertEqual(payload["remaining_pending"], 0)
        self.assertEqual(
            {row["relpath"]: row["match"] for row in payload["files"]}, expected_matches
        )
        # 工作区文件一字未改
        self.assertEqual(
            {rel: self.read_rel(store, rel) for rel in sorted(expected_matches)},
            workspace_before,
        )
        # pending 条目已移除
        self.assertEqual(kd.kd_undo_pending_entries(store), [])
        self.assertEqual(self.undo_entry_files(store), [])
        # abandon 审计日志（JSON Lines）记录被放弃条目
        log_path = store.undo_dir / kd.KD_UNDO_DISCARD_LOG_NAME
        self.assertTrue(log_path.is_file())
        lines = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["entry_id"], pending["entry_id"])
        self.assertEqual(lines[0]["op"], "merge")
        self.assertTrue(lines[0]["discarded_at"].endswith("Z"))
        self.assertEqual(
            {row["relpath"]: row["match"] for row in lines[0]["files"]},
            expected_matches,
        )
        self.assertEqual(payload["log_path"], str(log_path))
        # 再丢弃已无 pending → NOT_FOUND
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_discard_preview(store, yes=False)

    def test_discard_unblocks_committed_history_underneath(self):
        store = self.make_store()
        rel_h, sha_h = self.put_doc(store, "h", "H1\n")
        committed = kd.kd_apply_mutation(
            store, "write", [self.replace(rel_h, sha_h, "H2\n")]
        )
        self.assertEqual(self.read_rel(store, rel_h), "H2\n")
        rel_a, sha_a = self.put_doc(store, "a", "A1\n")
        self.crash_pending(store, "write", [self.replace(rel_a, sha_a, "A2\n")])
        # 门控阻塞新变更
        with self.assertRaises(kd.KdGuardError) as ctx:
            kd.kd_apply_mutation(store, "write", [self.replace(rel_h, _sha_text("H2\n"), "H3\n")])
        self.assertEqual(ctx.exception.code, kd.KD_GUARD_INTERRUPTED_OP)
        # 无 --yes 不改变任何磁盘状态
        before = self.tree(store)
        preview = kd.kd_undo_discard_preview(store, yes=False)
        self.assertTrue(preview["consent_required"])
        self.assertEqual(self.tree(store), before)
        # 有 --yes：放弃 pending，committed 历史触手可及
        discarded = kd.kd_undo_discard_preview(store, yes=True)
        self.assertTrue(discarded["discarded"])
        self.assertEqual(self.read_rel(store, rel_a), "A2\n")
        payload = kd.kd_undo_resolve(store)
        self.assertEqual(payload["resolved"][0]["entry_id"], committed["undo_entry_id"])
        self.assertEqual(payload["resolved"][0]["from_state"], "committed")
        self.assertEqual(self.read_rel(store, rel_h), "H1\n")
        self.assertEqual(self.undo_entry_files(store), [])

    def test_discard_without_pending_raises_not_found(self):
        store = self.make_store()
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_discard_preview(store, yes=False)
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_discard_preview(store, yes=True)


class TestFiveStepRollingUndo(GuardUndoTestCase):
    def test_five_committed_ops_then_five_undo_resolutions(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "roll", "v1\n")
        for index in range(2, 7):
            kd.kd_apply_mutation(store, "write", [self.replace(rel, sha, f"v{index}\n")])
            sha = kd.file_sha256(store.root / rel)
        self.assertEqual(self.read_rel(store, rel), "v6\n")
        self.assertEqual(len(kd.kd_undo_committed_entries(store)), 5)
        expected_versions = [5, 4, 3, 2, 1]
        for step, version in enumerate(expected_versions, 1):
            payload = kd.kd_undo_resolve(store)
            self.assertEqual(payload["status"], "OK")
            self.assertEqual(payload["resolved"][0]["from_state"], "committed")
            self.assertEqual(payload["remaining_committed"], 5 - step)
            self.assertEqual(self.read_rel(store, rel), f"v{version}\n")
        self.assertEqual(self.undo_entry_files(store), [])
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_resolve(store)


class TestCategoryUndoRing(GuardUndoTestCase):
    """C1/AC1：`knowledgedock category set/remove` 进 5 步 undo 环、INTERRUPTED_OP 门控与 --no-undo。"""

    def category_argv(self, store, *rest):
        return ["category", *rest, "--store-dir", str(store.root), "--json"]

    def read_categories(self, store):
        return json.loads(store.categories_path.read_text(encoding="utf-8"))

    def test_set_then_undo_restores_absent_categories_file(self):
        store = self.make_store()
        self.assertFalse(store.categories_path.exists())
        code, out = self.run_main(
            self.category_argv(
                store, "set", "retrieval-and-algorithms", "信息检索与图算法"
            )
        )
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["action"], "set")
        self.assertEqual(payload["undo_state"], "committed")
        committed = kd.kd_undo_committed_entries(store)
        self.assertEqual(len(committed), 1)
        self.assertEqual(committed[0]["op"], "category")
        self.assertEqual(payload["undo_entry_id"], committed[0]["entry_id"])
        record = committed[0]["files"]["categories.json"]
        self.assertIsNone(record["pre_sha"])
        self.assertEqual(
            self.read_categories(store),
            {
                "schema_version": 1,
                "labels": {"retrieval-and-algorithms": "信息检索与图算法"},
            },
        )
        code, out = self.run_main(["undo", "--store-dir", str(store.root), "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["resolved"][0]["op"], "category")
        self.assertFalse(store.categories_path.exists())
        self.assertEqual(self.undo_entry_files(store), [])

    def test_remove_then_undo_restores_labels(self):
        store = self.make_store()
        self.assertEqual(
            self.run_main(
                self.category_argv(store, "set", "llm-engineering", "大模型与 Agent 工程")
            )[0],
            0,
        )
        self.assertEqual(
            self.run_main(self.category_argv(store, "set", "general", "通用"))[0], 0
        )
        code, out = self.run_main(self.category_argv(store, "remove", "general"))
        self.assertEqual(code, 0, out)
        self.assertEqual(
            self.read_categories(store)["labels"],
            {"llm-engineering": "大模型与 Agent 工程"},
        )
        code, out = self.run_main(["undo", "--store-dir", str(store.root), "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(
            self.read_categories(store)["labels"],
            {"llm-engineering": "大模型与 Agent 工程", "general": "通用"},
        )

    def test_category_five_step_rolling_undo_ring(self):
        store = self.make_store()
        for version in range(1, 7):
            code, out = self.run_main(
                self.category_argv(store, "set", "concurrency", f"并发标签 v{version}")
            )
            self.assertEqual(code, 0, out)
        self.assertEqual(len(kd.kd_undo_committed_entries(store)), 5)
        for step, version in enumerate((5, 4, 3, 2, 1), 1):
            payload = kd.kd_undo_resolve(store)
            self.assertEqual(payload["status"], "OK")
            self.assertEqual(payload["resolved"][0]["op"], "category")
            self.assertEqual(payload["remaining_committed"], 5 - step)
            self.assertEqual(
                self.read_categories(store)["labels"]["concurrency"],
                f"并发标签 v{version}",
            )
        self.assertEqual(kd.kd_undo_committed_entries(store), [])
        self.assertEqual(self.undo_entry_files(store), [])
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_resolve(store)

    def test_interrupted_op_gating_and_ignore_flag(self):
        store = self.make_store()
        rel, sha = self.put_doc(store, "doc-a", "A1\n")
        self.crash_pending(store, "write", [self.replace(rel, sha, "A2\n")])
        pending_before = len(self.undo_entry_files(store))
        self.assertEqual(pending_before, 1)

        code, out = self.run_main(
            self.category_argv(store, "set", "general", "通用")
        )
        self.assertEqual(code, 7, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", payload["error"])
        self.assertFalse(store.categories_path.exists())
        self.assertEqual(len(self.undo_entry_files(store)), pending_before)

        code, out = self.run_main(
            self.category_argv(store, "set", "general", "通用", "--ignore-interrupted")
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read_categories(store)["labels"], {"general": "通用"})

        code, out = self.run_main(self.category_argv(store, "remove", "general"))
        self.assertEqual(code, 7, out)
        self.assertIn("INTERRUPTED_OP", json.loads(out)["error"])
        self.assertEqual(self.read_categories(store)["labels"], {"general": "通用"})

        code, out = self.run_main(
            self.category_argv(store, "remove", "general", "--ignore-interrupted")
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read_categories(store)["labels"], {})

    def test_no_undo_skips_ring_entry(self):
        store = self.make_store()
        code, out = self.run_main(
            self.category_argv(store, "set", "general", "通用", "--no-undo")
        )
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertIsNone(payload["undo_entry_id"])
        self.assertIsNone(payload["undo_state"])
        self.assertEqual(kd.kd_undo_committed_entries(store), [])
        self.assertEqual(self.undo_entry_files(store), [])
        self.assertEqual(self.read_categories(store)["labels"], {"general": "通用"})

        code, out = self.run_main(
            self.category_argv(store, "remove", "general", "--no-undo")
        )
        self.assertEqual(code, 0, out)
        self.assertIsNone(json.loads(out)["undo_state"])
        self.assertEqual(self.read_categories(store)["labels"], {})
        with self.assertRaises(kd.KdNotFoundError):
            kd.kd_undo_resolve(store)


if __name__ == "__main__":
    unittest.main()
