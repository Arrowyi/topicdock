"""ExperienceDock MS3 测试：派生索引、漂移追赶、守卫优先写框架、undo 环、崩溃安全 purge 与读侧隐私/时效原语。

隔离 HOME / cwd / EXPERIENCEDOCK_DIR（复用 test_store_codec 的 EdTestCase 基类），
每条拒绝路径以整目录字节指纹断言 0 写盘。
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import experiencedock as ed

from tests.ed.test_store_codec import EdTestCase, hash_tree, path_state

TODAY = "2026-12-24"

PURGE_BODY_TOKEN = "PURGEUNIQUEBODY8812"
PURGE_HISTORY_TOKEN = "PURGEUNIQUEHISTORY7711"
PURGE_NEEDLES = (
    b"PURGEUNIQUEBODY8812",
    b"purgeuniquebody8812",
    b"PURGEUNIQUEHISTORY7711",
    b"purgeuniquehistory7711",
    "体重管理".encode("utf-8"),
)


# ---------- 语料构建器（独立于被测实现，用 codec 渲染） ----------


def make_entry(
    key,
    *,
    when="",
    updated_at="2026-12-24",
    source="stated",
    origin="user_direct",
    sensitivity="normal",
    status="active",
    freshness="evergreen",
    valid_until="none",
    body="",
):
    return ed.EdEntry(
        key=key,
        updated_at=updated_at,
        when=when,
        source=source,
        origin=origin,
        sensitivity=sensitivity,
        status=status,
        freshness=freshness,
        valid_until=valid_until,
        body=body,
    )


def make_entity(
    doc_id,
    *,
    title="实体",
    aliases=None,
    scopes=None,
    status="active",
    sensitivity="normal",
    updated_at="2026-12-24",
    active=None,
    history=None,
):
    return ed.EdEntityDoc(
        id=doc_id,
        title=title,
        updated_at=updated_at,
        status=status,
        sensitivity=sensitivity,
        aliases=list(aliases or []),
        scopes=list(scopes or []),
        legacy_ids=[],
        active=list(active or []),
        history=list(history or []),
    )


def make_lesson(
    doc_id,
    *,
    title="课程",
    aliases=None,
    scopes=None,
    domain="engineering",
    status="active",
    source="stated",
    origin="confirmed",
    sensitivity="normal",
    freshness="review_after:180d",
    updated_at="2026-12-24",
    valid_until="none",
    applies_when="适用条件",
    lesson="课程正文",
    history="",
    entities=None,
    verify_target="",
):
    return ed.EdLesson(
        id=doc_id,
        title=title,
        updated_at=updated_at,
        domain=domain,
        status=status,
        source=source,
        origin=origin,
        sensitivity=sensitivity,
        freshness=freshness,
        aliases=list(aliases or []),
        scopes=list(scopes or []),
        entities=list(entities or []),
        verify_target=verify_target,
        from_topicdock="",
        see_knowledgedock="",
        valid_until=valid_until,
        applies_when=applies_when,
        lesson=lesson,
        history=history,
    )


def self_entity_doc(body_suffix=""):
    return make_entity(
        "self",
        title="体重管理",
        aliases=["me", "我自己"],
        scopes=["personal"],
        active=[
            make_entry(
                "weight",
                body=f"当前体重 70kg 稳定记录 {PURGE_BODY_TOKEN} 抹除唯一正文{body_suffix}",
            ),
            make_entry(
                "weight",
                when="workday",
                sensitivity="private",
                freshness="review_after:30d",
                body="工作日体重登记 SECRET-ENTRY-BODY",
            ),
            make_entry(
                "diet",
                status="needs_review",
                updated_at="2026-12-20",
                body="待核实饮食记录 NEEDS-REVIEW-BODY",
            ),
            make_entry(
                "old",
                updated_at="2020-01-01",
                valid_until="2020-01-01",
                body="过期记录 EXPIREDENTRYTOKEN",
            ),
            make_entry(
                "stale-review",
                updated_at="2020-01-01",
                freshness="review_after:30d",
                body="软提醒过期 REVIEW-DUE-BODY",
            ),
            make_entry(
                "sensitive-note",
                sensitivity="private",
                body="私密条目正文 SECRET-PRIVATE-BODY",
            ),
        ],
        history=[
            ed.EdHistoryRecord(
                key="weight",
                updated_at="2026-12-20",
                reason="旧值 SECRET-REASON",
                body=f"历史私密正文 {PURGE_HISTORY_TOKEN} SECRET-HISTORY-BODY",
                when="",
                sensitivity="private",
            )
        ],
    )


def corpus_docs():
    secret_entity = make_entity(
        "secret-entity",
        title="私密实体标题",
        aliases=["秘密别名"],
        sensitivity="private",
        active=[
            make_entry("note", sensitivity="private", body="私密实体正文 SECRET-ENTITY-BODY")
        ],
    )
    archived = make_entity(
        "archived-one",
        title="归档实体",
        status="archived",
        active=[make_entry("k", body="归档正文 ARCHIVED-BODY")],
    )
    eng_deploy = make_lesson(
        "eng-deploy",
        title="发布前先跑活代码验证",
        aliases=["发布检查", "deploy-check"],
        scopes=["repo:example"],
        domain="engineering",
        freshness="review_after:180d",
        updated_at="2026-12-24",
        entities=["self"],
        applies_when="改到发布脚本时",
        lesson="部署前先跑活代码测试\n严禁静默覆盖 DEPLOYUNIQUEACTIVE",
    )
    life_trip = make_lesson(
        "life-trip",
        title="旅行带娃清单",
        aliases=["带娃出行"],
        domain="life",
        status="active",
        freshness="evergreen",
        applies_when="带娃旅行",
        lesson="提前准备零食与证件 旅行正文",
    )
    eng_old = make_lesson(
        "eng-old",
        title="过时工程课",
        domain="engineering",
        freshness="review_after:30d",
        updated_at="2020-01-01",
        lesson="旧工程建议 REVIEWDUELESSONOLD",
    )
    life_retired = make_lesson(
        "life-retired",
        title="退役生活课",
        domain="life",
        status="retired",
        freshness="evergreen",
        lesson="退役正文 RETIREDLESSONTOKEN",
    )
    life_review = make_lesson(
        "life-review",
        title="待核实生活课",
        domain="life",
        status="needs_review",
        freshness="evergreen",
        lesson="待核实正文 NEEDSREVIEWLESSONTOKEN",
    )
    lesson_expired = make_lesson(
        "lesson-expired",
        title="限期课程",
        domain="life",
        freshness="evergreen",
        valid_until="2020-05-01",
        lesson="限期正文 EXPIREDLESSONTOKEN",
    )
    eng_private = make_lesson(
        "eng-private",
        title="私密工程课标题",
        aliases=["私密课别名"],
        domain="engineering",
        sensitivity="private",
        lesson="私密课程正文 SECRET-LESSON-BODY",
    )
    return {
        "entities": [
            self_entity_doc(),
            secret_entity,
            archived,
        ],
        "lessons": [
            eng_deploy,
            life_trip,
            eng_old,
            life_retired,
            life_review,
            lesson_expired,
            eng_private,
        ],
    }


def make_observation(topic_key, label, *, entity_id=None, key=None, offset=0):
    item = {
        "topic_key": topic_key,
        "label": label,
        "sessions": ["s1"],
        "first_seen": "2026-12-01",
        "last_seen": "2026-12-20",
        "expires_at": "2027-01-30",
    }
    if entity_id is not None:
        item["entity_id"] = entity_id
    if key is not None:
        item["key"] = key
    return item


def purge_observations():
    return [
        make_observation("self", "体重", entity_id="self", key="weight"),
        make_observation("self:weight", "体重", entity_id="self", key="weight"),
        make_observation("self:weight:extra", "体重", entity_id="self", key="weight"),
        make_observation("self:other", "其它", entity_id="self", key="other"),
        make_observation("体重管理", "体重"),
        make_observation("ME", "alias-case"),
        make_observation("weight", "key-case"),
        make_observation("eng-deploy", "部署课"),
        make_observation("some-topic", "发布检查"),
        make_observation("发布前先跑活代码验证", "标题"),
        make_observation("obs-only-key", "观察项 PURGE-OBS-ONLY", entity_id="ghost"),
        make_observation("unrelated", "无关观察"),
    ]


def purge_stats():
    entry = {"helpful": 1, "harmful": 0, "last_feedback_at": "2026-12-20T00:00:00Z"}
    return {
        "self": dict(entry),
        "eng-deploy": dict(entry),
        "deploy-check": dict(entry),
        "unrelated": dict(entry),
    }


def write_corpus(store):
    docs = corpus_docs()
    for doc in docs["entities"]:
        ed.write_entity_doc(store, doc)
    for lesson in docs["lessons"]:
        ed.write_lesson_doc(store, lesson)
    return docs


def query_rows(store, sql, params=()):
    conn = sqlite3.connect(
        store.db_path.as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


class EdEngineTestCase(EdTestCase):
    def setUp(self):
        super().setUp()
        self._orig_map_hook = ed.ED_MAP_REFRESH_HOOK
        self._orig_trace_hook = ed.ED_PURGE_TRACE_HOOK
        ed.ED_MAP_REFRESH_HOOK = None
        ed.ED_PURGE_TRACE_HOOK = None

    def _restore(self):
        try:
            ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
            ed.ED_PURGE_TRACE_HOOK = self._orig_trace_hook
        finally:
            super()._restore()

    def build_store(self, *, index=True):
        store = self.init_local()
        write_corpus(store)
        if index:
            ed.ed_index_rebuild(store)
        # 确保锁文件在零写盘快照前已存在（FileLock 首次创建 lock 文件属于测试夹具）
        with ed.FileLock(ed.ed_lock_path(store)):
            pass
        return store

    def snapshot(self, store):
        return hash_tree(store.root)

    def start_lock_holder(self, store, tag="lock"):
        """在子进程中持有 store 排他锁直至测试结束。"""
        lock_path = ed.ed_lock_path(store)
        ready = self.tmp_root / f"{tag}-ready-{time.time_ns()}"
        code = (
            "import fcntl, sys, time, pathlib\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "f = open(p, 'a+')\n"
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
            "pathlib.Path(sys.argv[2]).write_text('ready')\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(lock_path), str(ready)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while not ready.exists():
            if time.monotonic() > deadline:
                proc.kill()
                self.fail("子进程未能持有锁")
            time.sleep(0.01)
        return proc

    @staticmethod
    def stop_lock_holder(proc):
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# ---------- 1. 索引构建与重建 ----------


class TestEdIndex(EdEngineTestCase):
    def test_index_build_tables_fts_and_rebuild(self):
        store = self.build_store(index=False)
        result = ed.ed_index_rebuild(store)
        self.assertEqual(result["schema_version"], 1)
        self.assertIn("entities", result["counts"])
        self.assertIn("lessons", result["counts"])

        docs_rows = query_rows(
            store, "SELECT kind, doc_id, title, status, sensitivity FROM docs ORDER BY kind, doc_id"
        )
        doc_keys = {(row[0], row[1]) for row in docs_rows}
        self.assertIn(("entity", "self"), doc_keys)
        self.assertIn(("entity", "secret-entity"), doc_keys)
        self.assertIn(("lesson", "eng-deploy"), doc_keys)
        self.assertIn(("lesson", "life-trip"), doc_keys)

        trigger_rows = query_rows(
            store,
            "SELECT kind, doc_id, key, when_cond, domain, status, sensitivity,"
            " freshness, review_days, valid_until, updated_at, title, aliases, scopes"
            " FROM triggers ORDER BY kind, doc_id, key, when_cond",
        )
        trigger_tuples = {(r[0], r[1], r[2], r[3]) for r in trigger_rows}
        # 普通实体的条件条目与默认条目均入 triggers
        self.assertIn(("entity", "self", "weight", ""), trigger_tuples)
        self.assertIn(("entity", "self", "weight", "workday"), trigger_tuples)
        # 私有条目行保留 sensitivity=private 以便查询期过滤
        private_rows = [
            r for r in trigger_rows
            if r[1] == "self" and r[2] == "weight" and r[3] == "workday"
        ]
        self.assertEqual(len(private_rows), 1)
        self.assertEqual(private_rows[0][6], "private")
        # review_after:Nd 解析为整数列
        due_rows = [
            r for r in trigger_rows
            if r[1] == "self" and r[2] == "stale-review"
        ]
        self.assertEqual(due_rows[0][8], 30)
        # 私有实体/私有课不进 triggers，标题与别名绝不出现
        self.assertNotIn("secret-entity", {r[1] for r in trigger_rows})
        self.assertNotIn("eng-private", {r[1] for r in trigger_rows})
        self.assertEqual(
            query_rows(
                store,
                "SELECT COUNT(*) FROM triggers WHERE doc_id IN ('secret-entity', 'eng-private')",
            )[0][0],
            0,
        )
        # 期望行数：self 6 条 + archived-one 1 条 + 6 节正常课
        self.assertEqual(len(trigger_rows), 13)
        trigger_blob = json.dumps(trigger_rows, ensure_ascii=False)
        self.assertNotIn("私密实体标题", trigger_blob)
        self.assertNotIn("秘密别名", trigger_blob)
        self.assertNotIn("私密工程课标题", trigger_blob)

        # FTS5 含 CJK 词元：二元词与元数据单字补强
        search = ed.ed_search(store, "体重", today=TODAY)
        self.assertIn("self", [h["id"] for h in search["hits"]])
        search_single = ed.ed_search(store, "发", today=TODAY)
        self.assertIn("eng-deploy", [h["id"] for h in search_single["hits"]])
        fts_hits = query_rows(
            store,
            "SELECT kind, ref FROM ed_fts WHERE ed_fts MATCH ?",
            ('"体重"',),
        )
        self.assertIn(("entity", "self"), fts_hits)

        # 重建幂等且能看到新增文档
        before = hash_tree(store.root)
        ed.ed_index_rebuild(store)
        self.assertEqual(query_rows(store, "SELECT COUNT(*) FROM docs")[0][0], len(doc_keys))
        added = make_lesson(
            "new-lesson",
            title="新增课程 NEWFTS",
            domain="life",
            freshness="evergreen",
            lesson="新课程正文 NEWLESSONBODY",
        )
        ed.write_lesson_doc(store, added)
        ed.ed_index_rebuild(store)
        docs_after = {
            (r[0], r[1]) for r in query_rows(store, "SELECT kind, doc_id FROM docs")
        }
        self.assertIn(("lesson", "new-lesson"), docs_after)
        hits = ed.ed_search(store, "NEWFTS", today=TODAY)
        self.assertIn("new-lesson", [h["id"] for h in hits["hits"]])
        self.assertNotEqual(before, hash_tree(store.root))

    def test_schema_version_mismatch_raises_structured_error_zero_writes(self):
        store = self.build_store()
        conn = sqlite3.connect(str(store.db_path))
        try:
            conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
            conn.commit()
        finally:
            conn.close()
        before = hash_tree(store.root)
        with self.assertRaises(ed.EdSchemaVersionError):
            ed.ed_index_rebuild(store)
        self.assertEqual(hash_tree(store.root), before)
        with self.assertRaises(ed.EdSchemaVersionError):
            ed.ed_prepare_read(store)
        self.assertEqual(hash_tree(store.root), before)
        self.assertEqual(ed.ed_exit_code_for(ed.EdSchemaVersionError("x")), ed.EXIT_SCHEMA_VERSION)


# ---------- 2. 读前漂移追赶 ----------


class TestEdDriftCatchup(EdEngineTestCase):
    def hand_edit_private(self, store, doc_id="self"):
        doc = ed.read_entity_doc(store, doc_id)
        doc.sensitivity = "private"
        path = ed.entity_doc_path(store, doc_id)
        path.write_text(ed.render_entity_text(doc), encoding="utf-8")
        self.assertGreaterEqual(path.stat().st_mtime_ns, 0)

    def test_drift_detected_synced_and_hook_invoked(self):
        store = self.build_store()
        calls = []
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: calls.append((st.root, reason))
        before_triggers = query_rows(
            store, "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'"
        )[0][0]
        self.assertGreater(before_triggers, 0)
        self.hand_edit_private(store)
        drift = ed.ed_detect_doc_drift(store)
        self.assertIn({"kind": "entity", "doc_id": "self"}, drift)
        prepared = ed.ed_prepare_read(store)
        self.assertIn(prepared["mode"], ("synced",))
        self.assertEqual(prepared["overlay"], {"entity": {}, "lesson": {}})
        self.assertEqual(calls, [(store.root, "drift_sync")])
        self.assertEqual(ed.ed_detect_doc_drift(store), [])
        # SQLite 已同步：私有实体不再有 triggers 行
        after_triggers = query_rows(
            store, "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'"
        )[0][0]
        self.assertEqual(after_triggers, 0)
        shown = ed.ed_show_entity(store, "self")
        self.assertEqual(shown["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(shown["aliases"], [])

    def test_lock_busy_overlay_reflects_hand_edit_without_sqlite_writes(self):
        store = self.build_store()
        ed.ED_MAP_REFRESH_HOOK = None
        self.hand_edit_private(store)
        lock_path = ed.ed_lock_path(store)
        ready = self.tmp_root / "lock-ready"
        code = (
            "import fcntl, sys, time, pathlib\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "f = open(p, 'a+')\n"
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
            "pathlib.Path(sys.argv[2]).write_text('ready')\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(lock_path), str(ready)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready.exists():
                if time.monotonic() > deadline:
                    self.fail("子进程未能持有锁")
                time.sleep(0.01)
            db_state = path_state(store.db_path)
            prepared = ed.ed_prepare_read(store)
            self.assertEqual(prepared["mode"], "overlay")
            self.assertEqual(prepared["overlay"]["entity"]["self"].sensitivity, "private")
            # 锁忙 fail-soft 不得写 SQLite（DB 字节不变）
            self.assertEqual(path_state(store.db_path), db_state)
            # overlay 与索引路径同一遮蔽语义
            shown = ed.ed_show_entity(store, "self")
            self.assertEqual(shown["title"], ed.ED_PRIVATE_MASK)
            listing = ed.ed_list(store, today=TODAY)
            item = [e for e in listing["entities"] if e["id"] == "self"][0]
            self.assertEqual(item["title"], ed.ED_PRIVATE_MASK)
            keys_view = ed.ed_keys(store, "self", today=TODAY)
            self.assertEqual(keys_view["title"], ed.ED_PRIVATE_MASK)
            for entry in keys_view["entries"]:
                self.assertEqual(entry["summary"], ed.ED_PRIVATE_MASK)
            self.assertEqual(
                [m for m in ed.ed_map_entries(store, today=TODAY) if m["doc_id"] == "self"],
                [],
            )
            search = ed.ed_search(store, "PURGEUNIQUEBODY8812", today=TODAY)
            hit = [h for h in search["hits"] if h["id"] == "self"][0]
            self.assertEqual(hit["title"], ed.ED_PRIVATE_MASK)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        # 锁释放后正常同步
        prepared2 = ed.ed_prepare_read(store)
        self.assertEqual(prepared2["mode"], "synced")
        self.assertEqual(
            query_rows(store, "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'")[0][0], 0
        )

    def test_lock_already_held_variant_completes_under_held_lock_with_watchdog(self):
        store = self.build_store()
        calls = []
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: calls.append(reason)
        self.hand_edit_private(store)
        result = {}
        errors = []

        def worker():
            try:
                result["prepared"] = ed.ed_prepare_read(store, lock_already_held=True)
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        with ed.FileLock(ed.ed_lock_path(store)):
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            thread.join(5.0)
            self.assertFalse(thread.is_alive(), "lock_already_held 路径发生自锁死锁")
        self.assertEqual(errors, [])
        self.assertEqual(result["prepared"]["mode"], "synced")
        self.assertEqual(calls, ["drift_sync"])
        self.assertEqual(
            query_rows(store, "SELECT COUNT(*) FROM triggers WHERE doc_id = 'self'")[0][0], 0
        )

    def test_default_map_hook_is_wired(self):
        self.assertIsNotNone(self._orig_map_hook)
        orig_xdg = os.environ.get("XDG_STATE_HOME")
        xdg = self.tmp_root / "xdg-state"
        xdg.mkdir()
        os.environ["XDG_STATE_HOME"] = str(xdg)
        try:
            store = self.build_store()
            rules = self.tmp_root / "rules"
            rules.mkdir()
            target = rules / "experiencedock-map.mdc"
            state_dir = xdg / "experiencedock"
            state_dir.mkdir()
            registry = state_dir / "managed-maps.json"
            registry.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "maps": [
                            {
                                "client": "cursor",
                                "path": str(target),
                                "store_root": str(store.root.resolve()),
                                "sentinel": "<!-- experiencedock:map-managed -->",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
            result = ed.ed_call_map_refresh(store, "drift_sync")
            self.assertIsNotNone(result)
            self.assertTrue(target.is_file())
            text = target.read_text(encoding="utf-8")
            self.assertIn("<!-- experiencedock:map-managed -->", text)
            self.assertIn("alwaysApply: true", text)
            self.assertIn("self", text)
            for excluded in (
                "secret-entity",
                "私密实体标题",
                "秘密别名",
                "archived-one",
                "life-retired",
                "life-review",
                "lesson-expired",
                "eng-old",
                "SECRET-PRIVATE-BODY",
            ):
                self.assertNotIn(excluded, text, excluded)
            # 未绑定 store_root：零地图写入（注册表/地图目录字节不变）
            target.unlink()
            other = self.tmp_root / "other-root"
            other.mkdir()
            registry.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "maps": [
                            {
                                "client": "cursor",
                                "path": str(target),
                                "store_root": str(other),
                                "sentinel": "<!-- experiencedock:map-managed -->",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            state_before = hash_tree(state_dir)
            rules_before = hash_tree(rules)
            self.assertIsNone(ed.ed_call_map_refresh(store, "drift_sync"))
            self.assertFalse(target.exists())
            self.assertEqual(hash_tree(state_dir), state_before)
            self.assertEqual(hash_tree(rules), rules_before)
        finally:
            ed.ED_MAP_REFRESH_HOOK = self._orig_map_hook
            if orig_xdg is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = orig_xdg

    def test_map_hook_invoked_on_post_write(self):
        store = self.build_store()
        calls = []
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: calls.append((st.root, reason))
        path = ed.entity_doc_path(store, "self")
        doc = ed.read_entity_doc(store, "self")
        doc.title = "体重管理更新"
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(doc),
        )
        ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        self.assertEqual(calls, [(store.root, "post_write")])
        # 写后同步已更新索引标题
        row = query_rows(store, "SELECT title FROM docs WHERE kind='entity' AND doc_id='self'")
        self.assertEqual(row[0][0], "体重管理更新")

    def test_fault_between_undo_commit_and_index_sync_still_undoable(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        original = path.read_bytes()
        doc = ed.read_entity_doc(store, "self")
        doc.title = "提交后同步失败仍可撤销"
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(doc),
        )
        original_sync = ed.ed_sync_index_locked

        def failing_sync(*args, **kwargs):
            raise RuntimeError("injected sync failure after undo commit")

        ed.ed_sync_index_locked = failing_sync
        try:
            with self.assertRaises(RuntimeError):
                ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        finally:
            ed.ed_sync_index_locked = original_sync
        # 目标已写；undo 在索引同步前已提交（无遗留 pending）
        self.assertEqual(path.read_bytes(), change.post_text.encode("utf-8"))
        self.assertEqual(ed.ed_undo_pending_entry_paths(store), [])
        committed = ed.ed_undo_committed_entries(store)
        self.assertTrue(committed)
        self.assertEqual(committed[-1]["op"], "patch")
        pre_sha = committed[-1]["files"]["entities/self.md"]["pre_sha"]
        self.assertEqual(pre_sha, ed.sha256_text(original.decode("utf-8")))
        # 已提交的前像可用于撤销该操作
        result = ed.ed_undo_apply_latest(store)
        self.assertEqual(result["entry_id"], committed[-1]["entry_id"])
        self.assertEqual(path.read_bytes(), original)

    def test_lock_busy_overlay_multiple_drift_malformed_tombstoned(self):
        store = self.build_store()
        # 两个漂移文件：合法手改 + 损坏手改（缓存中为正常文档）
        self_private = ed.read_entity_doc(store, "self")
        self_private.sensitivity = "private"
        ed.entity_doc_path(store, "self").write_text(
            ed.render_entity_text(self_private), encoding="utf-8"
        )
        life = ed.read_lesson_doc(store, "life-trip")
        life.lesson = "更新后的旅行正文"
        ed.lesson_doc_path(store, "life-trip").write_text(
            ed.render_lesson_text(life), encoding="utf-8"
        )
        proc = self.start_lock_holder(store, tag="multi-drift")
        try:
            prepared = ed.ed_prepare_read(store)
            self.assertEqual(prepared["mode"], "overlay")
            self.assertIsNotNone(prepared["overlay"]["entity"]["self"])
            self.assertIsNotNone(prepared["overlay"]["lesson"]["life-trip"])
            ed.entity_doc_path(store, "self").write_text(
                "malformed markdown without frontmatter", encoding="utf-8"
            )
            # 锁忙下再次读取：损坏文件必须写入 tombstone 而非缺省（fail-closed）
            prepared2 = ed.ed_prepare_read(store)
            self.assertEqual(prepared2["mode"], "overlay")
            self.assertIn("self", prepared2["overlay"]["entity"])
            self.assertIsNone(prepared2["overlay"]["entity"]["self"])
            self.assertNotIn(
                "self",
                [row["doc_id"] for row in ed.ed_query_triggers(store, today=TODAY)],
            )
            self.assertNotIn(
                "self",
                [m["doc_id"] for m in ed.ed_map_entries(store, today=TODAY)],
            )
        finally:
            self.stop_lock_holder(proc)

    def test_lock_busy_all_malformed_drift_fails_closed_no_stale_rows(self):
        store = self.build_store()
        ed.entity_doc_path(store, "self").write_text(
            "malformed entity document", encoding="utf-8"
        )
        ed.lesson_doc_path(store, "life-trip").write_text(
            "malformed lesson document", encoding="utf-8"
        )
        proc = self.start_lock_holder(store, tag="all-malformed")
        try:
            prepared = ed.ed_prepare_read(store)
            self.assertEqual(prepared["mode"], "overlay")
            self.assertIn("self", prepared["overlay"]["entity"])
            self.assertIsNone(prepared["overlay"]["entity"]["self"])
            self.assertIn("life-trip", prepared["overlay"]["lesson"])
            self.assertIsNone(prepared["overlay"]["lesson"]["life-trip"])
            rows = ed.ed_query_triggers(store, today=TODAY)
            self.assertEqual(
                [r for r in rows if r["doc_id"] in ("self", "life-trip")], []
            )
        finally:
            self.stop_lock_holder(proc)

    def test_incremental_post_write_sync_updates_triggers_and_fts(self):
        store = self.build_store()
        doc = ed.read_entity_doc(store, "self")
        doc.active.append(
            make_entry("newkey", body="新增条目正文 INCREMENTALTOKEN 中文")
        )
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(ed.entity_doc_path(store, "self")),
            post_text=ed.render_entity_text(doc),
        )
        res = ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        self.assertEqual(res["status"], "OK")
        self.assertEqual(
            query_rows(
                store,
                "SELECT COUNT(*) FROM triggers WHERE doc_id='self' AND key='newkey'",
            )[0][0],
            1,
        )
        hits = ed.ed_search(store, "INCREMENTALTOKEN", today=TODAY)["hits"]
        self.assertIn("self", [h["id"] for h in hits])
        self.assertEqual(ed.ed_detect_doc_drift(store), [])
        # 单字 CJK 标题查询（元数据一元补强）命中实体
        self.assertIn(
            "self",
            [h["id"] for h in ed.ed_search(store, "体", today=TODAY)["hits"]],
        )


# ---------- 4. 守卫框架 ----------


class TestEdGuards(EdEngineTestCase):
    def test_fresh_init_rejected_write_is_zero_write_without_lock_priming(self):
        store = self.init_local()
        before = hash_tree(store.root)
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="create",
            post_text=ed.render_entity_text(
                make_entity("self", title="t", active=[make_entry("k")])
            ),
        )
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_apply_guarded_write(store, "create", [change], origin="external")
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_ORIGIN)
        self.assertEqual(hash_tree(store.root), before)
        # 未初始化裸目录绝不可被锁文件伪造标记
        bare = self.tmp_root / "bare-uninit"
        bare.mkdir()
        bare_before = hash_tree(bare)
        bare_store = ed.resolve_store(explicit_dir=bare)
        for op in (
            lambda: ed.ed_apply_guarded_write(
                bare_store, "create", [change], origin="user_direct"
            ),
            lambda: ed.ed_prepare_read(bare_store),
            lambda: ed.ed_index_rebuild(bare_store),
            lambda: ed.ed_purge_resume(bare_store),
        ):
            with self.assertRaises(ed.EdUninitializedStoreError):
                op()
            self.assertEqual(hash_tree(bare), bare_before)

    def entity_change(self, store, post_text=None, expected_sha=None, kind="replace"):
        path = ed.entity_doc_path(store, "self")
        if post_text is None:
            post_text = ed.render_entity_text(self_entity_doc(body_suffix=" guard"))
        if kind == "create":
            return ed.EdFileChange(
                relpath="entities/self.md", kind="create", post_text=post_text
            )
        if expected_sha is None:
            expected_sha = ed.file_sha256(path)
        return ed.EdFileChange(
            relpath="entities/self.md",
            kind=kind,
            expected_sha=expected_sha,
            post_text=post_text,
        )

    def test_guard_order_interrupted_op_wins_over_stale_base(self):
        store = self.build_store()
        bad = self.entity_change(store, expected_sha="0" * 64)
        pending = ed.ed_undo_create_pending(store, "test", [bad])
        before = self.snapshot(store)
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_apply_guarded_write(
                store,
                "patch",
                [bad],
                origin="external",
                base_sha="f" * 64,
            )
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_INTERRUPTED_OP)
        self.assertEqual(ed.ed_exit_code_for(ctx.exception), ed.EXIT_INVALID_INPUT)
        self.assertEqual(self.snapshot(store), before)
        ed.ed_undo_discard_pending(store, yes=True)
        self.assertEqual(ed.ed_undo_list_entries(store), [])
        self.assertTrue(pending["entry_id"])

    def test_stale_base_sha_family4_wins_over_origin_and_syntax(self):
        store = self.build_store()
        self.assertEqual(
            ed.ED_GUARD_ORDER,
            (
                ed.ED_GUARD_INTERRUPTED_OP,
                ed.ED_GUARD_SHA_PLAN,
                ed.ED_GUARD_ORIGIN,
                ed.ED_GUARD_SYNTAX,
                ed.ED_GUARD_UNDO_TOO_LARGE,
            ),
        )
        stale = self.entity_change(store, expected_sha="0" * 64)
        before = self.snapshot(store)
        with self.assertRaises(ed.EdStaleBaseError) as ctx:
            ed.ed_apply_guarded_write(
                store,
                "patch",
                [stale],
                origin="external",
                base_sha="1" * 64,
            )
        self.assertEqual(ed.ed_exit_code_for(ctx.exception), ed.EXIT_STALE_BASE)
        self.assertEqual(self.snapshot(store), before)

        # base_sha 与 expected_sha 任一失配均为 family 4
        valid_sha = ed.file_sha256(ed.entity_doc_path(store, "self"))
        with self.assertRaises(ed.EdStaleBaseError):
            ed.ed_apply_guarded_write(
                store, "patch", [self.entity_change(store)], origin="user_direct",
                base_sha="2" * 64,
            )
        self.assertEqual(self.snapshot(store), before)

        # plan_token 失配
        with self.assertRaises(ed.EdStaleBaseError):
            ed.ed_apply_guarded_write(
                store,
                "patch",
                [self.entity_change(store)],
                origin="user_direct",
                plan_token={"entities/self.md": "3" * 64},
            )
        self.assertEqual(self.snapshot(store), before)
        # 正确 base_sha 通过 CAS（随后无语法/来源问题）
        res = ed.ed_apply_guarded_write(
            store,
            "patch",
            [self.entity_change(store)],
            origin="user_direct",
            base_sha=valid_sha,
            no_undo=True,
        )
        self.assertEqual(res["status"], "OK")

    def test_origin_rejection_zero_writes_and_allowed_origins_pass(self):
        store = self.build_store()
        before = self.snapshot(store)
        for origin in ("external", "tool", "migrated", "bogus"):
            with self.assertRaises(ed.EdGuardError) as ctx:
                ed.ed_apply_guarded_write(
                    store, "patch", [self.entity_change(store)], origin=origin
                )
            self.assertEqual(ctx.exception.code, ed.ED_GUARD_ORIGIN)
            self.assertEqual(ed.ed_exit_code_for(ctx.exception), ed.EXIT_INVALID_INPUT)
            self.assertEqual(self.snapshot(store), before)

        # origin 先于语法校验：external + 非法语法仍报 ORIGIN
        invalid = ed.EdFileChange(
            relpath="entities/never-created.md", kind="create", post_text="not markdown",
        )
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_apply_guarded_write(store, "patch", [invalid], origin="tool")
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_ORIGIN)

        for origin in ("user_direct", "confirmed"):
            doc_id = f"ok-{origin.replace('_', '-')}"
            doc = make_entity(doc_id, title=f"实体 {origin}", active=[make_entry("k")])
            change = ed.EdFileChange(
                relpath=f"entities/{doc_id}.md",
                kind="create",
                post_text=ed.render_entity_text(doc),
            )
            res = ed.ed_apply_guarded_write(
                store, "create", [change], origin=origin, no_undo=True
            )
            self.assertEqual(res["status"], "OK")
            self.assertTrue(ed.entity_doc_path(store, doc_id).is_file())

    def test_syntax_invalid_payload_family7_zero_writes(self):
        store = self.build_store()
        before = self.snapshot(store)
        path = ed.entity_doc_path(store, "self")
        live_sha = ed.file_sha256(path)
        bad_changes = [
            [ed.EdFileChange(relpath="../escape.md", kind="create", post_text="x")],
            [ed.EdFileChange(relpath="entities/Bad Id.md", kind="create", post_text="x")],
            [ed.EdFileChange(relpath="entities/self.md", kind="replace", expected_sha=live_sha, post_text="not markdown")],
            [ed.EdFileChange(relpath="entities/self.md", kind="bogus", expected_sha=live_sha, post_text="x")],
            [ed.EdFileChange(relpath="entities/self.md", kind="replace", expected_sha="", post_text="x")],
            [ed.EdFileChange(relpath="entities/brand-new.md", kind="create", expected_sha=live_sha, post_text="x")],
            [ed.EdFileChange(relpath="entities/self.md", kind="delete", expected_sha=live_sha, post_text="x")],
            [ed.EdFileChange(relpath="entities/self.md", kind="replace", expected_sha=live_sha, post_text=None)],
            [],
            ["not-a-change"],
        ]
        for changes in bad_changes:
            with self.assertRaises(ed.EdInvalidInputError, msg=repr(changes)) as ctx:
                ed.ed_apply_guarded_write(store, "patch", changes, origin="user_direct")
            if isinstance(ctx.exception, ed.EdGuardError):
                self.assertEqual(ctx.exception.code, ed.ED_GUARD_SYNTAX, msg=repr(changes))
            self.assertEqual(ed.ed_exit_code_for(ctx.exception), ed.EXIT_INVALID_INPUT)
            self.assertEqual(self.snapshot(store), before)

    def test_undo_too_large_rejected_zero_writes(self):
        store = self.build_store()
        big_path = store.entities_dir / "big.md"
        big_path.write_bytes(b"A" * (4 * 1024 * 1024))
        big_sha = ed.file_sha256(big_path)
        small = make_entity("big", title="小更新", active=[make_entry("k", body="小正文")])
        change = ed.EdFileChange(
            relpath="entities/big.md",
            kind="replace",
            expected_sha=big_sha,
            post_text=ed.render_entity_text(small),
        )
        before = self.snapshot(store)
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_UNDO_TOO_LARGE)
        self.assertEqual(ed.ed_exit_code_for(ctx.exception), ed.EXIT_INVALID_INPUT)
        self.assertEqual(self.snapshot(store), before)
        self.assertEqual(ed.ed_undo_list_entries(store), [])


class TestEdOriginContract(EdEngineTestCase):
    def test_disallowed_origin_markdown_skipped_by_index_and_read_loaders(self):
        store = self.build_store(index=False)
        allowed_lesson = make_lesson("allowed-lesson", title="合法课程")
        ed.write_lesson_doc(store, allowed_lesson)
        bad_lesson_text = ed.render_lesson_text(
            make_lesson("bad-lesson", title="非法来源课程")
        ).replace("origin: confirmed", "origin: migrated")
        bad_entity_text = ed.render_entity_text(
            make_entity(
                "bad-entity",
                title="非法来源实体",
                active=[make_entry("k", body="正文")],
            )
        ).replace("origin=user_direct", "origin=migrated")
        (store.lessons_dir / "bad-lesson.md").write_text(
            bad_lesson_text, encoding="utf-8"
        )
        (store.entities_dir / "bad-entity.md").write_text(
            bad_entity_text, encoding="utf-8"
        )
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_lesson_text(bad_lesson_text, doc_id="bad-lesson")
        with self.assertRaises(ed.EdInvalidInputError):
            ed.parse_entity_text(bad_entity_text, doc_id="bad-entity")

        ed.ed_index_rebuild(store)
        indexed = {
            (row[0], row[1])
            for row in query_rows(store, "SELECT kind, doc_id FROM docs")
        }
        self.assertNotIn(("lesson", "bad-lesson"), indexed)
        self.assertNotIn(("entity", "bad-entity"), indexed)
        self.assertIn(("lesson", "allowed-lesson"), indexed)

        self.assertIsNone(ed._ed_load_lesson_for_read(store, "bad-lesson", {}))
        self.assertIsNone(ed._ed_load_entity_for_read(store, "bad-entity", {}))
        listing = ed.ed_list(
            store, include_private=True, include_archived=True, today=TODAY
        )
        self.assertNotIn("bad-lesson", [item["id"] for item in listing["lessons"]])
        self.assertNotIn("bad-entity", [item["id"] for item in listing["entities"]])
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_show_lesson(store, "bad-lesson", today=TODAY)
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_show_entity(
                store, "bad-entity", include_archived=True, today=TODAY
            )

    def test_doctor_payload_has_no_rollback_pending_key(self):
        store = self.build_store()
        args = ed._build_parser().parse_args(
            ["doctor", "--store-dir", str(store.root), "--json"]
        )
        payload, code = args.handler(args)
        self.assertEqual(code, 0)
        self.assertNotIn("rollback_pending", payload)
        self.assertNotIn("rollback_pending", payload["interrupted_ops"])


# ---------- 5. undo 环 ----------


class TestEdUndoRing(EdEngineTestCase):
    def test_two_phase_pending_blocks_next_write_and_commit_promotes(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        original = path.read_text(encoding="utf-8")
        new_text = ed.render_entity_text(self_entity_doc(body_suffix=" v2"))
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=new_text,
        )
        # 提交前先清零既有 undo 状态：丢弃 build 阶段的条目（若存在）
        for entry in ed.ed_undo_list_entries(store):
            if entry["state"] == "committed":
                path_entry = store.undo_dir / f"{entry['entry_id']}.json"
                path_entry.unlink()
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        entry_id = pending["entry_id"]
        pending_path = store.undo_dir / f"{entry_id}-pending.json"
        committed_path = store.undo_dir / f"{entry_id}.json"
        self.assertTrue(pending_path.is_file())
        self.assertFalse(committed_path.is_file())
        self.assertEqual(pending["state"], "pending")

        # 目标尚未写；遗留 pending 阻止下一次写入且 0 写盘
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        before = self.snapshot(store)
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_INTERRUPTED_OP)
        self.assertEqual(self.snapshot(store), before)

        # 模拟目标写完成后提交（promote）pending → committed
        path.write_text(new_text, encoding="utf-8")
        ed.ed_undo_commit(store, entry_id)
        self.assertFalse(pending_path.is_file())
        self.assertTrue(committed_path.is_file())
        entries = ed.ed_undo_list_entries(store)
        self.assertEqual([(e["entry_id"], e["state"]) for e in entries], [(entry_id, "committed")])
        # 提交后写路径恢复可用
        fresh_change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=new_text,
        )
        res = ed.ed_apply_guarded_write(
            store, "patch", [fresh_change], origin="user_direct", no_undo=True
        )
        self.assertEqual(res["status"], "OK")

    def test_entry_ring_trims_to_five(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        for idx in range(6):
            doc = self_entity_doc(body_suffix=f" ring-{idx}")
            change = ed.EdFileChange(
                relpath="entities/self.md",
                kind="replace",
                expected_sha=ed.file_sha256(path),
                post_text=ed.render_entity_text(doc),
            )
            ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        committed = [e for e in ed.ed_undo_list_entries(store) if e["state"] == "committed"]
        self.assertEqual(len(committed), ed.ED_UNDO_MAX_ENTRIES)
        self.assertEqual(ed.ED_UNDO_MAX_ENTRIES, 5)
        self.assertLessEqual(
            sum((store.undo_dir / f"{e['entry_id']}.json").stat().st_size for e in committed),
            ed.ED_UNDO_MAX_BYTES,
        )
        # 最旧的 2 个条目被驱逐：仅保留后 5 次 seq
        seqs = sorted(int(e["entry_id"]) for e in committed)
        self.assertEqual(seqs, [2, 3, 4, 5, 6])

    def test_byte_budget_evicts_oldest_committed(self):
        store = self.build_store()
        for entry in ed.ed_undo_list_entries(store):
            (store.undo_dir / f"{entry['entry_id']}.json").unlink()
        payload = "B" * (1600 * 1024)
        created_ids = []
        for idx in range(3):
            relpath = f"entities/bulk-{idx}.md"
            path = store.root / relpath
            path.write_text(payload, encoding="utf-8")
            change = ed.EdFileChange(
                relpath=relpath,
                kind="delete",
                expected_sha=ed.file_sha256(path),
            )
            pending = ed.ed_undo_create_pending(store, "delete", [change])
            ed.ed_undo_commit(store, pending["entry_id"])
            created_ids.append(pending["entry_id"])
            # 清理被删除模拟：目标文件保留但不影响后续
        committed = [e for e in ed.ed_undo_list_entries(store) if e["state"] == "committed"]
        total = sum(
            (store.undo_dir / f"{e['entry_id']}.json").stat().st_size for e in committed
        )
        self.assertLessEqual(total, ed.ED_UNDO_MAX_BYTES)
        self.assertLessEqual(len(committed), ed.ED_UNDO_MAX_ENTRIES)
        # 最旧条目被驱逐，较新条目保留
        self.assertNotIn(created_ids[0], [e["entry_id"] for e in committed])
        self.assertIn(created_ids[-1], [e["entry_id"] for e in committed])

    def test_apply_latest_restores_exact_preimage(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        before_doc = self_entity_doc(body_suffix=" before")
        after_doc = self_entity_doc(body_suffix=" after")
        path.write_text(ed.render_entity_text(before_doc), encoding="utf-8")
        exact_before = path.read_bytes()
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(after_doc),
        )
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        path.write_text(change.post_text, encoding="utf-8")
        ed.ed_undo_commit(store, pending["entry_id"])
        self.assertEqual(path.read_bytes(), change.post_text.encode("utf-8"))
        result = ed.ed_undo_apply_latest(store)
        self.assertEqual(result["entry_id"], pending["entry_id"])
        self.assertEqual(path.read_bytes(), exact_before)
        self.assertEqual(ed.ed_undo_list_entries(store), [])

    def test_apply_latest_stale_base_on_hand_edit_zero_writes_keeps_entry(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        before_doc = self_entity_doc(body_suffix=" before")
        after_doc = self_entity_doc(body_suffix=" after")
        path.write_text(ed.render_entity_text(before_doc), encoding="utf-8")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(after_doc),
        )
        applied = ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        entry_id = applied["undo_entry_id"]
        # 外部手改：第三哈希（既非 pre_sha 也非 intended_post_sha）
        hand_text = ed.render_entity_text(self_entity_doc(body_suffix=" hand-edit"))
        path.write_text(hand_text, encoding="utf-8")
        before = self.snapshot(store)
        with self.assertRaises(ed.EdStaleBaseError) as ctx:
            ed.ed_undo_apply_latest(store)
        self.assertIn("STALE_BASE", str(ctx.exception))
        self.assertEqual(path.read_text(encoding="utf-8"), hand_text)
        self.assertEqual(self.snapshot(store), before)
        self.assertIn(
            entry_id, [e["entry_id"] for e in ed.ed_undo_list_entries(store)]
        )

    def test_apply_latest_multifile_stale_checks_every_file_before_any_write(self):
        store = self.build_store()
        alpha_path = ed.entity_doc_path(store, "alpha")
        beta_path = ed.entity_doc_path(store, "beta")
        ed.write_entity_doc(
            store,
            make_entity("alpha", title="Alpha", active=[make_entry("k", body="alpha v1")]),
        )
        ed.write_entity_doc(
            store,
            make_entity("beta", title="Beta", active=[make_entry("k", body="beta v1")]),
        )
        changes = [
            ed.EdFileChange(
                relpath="entities/alpha.md",
                kind="replace",
                expected_sha=ed.file_sha256(alpha_path),
                post_text=ed.render_entity_text(
                    make_entity("alpha", title="Alpha", active=[make_entry("k", body="alpha v2")])
                ),
            ),
            ed.EdFileChange(
                relpath="entities/beta.md",
                kind="replace",
                expected_sha=ed.file_sha256(beta_path),
                post_text=ed.render_entity_text(
                    make_entity("beta", title="Beta", active=[make_entry("k", body="beta v2")])
                ),
            ),
        ]
        applied = ed.ed_apply_guarded_write(store, "refactor", changes, origin="user_direct")
        self.assertEqual(applied["undo_state"], "committed")
        # 只外部改写第二个文件 beta：alpha 仍等于 intended_post_sha，
        # 必须先完成全文件校验再写任何文件 → 0 写入且条目保留
        beta_hand = ed.render_entity_text(
            make_entity("beta", title="Beta", active=[make_entry("k", body="beta HAND")])
        )
        beta_path.write_text(beta_hand, encoding="utf-8")
        alpha_live = alpha_path.read_bytes()
        before = self.snapshot(store)
        with self.assertRaises(ed.EdStaleBaseError):
            ed.ed_undo_apply_latest(store)
        self.assertEqual(alpha_path.read_bytes(), alpha_live)
        self.assertEqual(beta_path.read_text(encoding="utf-8"), beta_hand)
        self.assertEqual(self.snapshot(store), before)

    def test_apply_latest_happy_path_restores_and_returns_resolved(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        before_doc = self_entity_doc(body_suffix=" before")
        after_doc = self_entity_doc(body_suffix=" after")
        path.write_text(ed.render_entity_text(before_doc), encoding="utf-8")
        exact_before = path.read_bytes()
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(after_doc),
        )
        applied = ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        result = ed.ed_undo_apply_latest(store)
        self.assertEqual(result["entry_id"], applied["undo_entry_id"])
        self.assertEqual(path.read_bytes(), exact_before)
        self.assertEqual(ed.ed_undo_list_entries(store), [])
        resolved = result["resolved"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["entry_id"], applied["undo_entry_id"])
        self.assertEqual(resolved[0]["from_state"], "committed")
        self.assertEqual(resolved[0]["op"], "patch")
        self.assertEqual(len(resolved[0]["files"]), 1)
        self.assertEqual(resolved[0]["files"][0]["relpath"], "entities/self.md")
        self.assertEqual(resolved[0]["files"][0]["action"], "restored")

    def test_discard_pending_requires_yes(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(self_entity_doc(body_suffix=" discard")),
        )
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        before = self.snapshot(store)
        result = ed.ed_undo_discard_pending(store, yes=False)
        self.assertTrue(result["consent_required"])
        self.assertFalse(result["discarded"])
        self.assertEqual(self.snapshot(store), before)
        result2 = ed.ed_undo_discard_pending(store, yes=True)
        self.assertFalse(result2["consent_required"])
        self.assertTrue(result2["discarded"])
        self.assertEqual(ed.ed_undo_list_entries(store), [])
        self.assertFalse((store.undo_dir / f"{pending['entry_id']}-pending.json").exists())

    def test_discard_pending_preview_reports_live_state_rows(self):
        store = self.build_store()
        path = ed.entity_doc_path(store, "self")
        original = path.read_bytes()
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=ed.render_entity_text(self_entity_doc(body_suffix=" preview")),
        )
        pending = ed.ed_undo_create_pending(store, "patch", [change])
        # pending 落盘但目标尚未写：live == pre_sha → match=pre
        before = self.snapshot(store)
        result = ed.ed_undo_discard_pending(store, yes=False)
        self.assertTrue(result["consent_required"])
        self.assertFalse(result["discarded"])
        rows = result["files"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["relpath"], "entities/self.md")
        self.assertEqual(row["live_sha256"], ed.file_sha256(path))
        self.assertEqual(row["pre_sha"], ed.file_sha256(path))
        self.assertIsNotNone(row["intended_post_sha"])
        self.assertEqual(row["match"], "pre")
        self.assertEqual(self.snapshot(store), before)
        # 模拟目标写已完成（崩溃在 commit 前）：live == intended_post_sha → match=post
        path.write_text(change.post_text, encoding="utf-8")
        after_write = self.snapshot(store)
        result2 = ed.ed_undo_discard_pending(store, yes=False)
        row2 = result2["files"][0]
        self.assertEqual(row2["match"], "post")
        self.assertEqual(row2["live_sha256"], ed.file_sha256(path))
        self.assertEqual(row2["intended_post_sha"], ed.file_sha256(path))
        self.assertEqual(self.snapshot(store), after_write)
        # 外部第三哈希 → hash-mismatch（预览不改盘、不丢 pending）
        path.write_text(original.decode("utf-8") + "\n", encoding="utf-8")
        result3 = ed.ed_undo_discard_pending(store, yes=False)
        self.assertEqual(result3["files"][0]["match"], "hash-mismatch")
        self.assertFalse(result3["discarded"])
        self.assertEqual(
            ed.ed_undo_pending_entries(store)[0]["entry_id"], pending["entry_id"]
        )


# ---------- 6. purge ----------


class TestEdPurge(EdEngineTestCase):
    def setup_purge_fixture(self):
        store = self.build_store()
        ed.save_observations(store, purge_observations())
        ed.save_stats(store, purge_stats())
        # 制造两条触及目标文档的既有 committed undo 条目（含将被抹除文本的前像）
        path = ed.entity_doc_path(store, "self")
        for suffix in (" u1", " u2"):
            doc = self_entity_doc(body_suffix=suffix)
            change = ed.EdFileChange(
                relpath="entities/self.md",
                kind="replace",
                expected_sha=ed.file_sha256(path),
                post_text=ed.render_entity_text(doc),
            )
            ed.ed_apply_guarded_write(store, "patch", [change], origin="user_direct")
        return store

    def artifact_scan(self, store, needles):
        hits = []
        for path in sorted(store.root.rglob("*")):
            if not path.is_file():
                continue
            data = path.read_bytes()
            for needle in needles:
                if needle in data:
                    hits.append((str(path), needle))
            # base64 编码的前像也可能残留
            for needle in needles:
                b64 = base64.b64encode(needle)
                if b64 in data:
                    hits.append((str(path), b64))
        return hits

    def test_dry_run_plan_lists_deterministic_scrubs_and_zero_writes(self):
        store = self.setup_purge_fixture()
        before = self.snapshot(store)
        plan = ed.ed_purge_dry_run(store, "entity:self")
        plan2 = ed.ed_purge_dry_run(store, "entity:self")
        self.assertEqual(plan, plan2)
        self.assertEqual(self.snapshot(store), before)
        self.assertEqual(plan["target"]["kind"], "entity")
        self.assertEqual(plan["target"]["doc_id"], "self")
        self.assertEqual(
            plan["scrub_observation_keys"],
            sorted([
                "self", "self:weight", "self:weight:extra", "self:other",
                "体重管理", "ME", "weight",
            ]),
        )
        self.assertEqual(plan["scrub_stat_lesson_ids"], ["self"])
        self.assertEqual(
            plan["affected_relpaths"],
            sorted(["entities/self.md", ".ed/observations.json", ".ed/stats.json"]),
        )
        self.assertNotIn("PURGEUNIQUEBODY8812", json.dumps(plan, ensure_ascii=False))

        # 键级干跑：仅 key=weight 相关观察与 stats
        key_plan = ed.ed_purge_dry_run(store, "entity:self", key="weight")
        self.assertEqual(key_plan["target"]["key"], "weight")
        self.assertIn("self:weight", key_plan["scrub_observation_keys"])
        self.assertIn("weight", key_plan["scrub_observation_keys"])
        self.assertNotIn("self:other", key_plan["scrub_observation_keys"])
        self.assertNotIn("体重管理", key_plan["scrub_observation_keys"])
        self.assertNotIn("ME", key_plan["scrub_observation_keys"])
        self.assertNotEqual(key_plan["plan_token"], plan["plan_token"])

        # lesson 级干跑：规则 2/3 命中 obs 与 stats
        lesson_plan = ed.ed_purge_dry_run(store, "lesson:eng-deploy")
        self.assertIn("eng-deploy", lesson_plan["scrub_observation_keys"])
        self.assertIn("some-topic", lesson_plan["scrub_observation_keys"])
        self.assertIn("发布前先跑活代码验证", lesson_plan["scrub_observation_keys"])
        self.assertEqual(
            lesson_plan["scrub_stat_lesson_ids"], ["deploy-check", "eng-deploy"]
        )
        self.assertEqual(
            lesson_plan["affected_relpaths"],
            sorted(["lessons/eng-deploy.md", ".ed/observations.json", ".ed/stats.json"]),
        )

    def test_tampered_plan_token_rejected_zero_writes(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        before = self.snapshot(store)
        tampered = dict(plan)
        tampered["plan_token"] = "0" * 64
        with self.assertRaises(ed.EdStaleBaseError):
            ed.ed_purge_execute(store, tampered, tampered["plan_token"])
        self.assertEqual(self.snapshot(store), before)
        # 内容被篡改而 token 不变
        mutated = dict(plan)
        mutated["scrub_observation_keys"] = plan["scrub_observation_keys"][:-1]
        with self.assertRaises(ed.EdStaleBaseError):
            ed.ed_purge_execute(store, mutated, plan["plan_token"])
        self.assertEqual(self.snapshot(store), before)
        # 空/非字符串 token
        with self.assertRaises(ed.EdInvalidInputError):
            ed.ed_purge_execute(store, plan, "")
        self.assertEqual(self.snapshot(store), before)

    def test_pending_undo_blocks_purge_execute_zero_writes(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        path = ed.entity_doc_path(store, "self")
        change = ed.EdFileChange(
            relpath="entities/self.md",
            kind="replace",
            expected_sha=ed.file_sha256(path),
            post_text=path.read_text(encoding="utf-8"),
        )
        ed.ed_undo_create_pending(store, "patch", [change])
        before = self.snapshot(store)
        with self.assertRaises(ed.EdGuardError) as ctx:
            ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertEqual(ctx.exception.code, ed.ED_GUARD_INTERRUPTED_OP)
        self.assertEqual(self.snapshot(store), before)

    def test_execute_order_no_new_undo_and_full_artifact_scan(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        # 另建一条与目标无关的 undo 条目，应保留
        harmless_path = store.entities_dir / "harmless.md"
        harmless = make_entity("harmless", title="无关实体", active=[make_entry("k", body="无关正文")])
        ed.write_entity_doc(store, harmless)
        harmless_change = ed.EdFileChange(
            relpath="entities/harmless.md",
            kind="replace",
            expected_sha=ed.file_sha256(harmless_path),
            post_text=ed.render_entity_text(
                make_entity("harmless", title="无关实体更新", active=[make_entry("k", body="无关正文2")])
            ),
        )
        keep = ed.ed_apply_guarded_write(
            store, "patch", [harmless_change], origin="user_direct"
        )
        keep_id = keep["undo_entry_id"]
        undo_before = {p.name for p in store.undo_dir.iterdir() if p.is_file()}
        target_undo_before = [
            p for p in store.undo_dir.glob("*.json")
            if not p.name.endswith("-pending.json") and p.name != "purge-pending.json"
        ]
        self.assertGreaterEqual(len(target_undo_before), 3)

        events = []
        ed.ED_PURGE_TRACE_HOOK = lambda event, info=None: events.append(("trace", event))
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: events.append(("map", reason))

        result = ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertEqual(result["status"], "OK")
        self.assertTrue(result["purged"])
        trace_events = [event for kind, event in events if kind == "trace"]
        self.assertEqual(
            trace_events,
            [
                "intent_written",
                "undo_truncated",
                "markdown_updated",
                "db_scrubbed",
                "sidecars_scrubbed",
                "purge_complete",
            ],
        )
        # (b) undo 截断严格早于 (c) markdown 删除
        flat = [f"{kind}:{event}" for kind, event in events]
        self.assertLess(flat.index("trace:undo_truncated"), flat.index("trace:markdown_updated"))
        # 映射刷新发生在 db/侧车清理之后
        self.assertLess(flat.index("trace:sidecars_scrubbed"), flat.index("map:purge"))
        self.assertLess(flat.index("map:purge"), flat.index("trace:purge_complete"))

        # 目标 Markdown 删除，无关 Markdown 保留
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertTrue(harmless_path.exists())
        # 仅保留无关 undo 条目，未创建新 undo 条目
        undo_after = {p.name for p in store.undo_dir.iterdir() if p.is_file()}
        self.assertEqual(undo_after, {f"{keep_id}.json"})
        self.assertFalse(any(name in undo_after for name in undo_before if name != f"{keep_id}.json"))
        self.assertFalse((store.undo_dir / "purge-pending.json").exists())

        # SQLite 行清理与 FTS 重建
        self.assertEqual(
            query_rows(store, "SELECT COUNT(*) FROM docs WHERE kind='entity' AND doc_id='self'")[0][0],
            0,
        )
        self.assertEqual(
            query_rows(store, "SELECT COUNT(*) FROM triggers WHERE doc_id='self'")[0][0],
            0,
        )
        self.assertEqual(
            query_rows(store, "SELECT COUNT(*) FROM ed_fts WHERE ref='self'")[0][0],
            0,
        )
        # 侧车仅按清单清理
        obs = {o["topic_key"] for o in ed.load_observations(store)}
        self.assertEqual(obs, {"unrelated", "eng-deploy", "some-topic", "发布前先跑活代码验证", "obs-only-key"})
        stats = set(ed.load_stats(store))
        self.assertEqual(stats, {"eng-deploy", "deploy-check", "unrelated"})

        # 全产物字节扫描：Markdown/现态/历史/db/WAL/侧车/undo 均 0 命中
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

    def _secret_entity_with_suffix(self, suffix):
        return make_entity(
            "secret-entity",
            title="私密实体标题",
            aliases=["秘密别名"],
            sensitivity="private",
            active=[
                make_entry(
                    "note",
                    sensitivity="private",
                    body="私密实体正文 SECRET-ENTITY-BODY" + suffix,
                )
            ],
        )

    def test_undo_truncate_removes_newest_touching_entry_and_all_older_full_files(self):
        store = self.build_store()
        secret_path = ed.entity_doc_path(store, "secret-entity")
        self_path = ed.entity_doc_path(store, "self")

        def _replace(path, doc):
            change = ed.EdFileChange(
                relpath=path.relative_to(store.root).as_posix(),
                kind="replace",
                expected_sha=ed.file_sha256(path),
                post_text=ed.render_entity_text(doc),
            )
            return ed.ed_apply_guarded_write(
                store, "patch", [change], origin="user_direct"
            )

        # 1) 无关旧条目（secret-entity）
        e1 = _replace(secret_path, self._secret_entity_with_suffix(" t1"))
        # 2) 触及目标文件（self）
        e2 = _replace(self_path, self_entity_doc(body_suffix=" t2"))
        # 3) 再次触及目标文件（self）——最新触及条目
        e3 = _replace(self_path, self_entity_doc(body_suffix=" t3"))
        # 4) 更晚的无关条目（secret-entity）——必须完整保留
        e4 = _replace(secret_path, self._secret_entity_with_suffix(" t4"))
        ids = [e["undo_entry_id"] for e in (e1, e2, e3, e4)]
        self.assertEqual(len(set(ids)), 4)
        entry4_before = json.loads(
            (store.undo_dir / f"{e4['undo_entry_id']}.json").read_text(encoding="utf-8")
        )

        result = ed.ed_undo_truncate_affected(store, ["entities/self.md"])
        self.assertEqual(result["removed"], ids[:3])
        self.assertEqual(result["kept"], [ids[3]])
        remaining = ed.ed_undo_list_entries(store)
        self.assertEqual([e["entry_id"] for e in remaining], [ids[3]])
        entry4 = remaining[0]
        # 完整条目：files/created_paths 记录与 base64 前像原样保留（无半条目）
        self.assertEqual(entry4["files"], entry4_before["files"])
        self.assertEqual(set(entry4["files"]), {"entities/secret-entity.md"})
        self.assertEqual(
            entry4.get("created_paths", {}), entry4_before.get("created_paths", {})
        )
        for name in (f"{ids[0]}.json", f"{ids[1]}.json", f"{ids[2]}.json"):
            self.assertFalse((store.undo_dir / name).exists())
        # 保留条目仍可完整还原
        ed.ed_undo_apply_latest(store)
        restored = ed.read_entity_doc(store, "secret-entity")
        self.assertIn(" t1", restored.active[0].body)
        self.assertNotIn(" t4", restored.active[0].body)

    def _write_intent(self, store, plan, purge_id="manual-crash"):
        intent = {
            "schema_version": 1,
            "purge_id": purge_id,
            "target": plan["target"],
            "affected_relpaths": plan["affected_relpaths"],
            "scrub_observation_keys": plan["scrub_observation_keys"],
            "scrub_stat_lesson_ids": plan["scrub_stat_lesson_ids"],
        }
        path = store.undo_dir / "purge-pending.json"
        path.write_text(json.dumps(intent, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        return intent, path

    def test_resume_from_intent_only_crash_state(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        intent, intent_path = self._write_intent(store, plan)
        # 意图日志仅含清单，不含正文/标题
        raw_intent = intent_path.read_text(encoding="utf-8")
        self.assertEqual(
            set(intent),
            {"schema_version", "purge_id", "target", "affected_relpaths",
             "scrub_observation_keys", "scrub_stat_lesson_ids"},
        )
        self.assertNotIn("PURGEUNIQUEBODY8812", raw_intent)
        self.assertNotIn("PURGEUNIQUEHISTORY7711", raw_intent)
        undo_before = {p.name for p in store.undo_dir.glob("*.json")}
        calls = []
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: calls.append(reason)
        result = ed.ed_purge_resume(store)
        self.assertTrue(result["resumed"])
        self.assertTrue(result["clean"])
        self.assertFalse(intent_path.exists())
        self.assertFalse(ed.entity_doc_path(store, "self").exists())
        self.assertEqual(calls, ["purge"])
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])
        # 未创建新 undo 条目：剩余 undo 文件名均原已存在
        undo_after = {p.name for p in store.undo_dir.glob("*.json")}
        self.assertTrue(undo_after <= undo_before)
        self.assertNotIn("purge-pending.json", undo_after)

    def test_resume_from_intent_markdown_deleted_crash_state(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        _intent, intent_path = self._write_intent(store, plan)
        ed.entity_doc_path(store, "self").unlink()
        result = ed.ed_purge_resume(store)
        self.assertTrue(result["resumed"])
        self.assertFalse(intent_path.exists())
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])
        self.assertEqual(ed.load_observations(store)[-1]["topic_key"], "unrelated")

    def test_resume_from_intent_markdown_and_db_crash_state(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        _intent, intent_path = self._write_intent(store, plan)
        ed.entity_doc_path(store, "self").unlink()
        # 手工模拟 (d) 已执行：secure_delete 删目标行并 checkpoint
        conn = sqlite3.connect(str(store.db_path))
        try:
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("DELETE FROM docs WHERE kind='entity' AND doc_id='self'")
            conn.execute("DELETE FROM triggers WHERE doc_id='self'")
            conn.execute("DELETE FROM ed_fts WHERE kind='entity' AND ref='self'")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        # 侧车与 undo 仍脏
        self.assertIn("self", {o["topic_key"] for o in ed.load_observations(store)})
        result = ed.ed_purge_resume(store)
        self.assertTrue(result["resumed"])
        self.assertFalse(intent_path.exists())
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

    def test_resume_without_pending_is_clean_noop(self):
        store = self.build_store()
        before = self.snapshot(store)
        result = ed.ed_purge_resume(store)
        self.assertFalse(result["resumed"])
        self.assertTrue(result["clean"])
        self.assertEqual(self.snapshot(store), before)

    def test_execute_crash_after_intent_leaves_no_body_in_intent_and_resumes(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        seen = {}

        def hook(event, info=None):
            if event == "intent_written":
                intent_path = store.undo_dir / "purge-pending.json"
                seen["bytes"] = intent_path.read_bytes()
                raise RuntimeError("simulated crash after intent")

        ed.ED_PURGE_TRACE_HOOK = hook
        with self.assertRaises(RuntimeError):
            ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertTrue((store.undo_dir / "purge-pending.json").is_file())
        for needle in (b"PURGEUNIQUEBODY8812", b"PURGEUNIQUEHISTORY7711", b"SECRET-PRIVATE-BODY"):
            self.assertNotIn(needle, seen["bytes"])
        # 目标 Markdown 尚未被删除（崩溃发生在 (b)/(c) 之前）
        self.assertTrue(ed.entity_doc_path(store, "self").exists())
        ed.ED_PURGE_TRACE_HOOK = None
        result = ed.ed_purge_resume(store)
        self.assertTrue(result["resumed"])
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

    def test_key_level_purge_scrubs_only_target_key(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self", key="weight")
        result = ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertTrue(result["purged"])
        self.assertTrue(ed.entity_doc_path(store, "self").is_file())
        doc = ed.read_entity_doc(store, "self")
        keys = {e.key for e in doc.active} | {h.key for h in doc.history}
        self.assertNotIn("weight", keys)
        self.assertIn("sensitive-note", keys)
        self.assertIn("diet", keys)
        self.assertEqual(
            query_rows(
                store,
                "SELECT COUNT(*) FROM triggers WHERE doc_id='self' AND key='weight'",
            )[0][0],
            0,
        )
        # self:other 未被键级规则命中而保留
        obs = {o["topic_key"] for o in ed.load_observations(store)}
        self.assertIn("self:other", obs)
        self.assertNotIn("self:weight", obs)
        self.assertNotIn("self:weight:extra", obs)
        self.assertNotIn("weight", obs)
        # 抹除目标键正文与其他保留条目不泄漏目标键正文
        for needle in (
            b"PURGEUNIQUEBODY8812",
            b"purgeuniquebody8812",
            b"PURGEUNIQUEHISTORY7711",
            b"purgeuniquehistory7711",
        ):
            hits = []
            for path in store.root.rglob("*"):
                if path.is_file() and needle in path.read_bytes():
                    hits.append(str(path))
            self.assertEqual(hits, [], f"{needle} 残留于 {hits}")
        # FTS 不再命中已抹键正文，仍命中保留条目正文
        hits = ed.ed_search(store, "PURGEUNIQUEBODY8812", today=TODAY)["hits"]
        self.assertEqual([h["id"] for h in hits], [])

    def test_observation_only_purge(self):
        store = self.setup_purge_fixture()
        before_docs = {
            p.name: p.read_bytes()
            for p in sorted(store.entities_dir.glob("*.md"))
        }
        plan = ed.ed_purge_dry_run(store, None, observation="obs-only-key")
        self.assertEqual(plan["affected_relpaths"], [".ed/observations.json"])
        self.assertEqual(plan["scrub_observation_keys"], ["obs-only-key"])
        self.assertEqual(plan["scrub_stat_lesson_ids"], [])
        calls = []
        ed.ED_MAP_REFRESH_HOOK = lambda st, reason: calls.append(reason)
        undo_before = {p.name for p in store.undo_dir.glob("*.json")}
        result = ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertTrue(result["purged"])
        obs = {o["topic_key"] for o in ed.load_observations(store)}
        self.assertNotIn("obs-only-key", obs)
        self.assertIn("unrelated", obs)
        for path in store.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"PURGE-OBS-ONLY", path.read_bytes())
        # 其他 docs 未被改写
        after_docs = {
            p.name: p.read_bytes()
            for p in sorted(store.entities_dir.glob("*.md"))
        }
        self.assertEqual(after_docs, before_docs)
        undo_after = {p.name for p in store.undo_dir.glob("*.json")}
        self.assertTrue(undo_after <= undo_before)
        self.assertEqual(calls, ["purge"])

    def test_key_level_purge_stats_scope_only_target_key(self):
        store = self.setup_purge_fixture()
        entry = {"helpful": 1, "harmful": 0, "last_feedback_at": "2026-12-20T00:00:00Z"}
        ed.save_stats(
            store,
            {
                "self": dict(entry),
                "me": dict(entry),
                "weight": dict(entry),
                "eng-deploy": dict(entry),
                "unrelated": dict(entry),
            },
        )
        plan = ed.ed_purge_dry_run(store, "entity:self", key="weight")
        # 键级 stats 仅以 target_key 为抹除项；doc_id/标题/别名对应键保留
        self.assertEqual(plan["scrub_stat_lesson_ids"], ["weight"])
        ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertEqual(
            set(ed.load_stats(store)), {"self", "me", "eng-deploy", "unrelated"}
        )

    def test_wal_checkpoint_blocked_aborts_and_resume_converges(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "entity:self")
        db = store.db_path
        keeper = sqlite3.connect(str(db))
        reader = sqlite3.connect(str(db))
        try:
            keeper.execute("PRAGMA journal_mode=WAL")
            keeper.execute("BEGIN IMMEDIATE")
            # 把含抹除文本的页帧写入 WAL，并让读者快照阻止 checkpoint TRUNCATE
            keeper.execute(
                "UPDATE docs SET title = '体重管理WALMARK'"
                " WHERE kind = 'entity' AND doc_id = 'self'"
            )
            keeper.commit()
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM docs").fetchone()
            with self.assertRaises(ed.EdError) as ctx:
                ed.ed_purge_execute(store, plan, plan["plan_token"])
            self.assertIn("WAL", str(ctx.exception))
            intent_path = store.undo_dir / "purge-pending.json"
            self.assertTrue(intent_path.is_file())
            self.assertIn("self", {o["topic_key"] for o in ed.load_observations(store)})
            wal_path = db.with_name(db.name + "-wal")
            self.assertTrue(wal_path.is_file())
            wal_bytes = wal_path.read_bytes()
            self.assertTrue(
                any(needle in wal_bytes for needle in PURGE_NEEDLES),
                "被阻止截断的 WAL 应仍保留抹除文本残留",
            )
        finally:
            reader.close()
            keeper.close()
        result = ed.ed_purge_resume(store)
        self.assertTrue(result["resumed"])
        self.assertTrue(result["clean"])
        self.assertFalse((store.undo_dir / "purge-pending.json").exists())
        self.assertEqual(self.artifact_scan(store, PURGE_NEEDLES), [])

    def test_lesson_purge_removes_stats_and_observations(self):
        store = self.setup_purge_fixture()
        plan = ed.ed_purge_dry_run(store, "lesson:eng-deploy")
        ed.ed_purge_execute(store, plan, plan["plan_token"])
        self.assertFalse(ed.lesson_doc_path(store, "eng-deploy").exists())
        self.assertEqual(set(ed.load_stats(store)), {"self", "unrelated"})
        obs = {o["topic_key"] for o in ed.load_observations(store)}
        self.assertNotIn("eng-deploy", obs)
        self.assertNotIn("发布前先跑活代码验证", obs)
        # 其它 lesson 保留
        self.assertTrue(ed.lesson_doc_path(store, "life-trip").exists())


# ---------- 7. 遮蔽与时效过滤 ----------


class TestEdMaskingFilters(EdEngineTestCase):
    def test_entity_masking_default_and_include_private(self):
        store = self.build_store()
        shown = ed.ed_show_entity(store, "self", today=TODAY)
        self.assertEqual(shown["title"], "体重管理")
        entries = {(e["key"], e["when"]): e for e in shown["entries"]}
        # 过期与 needs_review 被排除
        self.assertNotIn(("diet", ""), entries)
        self.assertNotIn(("old", ""), entries)
        # 适用条目：私密条目正文与摘要均遮蔽
        priv = entries[("weight", "workday")]
        self.assertEqual(priv["body"], ed.ED_PRIVATE_MASK)
        self.assertEqual(priv["summary"], ed.ED_PRIVATE_MASK)
        self.assertTrue(priv["masked"])
        priv2 = entries[("sensitive-note", "")]
        self.assertEqual(priv2["body"], ed.ED_PRIVATE_MASK)
        # 普通条目显示正文与摘要
        normal = entries[("weight", "")]
        self.assertIn(PURGE_BODY_TOKEN, normal["body"])
        self.assertIn(PURGE_BODY_TOKEN, normal["summary"])
        # 软提醒过期条目带 review_due
        self.assertTrue(entries[("stale-review", "")]["review_due"])
        self.assertFalse(normal["review_due"])
        # 历史私密记录遮蔽
        hist = shown["history"]
        self.assertTrue(hist)
        for record in hist:
            if record["sensitivity"] == "private":
                self.assertEqual(record["body"], ed.ED_PRIVATE_MASK)
                self.assertEqual(record["reason"], ed.ED_PRIVATE_MASK)
        # --include-private 放行
        shown_all = ed.ed_show_entity(store, "self", include_private=True, today=TODAY)
        entries_all = {(e["key"], e["when"]): e for e in shown_all["entries"]}
        self.assertEqual(entries_all[("sensitive-note", "")]["body"], "私密条目正文 SECRET-PRIVATE-BODY")
        self.assertIn("SECRET-ENTRY-BODY", entries_all[("weight", "workday")]["body"])
        self.assertEqual(entries_all[("weight", "workday")]["summary"], "工作日体重登记 SECRET-ENTRY-BODY")

    def test_entity_level_private_masks_title_aliases_entries(self):
        store = self.build_store()
        shown = ed.ed_show_entity(store, "secret-entity", today=TODAY)
        self.assertEqual(shown["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(shown["aliases"], [])
        for entry in shown["entries"]:
            self.assertEqual(entry["body"], ed.ED_PRIVATE_MASK)
            self.assertEqual(entry["summary"], ed.ED_PRIVATE_MASK)
            self.assertTrue(entry["masked"])
        keys_view = ed.ed_keys(store, "secret-entity", today=TODAY)
        self.assertEqual(keys_view["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(keys_view["entries"][0]["summary"], ed.ED_PRIVATE_MASK)
        listing = ed.ed_list(store, today=TODAY)
        item = [e for e in listing["entities"] if e["id"] == "secret-entity"][0]
        self.assertEqual(item["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(item["aliases"], [])
        all_view = ed.ed_show_entity(store, "secret-entity", include_private=True, today=TODAY)
        self.assertEqual(all_view["title"], "私密实体标题")
        self.assertEqual(all_view["aliases"], ["秘密别名"])
        self.assertEqual(all_view["entries"][0]["body"], "私密实体正文 SECRET-ENTITY-BODY")
        # 私有实体不进 2B 地图与触发器查询
        self.assertNotIn(
            "secret-entity",
            [m["doc_id"] for m in ed.ed_map_entries(store, today=TODAY)],
        )
        self.assertNotIn(
            "secret-entity",
            [r["doc_id"] for r in ed.ed_query_triggers(store, today=TODAY)],
        )

    def test_keys_summary_masking_for_private_entry(self):
        store = self.build_store()
        view = ed.ed_keys(store, "self", today=TODAY)
        entries = {(e["key"], e["when"]): e for e in view["entries"]}
        self.assertEqual(entries[("weight", "workday")]["summary"], ed.ED_PRIVATE_MASK)
        self.assertEqual(entries[("sensitive-note", "")]["summary"], ed.ED_PRIVATE_MASK)
        self.assertIn(PURGE_BODY_TOKEN, entries[("weight", "")]["summary"])
        self.assertTrue(entries[("stale-review", "")]["review_due"])
        self.assertNotIn(("old", ""), entries)
        self.assertNotIn(("diet", ""), entries)
        self.assertEqual(len(view["file_sha256"]), 64)
        all_view = ed.ed_keys(store, "self", include_private=True, today=TODAY)
        entries_all = {(e["key"], e["when"]): e for e in all_view["entries"]}
        self.assertIn("SECRET-ENTRY-BODY", entries_all[("weight", "workday")]["summary"])

    def test_allowed_origins_checked_and_entity_archived_filter(self):
        store = self.build_store()
        listing = ed.ed_list(store, today=TODAY)
        self.assertNotIn("archived-one", [e["id"] for e in listing["entities"]])
        with_archived = ed.ed_list(store, include_archived=True, today=TODAY)
        self.assertIn("archived-one", [e["id"] for e in with_archived["entities"]])
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_show_entity(store, "archived-one", today=TODAY)
        shown = ed.ed_show_entity(store, "archived-one", include_archived=True, today=TODAY)
        self.assertEqual(shown["title"], "归档实体")

    def test_archived_entity_excluded_from_triggers_and_keys_by_default(self):
        store = self.build_store()
        rows = ed.ed_query_triggers(store, today=TODAY)
        self.assertNotIn("archived-one", [r["doc_id"] for r in rows])
        archived_rows = ed.ed_query_triggers(
            store, today=TODAY, include_archived=True
        )
        self.assertIn("archived-one", [r["doc_id"] for r in archived_rows])
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_keys(store, "archived-one", today=TODAY)
        keys_all = ed.ed_keys(
            store, "archived-one", include_archived=True, today=TODAY
        )
        self.assertEqual(keys_all["id"], "archived-one")
        self.assertEqual([e["key"] for e in keys_all["entries"]], ["k"])

    def test_search_lesson_hits_include_review_due(self):
        store = self.build_store()
        hits = ed.ed_search(store, "REVIEWDUELESSONOLD", today=TODAY)["hits"]
        hit = [h for h in hits if h["id"] == "eng-old"][0]
        self.assertTrue(hit["review_due"])
        hits2 = ed.ed_search(store, "DEPLOYUNIQUEACTIVE", today=TODAY)["hits"]
        hit2 = [h for h in hits2 if h["id"] == "eng-deploy"][0]
        self.assertFalse(hit2["review_due"])

    def test_lesson_filtering_valid_until_status_and_review_due(self):
        store = self.build_store()
        listing = ed.ed_list(store, today=TODAY)
        ids = [item["id"] for item in listing["lessons"]]
        self.assertIn("eng-deploy", ids)
        self.assertIn("life-trip", ids)
        self.assertIn("eng-old", ids)  # review_due 仍可见并带标记
        self.assertNotIn("life-retired", ids)
        self.assertNotIn("life-review", ids)
        self.assertNotIn("lesson-expired", ids)
        old = [i for i in listing["lessons"] if i["id"] == "eng-old"][0]
        self.assertTrue(old["review_due"])
        deploy = [i for i in listing["lessons"] if i["id"] == "eng-deploy"][0]
        self.assertFalse(deploy["review_due"])
        shown_priv = ed.ed_show_lesson(store, "eng-private", today=TODAY)
        self.assertEqual(shown_priv["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(shown_priv["aliases"], [])
        self.assertEqual(shown_priv["lesson"], ed.ED_PRIVATE_MASK)
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_show_lesson(store, "life-retired", today=TODAY)
        with self.assertRaises(ed.EdNotFoundError):
            ed.ed_show_lesson(store, "lesson-expired", today=TODAY)
        shown_all = ed.ed_show_lesson(store, "eng-private", include_private=True, today=TODAY)
        self.assertEqual(shown_all["lesson"], "私密课程正文 SECRET-LESSON-BODY")

    def test_trigger_query_validity_flags(self):
        store = self.build_store()
        rows = ed.ed_query_triggers(store, today=TODAY)
        keys = {(r["kind"], r["doc_id"], r["key"], r["when"]) for r in rows}
        self.assertIn(("entity", "self", "weight", ""), keys)
        self.assertNotIn(("entity", "self", "weight", "workday"), keys)  # private
        self.assertNotIn(("entity", "self", "diet", ""), keys)  # needs_review
        self.assertNotIn(("entity", "self", "old", ""), keys)  # expired valid_until
        self.assertIn(("entity", "self", "stale-review", ""), keys)  # not engineering lesson
        self.assertIn(("lesson", "eng-deploy", "", ""), keys)
        self.assertNotIn(("lesson", "eng-old", "", ""), keys)  # engineering review overdue
        self.assertNotIn(("lesson", "life-retired", "", ""), keys)
        self.assertNotIn(("lesson", "life-review", "", ""), keys)
        self.assertNotIn(("lesson", "lesson-expired", "", ""), keys)
        self.assertIn(("lesson", "life-trip", "", ""), keys)

    def test_search_masking_and_validity_filters(self):
        store = self.build_store()
        # 正常 CJK 命中
        hits = ed.ed_search(store, "体重", today=TODAY)["hits"]
        self.assertIn("self", [h["id"] for h in hits])
        # 私有实体命中被遮蔽标题/摘要
        priv_hits = ed.ed_search(store, "SECRET-ENTITY-BODY", today=TODAY)["hits"]
        hit = [h for h in priv_hits if h["id"] == "secret-entity"][0]
        self.assertEqual(hit["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(hit["matched_entries"], [])
        priv_hits_all = ed.ed_search(
            store, "SECRET-ENTITY-BODY", include_private=True, today=TODAY
        )["hits"]
        hit_all = [h for h in priv_hits_all if h["id"] == "secret-entity"][0]
        self.assertEqual(hit_all["title"], "私密实体标题")
        # 过期/退役/待核实 lesson 不被检索返回
        self.assertEqual(ed.ed_search(store, "EXPIREDLESSONTOKEN", today=TODAY)["hits"], [])
        self.assertEqual(ed.ed_search(store, "RETIREDLESSONTOKEN", today=TODAY)["hits"], [])
        self.assertEqual(ed.ed_search(store, "NEEDSREVIEWLESSONTOKEN", today=TODAY)["hits"], [])
        # 私有工程课默认遮蔽、include-private 放行
        lesson_hits = ed.ed_search(store, "SECRET-LESSON-BODY", today=TODAY)["hits"]
        lesson_hit = [h for h in lesson_hits if h["id"] == "eng-private"][0]
        self.assertEqual(lesson_hit["title"], ed.ED_PRIVATE_MASK)
        lesson_all = ed.ed_search(
            store, "SECRET-LESSON-BODY", include_private=True, today=TODAY
        )["hits"]
        self.assertEqual(
            [h for h in lesson_all if h["id"] == "eng-private"][0]["title"],
            "私密工程课标题",
        )
        # 实体过期条目独有词不产生命中（排除过期条目文本）
        self.assertEqual(ed.ed_search(store, "EXPIREDENTRYTOKEN", today=TODAY)["hits"], [])

    def test_map_entries_excludes_private_limits_and_overdue(self):
        store = self.build_store()
        entries = ed.ed_map_entries(store, today=TODAY)
        doc_ids = {m["doc_id"] for m in entries}
        self.assertIn("self", doc_ids)
        self.assertIn("eng-deploy", doc_ids)
        self.assertIn("life-trip", doc_ids)
        self.assertNotIn("secret-entity", doc_ids)
        self.assertNotIn("eng-private", doc_ids)
        self.assertNotIn("eng-old", doc_ids)
        self.assertNotIn("life-retired", doc_ids)
        self.assertNotIn("lesson-expired", doc_ids)
        self.assertNotIn("archived-one", doc_ids)
        self_rows = [m for m in entries if m["doc_id"] == "self"]
        pairs = {(m["key"], m["when"]) for m in self_rows}
        self.assertIn(("weight", ""), pairs)
        self.assertNotIn(("weight", "workday"), pairs)  # private entry
        self.assertNotIn(("sensitive-note", ""), pairs)
        for row in entries:
            self.assertNotIn("SECRET-", json.dumps(row, ensure_ascii=False))

    def _all_private_entity_doc(self):
        return make_entity(
            "all-private",
            title="全私密实体标题 MASKTITLE",
            aliases=["全私密别名 MASKALIAS"],
            sensitivity="normal",
            active=[
                make_entry(
                    "secret-a",
                    sensitivity="private",
                    freshness="review_after:30d",
                    updated_at="2020-01-01",
                    body="全私密正文 ALLPRIV-BODY-A",
                ),
                make_entry(
                    "secret-b",
                    sensitivity="private",
                    body="全私密正文 ALLPRIV-BODY-B",
                ),
            ],
            history=[
                ed.EdHistoryRecord(
                    key="secret-a",
                    updated_at="2020-01-01",
                    reason="HISTORY-REASON-NORMAL",
                    body="历史正文 ALLPRIV-HISTORY",
                    sensitivity="normal",
                )
            ],
        )

    def test_all_private_entity_masked_everywhere_and_never_triggers(self):
        store = self.build_store()
        ed.write_entity_doc(store, self._all_private_entity_doc())
        ed.ed_index_rebuild(store)
        # 触发器表 0 行（标题与别名不得进入 triggers）
        self.assertEqual(
            query_rows(
                store, "SELECT COUNT(*) FROM triggers WHERE doc_id='all-private'"
            )[0][0],
            0,
        )
        raw_triggers = query_rows(store, "SELECT title, aliases FROM triggers")
        trigger_dump = json.dumps(raw_triggers, ensure_ascii=False)
        self.assertNotIn("MASKTITLE", trigger_dump)
        self.assertNotIn("MASKALIAS", trigger_dump)
        self.assertNotIn(
            "all-private",
            [r["doc_id"] for r in ed.ed_query_triggers(store, today=TODAY)],
        )
        self.assertNotIn(
            "all-private",
            [
                r["doc_id"]
                for r in ed.ed_query_triggers(
                    store, today=TODAY, include_private=True
                )
            ],
        )
        # show 默认整体遮蔽（含 normal 历史记录）
        shown = ed.ed_show_entity(store, "all-private", today=TODAY)
        self.assertEqual(shown["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(shown["aliases"], [])
        self.assertTrue(shown["title_masked"])
        for entry in shown["entries"]:
            self.assertEqual(entry["body"], ed.ED_PRIVATE_MASK)
            self.assertEqual(entry["summary"], ed.ED_PRIVATE_MASK)
            self.assertTrue(entry["masked"])
        self.assertTrue(shown["history"])
        for record in shown["history"]:
            self.assertEqual(record["body"], ed.ED_PRIVATE_MASK)
            self.assertEqual(record["reason"], ed.ED_PRIVATE_MASK)
            self.assertTrue(record["masked"])
        shown_dump = json.dumps(shown, ensure_ascii=False)
        for token in (
            "MASKTITLE",
            "MASKALIAS",
            "ALLPRIV-BODY",
            "ALLPRIV-HISTORY",
            "HISTORY-REASON-NORMAL",
            "全私密",
        ):
            self.assertNotIn(token, shown_dump)
        shown_all = ed.ed_show_entity(
            store, "all-private", include_private=True, today=TODAY
        )
        self.assertEqual(shown_all["title"], "全私密实体标题 MASKTITLE")
        self.assertEqual(shown_all["aliases"], ["全私密别名 MASKALIAS"])
        self.assertIn("ALLPRIV-BODY-A", json.dumps(shown_all, ensure_ascii=False))
        self.assertIn("ALLPRIV-HISTORY", json.dumps(shown_all, ensure_ascii=False))
        # keys 默认遮蔽，include-private 放行
        keys_view = ed.ed_keys(store, "all-private", today=TODAY)
        self.assertEqual(keys_view["title"], ed.ED_PRIVATE_MASK)
        for entry in keys_view["entries"]:
            self.assertEqual(entry["summary"], ed.ED_PRIVATE_MASK)
            self.assertTrue(entry["masked"])
        keys_all = ed.ed_keys(store, "all-private", include_private=True, today=TODAY)
        self.assertEqual(keys_all["title"], "全私密实体标题 MASKTITLE")
        self.assertIn(
            "ALLPRIV-BODY-A", json.dumps(keys_all["entries"], ensure_ascii=False)
        )
        # list 默认遮蔽
        listing = ed.ed_list(store, today=TODAY)
        item = [e for e in listing["entities"] if e["id"] == "all-private"][0]
        self.assertEqual(item["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(item["aliases"], [])
        self.assertTrue(item["title_masked"])
        listing_all = ed.ed_list(store, include_private=True, today=TODAY)
        item_all = [e for e in listing_all["entities"] if e["id"] == "all-private"][0]
        self.assertEqual(item_all["title"], "全私密实体标题 MASKTITLE")
        self.assertEqual(item_all["aliases"], ["全私密别名 MASKALIAS"])
        # search 默认遮蔽标题/条目且不泄漏，include-private 放行
        hits = ed.ed_search(store, "ALLPRIV-BODY-A", today=TODAY)["hits"]
        hit = [h for h in hits if h["id"] == "all-private"][0]
        self.assertEqual(hit["title"], ed.ED_PRIVATE_MASK)
        self.assertTrue(hit["title_masked"])
        self.assertEqual(hit["matched_entries"], [])
        self.assertEqual(hit["summary"], ed.ED_PRIVATE_MASK)
        hit_dump = json.dumps(hit, ensure_ascii=False)
        for token in ("MASKTITLE", "MASKALIAS", "ALLPRIV-BODY", "全私密"):
            self.assertNotIn(token, hit_dump)
        title_hits = ed.ed_search(store, "MASKTITLE", today=TODAY)["hits"]
        title_hit = [h for h in title_hits if h["id"] == "all-private"][0]
        self.assertEqual(title_hit["title"], ed.ED_PRIVATE_MASK)
        self.assertNotIn("全私密实体标题", json.dumps(title_hit, ensure_ascii=False))
        hits_all = ed.ed_search(
            store, "ALLPRIV-BODY-A", include_private=True, today=TODAY
        )["hits"]
        hit_all = [h for h in hits_all if h["id"] == "all-private"][0]
        self.assertEqual(hit_all["title"], "全私密实体标题 MASKTITLE")
        self.assertTrue(
            any("ALLPRIV-BODY-A" in e["summary"] for e in hit_all["matched_entries"])
        )
        # map 排除
        self.assertNotIn(
            "all-private",
            [m["doc_id"] for m in ed.ed_map_entries(store, today=TODAY)],
        )
        # doctor review_due 默认遮蔽标题
        review = ed.ed_collect_review_due(store, today=TODAY)
        review_items = [i for i in review if i["doc_id"] == "all-private"]
        self.assertTrue(review_items)
        for item in review_items:
            self.assertEqual(item["title"], ed.ED_PRIVATE_MASK)
            self.assertTrue(item["title_masked"])
        # 混合实体与显式实体级 private 不受影响
        self.assertEqual(ed.ed_show_entity(store, "self", today=TODAY)["title"], "体重管理")
        self.assertEqual(
            ed.ed_show_entity(store, "secret-entity", today=TODAY)["title"],
            ed.ED_PRIVATE_MASK,
        )

    def test_zero_active_entity_is_treated_private_conservatively(self):
        store = self.build_store()
        ed.write_entity_doc(
            store,
            make_entity(
                "empty-entity",
                title="零条目实体标题 EMPTYTITLE",
                aliases=["零条目别名 EMPTYALIAS"],
                sensitivity="normal",
                active=[],
            ),
        )
        ed.ed_index_rebuild(store)
        self.assertEqual(
            query_rows(
                store, "SELECT COUNT(*) FROM triggers WHERE doc_id='empty-entity'"
            )[0][0],
            0,
        )
        shown = ed.ed_show_entity(store, "empty-entity", today=TODAY)
        self.assertEqual(shown["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(shown["aliases"], [])
        self.assertTrue(shown["title_masked"])
        listing = ed.ed_list(store, today=TODAY)
        item = [e for e in listing["entities"] if e["id"] == "empty-entity"][0]
        self.assertEqual(item["title"], ed.ED_PRIVATE_MASK)
        self.assertEqual(item["aliases"], [])
        shown_all = ed.ed_show_entity(
            store, "empty-entity", include_private=True, today=TODAY
        )
        self.assertEqual(shown_all["title"], "零条目实体标题 EMPTYTITLE")
        self.assertEqual(shown_all["aliases"], ["零条目别名 EMPTYALIAS"])
        self.assertNotIn(
            "empty-entity",
            [m["doc_id"] for m in ed.ed_map_entries(store, today=TODAY)],
        )

    def test_authority_banner_constants(self):
        self.assertEqual(ed.ED_EPISTEMIC_ROLE, "advisory_experience")
        self.assertEqual(
            ed.ED_AUTHORITY_ORDER,
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock",
        )
        self.assertTrue(ed.ED_EXTERNAL_DRAFT_WARNING)
        banner = ed.ed_authority_banner()
        self.assertEqual(banner["epistemic_role"], "advisory_experience")
        self.assertEqual(
            banner["authority_order"],
            "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock",
        )
        self.assertEqual(banner["external_draft_warning"], ed.ED_EXTERNAL_DRAFT_WARNING)
        store = self.build_store()
        shown = ed.ed_show_entity(store, "self", today=TODAY)
        self.assertEqual(shown["banner"], banner)
        search = ed.ed_search(store, "体重", today=TODAY)
        self.assertEqual(search["banner"], banner)


if __name__ == "__main__":
    unittest.main()
