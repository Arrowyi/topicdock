"""M11 精简版 TopicDock 遗留知识维兼容与响亮拒绝回归套件（AC2 / §1.1 矩阵 a–e）。

隔离契约：HOME / cwd / XDG_STATE_HOME / TOPICDOCK_WATERMARK_DIR 全隔离，
逐用例清洗会话环境变量，收尾断言真实 HOME 顶层条目无变更。
遗留知识文件全部在临时 store 内合成，绝不触碰真实 `~/.topicdock`。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

import topicdock

from tests.td.util import (
    TopicDockTestCase,
    make_store,
    run_cli,
    run_cli_json,
    run_save,
)

_ENV_KEYS = (
    "OPENCODE_SESSION_ID",
    "CURSOR_AGENT",
    "CURSOR_CONVERSATION_ID",
    "TOPICDOCK_SESSION_ID",
    "TOPICDOCK_CLIENT",
    "XDG_STATE_HOME",
    "TOPICDOCK_WATERMARK_DIR",
)

_REMOVED_OUTPUT_KEYS = frozenset({
    "bound_knowledge", "knowledge", "knowledge_unavailable",
})
_KNOWLEDGE_TABLES = frozenset({
    "knowledge_docs", "knowledge_edges", "knowledge_absorbed",
    "knowledge_tombstones", "knowledge_fts", "topic_knowledge_refs",
})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _snapshot_tree(root: Path) -> dict:
    """目录树字节快照（相对路径 → SHA-256）。"""
    out: dict = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(root))] = _sha256_file(path)
    return out


def _store_state(store: Path):
    """0 写盘判据：忽略 sqlite 内部 WAL/shm 物理文件，比较文件树 + 核心表逻辑内容。"""
    files = {
        key: value
        for key, value in _snapshot_tree(store).items()
        if not key.startswith("topicdock.db")
    }
    db = store / "topicdock.db"
    if not db.is_file():
        return files, {}
    conn = sqlite3.connect(str(db))
    try:
        tables = {
            name: sorted(map(repr, conn.execute(f"SELECT * FROM {name}")))
            for name in (
                "topics", "hops", "hop_edges", "item_hops", "item_links",
                "undo_stack",
            )
        }
    finally:
        conn.close()
    return files, tables


def _walk_keys(node, found: set) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                found.add(key)
            _walk_keys(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk_keys(item, found)


def _write_ledger(store: Path, tombstones: dict) -> None:
    path = store / "tombstones" / "index.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"v": 1, "tombstones": tombstones}, ensure_ascii=False,
                   sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _knowledge_tombstone(uid: str, slug: str) -> dict:
    return {
        "kind": "knowledge",
        "slug": slug,
        "deleted_at": "2026-12-01T00:00:00Z",
        "max_rev_seq": 3,
        "last_rev_oid": "v1:" + "c" * 64,
        "covered_oids": ["v1:" + "c" * 64],
        "absorbed_uids": [],
        "merged_into_uid": "",
    }


def _write_knowledge_docs(store: Path, count: int = 18) -> dict:
    """合成 `count` 篇遗留 knowledge 文档 + 2 个 k_revs 分片；返回字节快照。"""
    knowledge = store / "knowledge"
    k_revs = store / "k_revs"
    knowledge.mkdir(parents=True, exist_ok=True)
    k_revs.mkdir(parents=True, exist_ok=True)
    for index in range(1, count + 1):
        slug = f"legacy-k{index:02d}"
        uid = hashlib.md5(slug.encode("utf-8")).hexdigest()
        text = (
            "---\n"
            "schema_version: 1\n"
            f'k_uid: "{uid}"\n'
            f"k_slug: {slug}\n"
            f"rev_seq: {index}\n"
            f'title: "{slug} 遗留教程"\n'
            "domain: retrieval\n"
            'aliases: ["Legacy"]\n'
            'valid_for: "遗留迁移输入"\n'
            f'head_rev_oid: "v1:{"a" * 64}"\n'
            f'parent_oids: ["v1:{"b" * 64}"]\n'
            f'ancestor_oids: ["v1:{"b" * 64}"]\n'
            "absorbed_uids: []\n"
            'sec_last_rev: {"S1": {"rev_oid": "v1:' + "a" * 64 + '", "rev_seq": 1}}\n'
            "updated_at: 2026-12-01T00:00:00Z\n"
            "last_actor: legacy-actor\n"
            'last_model: "legacy-model"\n'
            "---\n\n"
            "## 1. 知识脉络总纲 (Pedagogical Spine)\n"
            f"- 核心定论 (Summary): {slug} 一句话总纲\n"
            "- 章节脉络 (Chapters):\n"
            "  - [S1] 机制节 (mechanism) — 遗留洞见\n\n"
            "## 2. 专题教程正文 (Tutorial Chapters)\n\n"
            "### [S1] (role=mechanism) 机制节\n"
            "- 核心洞察: 遗留洞见\n"
            "- 正文: 首行正文\n"
            "  续行正文\n"
            "- 典型例证 1: 算例\n"
            "  - 场景: 场景描述\n"
            "  - 结论: 结论描述\n\n"
            "## 3. 知识关系与溯源锚点 (Relations & Frozen Provenance)\n\n"
            "### 关联知识边 (Semantic Relations)\n"
            f"- [related] {slug} ({uid}) — 自关联说明\n\n"
            "### 冻结来源锚点 (Frozen Origin Topics)\n"
            f"- alpha ({uid}) — 来源摘要\n"
        )
        (knowledge / f"{slug}.md").write_text(text, encoding="utf-8")
    for index in range(1, 3):
        (k_revs / f"krev-{index:016x}.md").write_text(
            f"<!-- topicdock-krev: {{\"v\":1,\"n\":{index}}} -->\n\n# Knowledge Revision {index:016x}\n",
            encoding="utf-8",
        )
    return {
        "knowledge": _snapshot_tree(knowledge),
        "k_revs": _snapshot_tree(k_revs),
    }


def _legacy_topic_blocks(statement: str = "遗留主题结论") -> list:
    return [
        topicdock.HopBlock(
            item_id="C1", op="create", status="verified",
            fields={"结论正文": statement, "一句话依据": "历史依据"},
        )
    ]


def _write_legacy_topic(
    store: Path, topic_id: str, hop_id: str, *, knowledge_refs=None,
    statement: str = "遗留主题结论", created_at: str = "2026-11-01T00:00:00Z",
) -> Path:
    """在尚无 DB 的 store 里落一篇合法 topic md + hop 分片（可带 knowledge_refs）。"""
    blocks = _legacy_topic_blocks(statement)
    header = {
        "v": 1,
        "hop_id": hop_id,
        "topic_origin": topic_id,
        "title": f"{topic_id} 主题标题",
        "parents": [],
        "session_id": "ses-legacy",
        "created_at": created_at,
        "actor": "tester",
        "summary": f"{topic_id} 首跳",
        "next_focus": "",
        "artifacts": [],
    }
    if knowledge_refs is not None:
        header["knowledge_refs"] = knowledge_refs
    hop_path = store / "hops" / topicdock.hop_file_name(hop_id)
    hop_path.parent.mkdir(parents=True, exist_ok=True)
    hop_text = topicdock.render_hop_md(topicdock.HopDoc(header=header, blocks=blocks))
    topicdock.atomic_write_text(hop_path, hop_text)
    hop_sha = _sha256_text(hop_text)
    doc = topicdock.TopicDoc(topic_id=topic_id, title=header["title"])
    topicdock.apply_hop(doc, dict(header, sha12=hop_sha[:12]), blocks)
    doc.latest.sha12 = hop_sha[:12]
    tags = {"C1": topicdock.format_trace_tag([hop_id])}
    md_path = store / "topics" / f"{topic_id}.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    topicdock.atomic_write_text(md_path, topicdock.render_topic_md(doc, tags))
    return md_path


def _topic_save(store: Path, tmp: Path, topic_id: str = "alpha",
                statement: str = "首条结论", session: str = "ses-01",
                base_hop=None, base_sha=None, flags=()):
    payload = {
        "topic_id": topic_id,
        "title": f"{topic_id} 主题标题",
        "base_hop": base_hop,
        "base_sha": base_sha,
        "session_id": session,
        "actor": "tester",
        "summary": "推进",
        "mutations": [{
            "op": "create", "track": "C", "statement": statement,
            "evidence_status": "verified", "basis": "依据",
        }],
    }
    return run_save(store, payload, tmp, *flags)


def _knowledge_ref(uid: str = "a" * 32, slug: str = "bm25-intuition") -> dict:
    return {
        "k_uid": uid,
        "k_slug": slug,
        "rev_oid": "v1:" + "b" * 64,
        "note": "遗留绑定",
    }


def _legacy_k_delete_journal(store: Path, rel: str = "knowledge/legacy-k01.md") -> dict:
    ledger = {"c" * 32: _knowledge_tombstone("c" * 32, "legacy-k01")}
    target = json.dumps({"v": 1, "tombstones": ledger}, ensure_ascii=False,
                        sort_keys=True, indent=2) + "\n"
    path = store / rel
    expected = _sha256_file(path) if path.is_file() else "0" * 64
    return {
        "v": 2,
        "op": "k_delete",
        "deleted_uids": ["c" * 32],
        "ledger": ledger,
        "expected_ledger_sha": _sha256_file(store / "tombstones" / "index.json")
        if (store / "tombstones" / "index.json").is_file() else "MISSING",
        "target_ledger_sha": _sha256_text(target),
        "deferred": [{"path": rel, "expected_sha": expected}],
    }


def _legacy_k_merge_journal(store: Path, rel: str = "knowledge/legacy-k01.md") -> dict:
    path = store / rel
    md = path.read_text(encoding="utf-8") if path.is_file() else "legacy"
    return {
        "v": 2,
        "op": "k_merge",
        "dst_k_uid": "d" * 32,
        "dst_slug": "legacy-k02",
        "new_rev_oid": "v1:" + "e" * 64,
        "old_dst_md_path": "knowledge/legacy-k02.md",
        "old_dst_md": md,
        "old_dst_md_sha": _sha256_file(path) if path.is_file() else "0" * 64,
        "new_dst_md_sha": "1" * 64,
        "new_krev_path": "k_revs/krev-0000000000000001.md",
        "created_krev": False,
        "new_krev_sha": "2" * 64,
        "deleted_uids": ["c" * 32],
        "ledger": {},
        "deferred": [{"path": rel, "expected_sha": _sha256_file(path)
                      if path.is_file() else "0" * 64}],
    }


def _legacy_import_journal(store: Path, rel: str = "knowledge/legacy-k01.md") -> dict:
    ledger = {"c" * 32: _knowledge_tombstone("c" * 32, "legacy-k01")}
    target = json.dumps({"v": 1, "tombstones": ledger}, ensure_ascii=False,
                        sort_keys=True, indent=2) + "\n"
    path = store / rel
    return {
        "v": 2,
        "op": "import_propagate",
        "ledger": ledger,
        "expected_ledger_sha": _sha256_file(store / "tombstones" / "index.json")
        if (store / "tombstones" / "index.json").is_file() else "MISSING",
        "target_ledger_sha": _sha256_text(target),
        "plan": [{
            "kind": "knowledge", "uid": "c" * 32, "slug": "legacy-k01",
            "action": "unlink", "md_path": rel,
            "expected_md_sha": _sha256_file(path),
        }],
    }


def _write_pending(store: Path, data: dict) -> Path:
    path = store / ".topicdock-tombstone-pending.json"
    path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


class LegacyTestCase(TopicDockTestCase):
    """在共享隔离之上再隔离 XDG_STATE_HOME / 水位目录 / 会话环境变量。"""

    def setUp(self) -> None:
        super().setUp()
        self._env_backup = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        self.xdg_dir = self.tmp_root / "xdg-state"
        self.state_dir = self.xdg_dir / "topicdock"
        self.watermark_dir = self.tmp_root / "watermarks"
        self.xdg_dir.mkdir()
        self.watermark_dir.mkdir()
        os.environ["XDG_STATE_HOME"] = str(self.xdg_dir)
        os.environ["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_dir)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _clean_env(self, extra=None) -> dict:
        env = dict(os.environ)
        for key in _ENV_KEYS:
            env.pop(key, None)
        env["HOME"] = str(self.home_dir)
        env["XDG_STATE_HOME"] = str(self.xdg_dir)
        env["TOPICDOCK_WATERMARK_DIR"] = str(self.watermark_dir)
        if extra:
            env.update(extra)
        return env

    def _run_hook(self, args, *, extra_env=None, stdin=None):
        hook = Path(__file__).resolve().parent.parent.parent / "scripts" / "topicdock_hook.py"
        return subprocess.run(
            [sys.executable, str(hook), *args],
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._clean_env(extra_env),
            cwd=str(self.workspace_dir),
            timeout=15,
        )

    def _wm_path(self, client: str, session_id: str) -> Path:
        return self.watermark_dir / topicdock._watermark_file_name(client, session_id)

    def _write_wm(self, client: str, session_id: str, payload: dict) -> Path:
        path = self._wm_path(client, session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
                        + "\n", encoding="utf-8")
        return path

    def _topic_row(self, store: Path, topic_id: str = "alpha"):
        conn = topicdock.get_or_create_db(topicdock.StoreContext(store))
        try:
            return conn.execute(
                "SELECT head_hop, md_sha256 FROM topics WHERE topic_id=?",
                (topic_id,),
            ).fetchone()
        finally:
            conn.close()


class TestStrippedSchemaAndOutputs(LegacyTestCase):
    def test_init_and_db_schema_drop_knowledge_tables(self):
        store = make_store()
        # 全新 store 不创建 knowledge/ 与 k_revs/
        self.assertFalse((store / "knowledge").exists())
        self.assertFalse((store / "k_revs").exists())
        code, saved = _topic_save(store, self.tmp_root)
        self.assertEqual(code, 0, saved)
        conn = sqlite3.connect(str(store / "topicdock.db"))
        try:
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                )
            }
        finally:
            conn.close()
        self.assertEqual(tables & set(_KNOWLEDGE_TABLES), set())
        for name in ("topics", "hops", "hop_edges", "item_hops", "item_links",
                     "undo_stack", "meta", "topic_fts"):
            self.assertIn(name, tables)

    def test_removed_output_keys_absent_from_every_output(self):
        store = make_store()
        code, first = _topic_save(store, self.tmp_root)
        self.assertEqual(code, 0, first)
        os.environ["TOPICDOCK_SESSION_ID"] = "s-keys"
        os.environ["TOPICDOCK_CLIENT"] = "generic"
        outputs = []
        for argv in (
            ["use", "alpha", "--store-dir", str(store), "--json"],
            ["view", "alpha", "--store-dir", str(store), "--json"],
            ["match", "--topic", "首条", "--store-dir", str(store), "--json"],
            ["doctor", "--store-dir", str(store), "--json"],
            ["export", "--out", str(self.tmp_root / "exp-keys"),
             "--format", "bagit", "--store-dir", str(store), "--json"],
        ):
            code, data = run_cli_json(argv)
            self.assertEqual(code, 0, (argv, data))
            outputs.append(data)
        code, amended = _topic_save(
            store, self.tmp_root, base_hop=first["head_hop"],
            base_sha=first["base_sha"], statement="修订结论",
            session="ses-01", flags=("--amend",),
        )
        self.assertEqual(code, 0, amended)
        outputs.append(amended)
        found: set = set()
        for payload in outputs:
            _walk_keys(payload, found)
        self.assertEqual(found & _REMOVED_OUTPUT_KEYS, set())
        doctor = outputs[3]
        names = [check["name"] for check in doctor["checks"]]
        self.assertNotIn("knowledge_index", names)
        self.assertNotIn("legacy_pending", names)  # 健康库零告警项（其余输出不变）


class TestLoudRejections(LegacyTestCase):
    def test_td_k_any_invocation_exit7_pointer_and_zero_writes(self):
        store = make_store()
        for argv in (
            ["k", "list", "--json"],
            ["k", "save", "--stdin", "--json"],
            ["k", "use", "bm25-intuition", "--json"],
            ["k", "view", "1", "--json"],
            ["k", "match", "--query", "BM25", "--json"],
            ["k", "delete", "1", "--json"],
            ["k", "merge", "a", "b", "--json"],
            ["--store-dir", str(store), "--json", "k", "list"],
        ):
            code, data = run_cli_json(argv)
            self.assertEqual(code, 7, (argv, data))
            self.assertEqual(data["status"], "INVALID_INPUT")
            self.assertIn("knowledgedock", data["error"])
            self.assertEqual(len(data["error"].splitlines()), 1)
        self.assertFalse((store / "topicdock.db").exists())  # 0 写盘（未触发自愈）
        self.assertFalse((store / "knowledge").exists())

    def test_td_save_knowledge_keys_exit7_zero_writes(self):
        store = make_store()
        code, first = _topic_save(store, self.tmp_root)
        self.assertEqual(code, 0, first)
        tree_before = _store_state(store)
        base_payload = {
            "topic_id": "alpha",
            "base_hop": first["head_hop"],
            "base_sha": first["base_sha"],
            "session_id": "ses-01",
            "actor": "tester",
            "summary": "尝试携带知识载荷",
            "mutations": [{"op": "create", "track": "Q", "statement": "问题"}],
        }
        for key, value in (
            ("knowledge_mutations", []),
            ("knowledge_refs", []),
            ("refresh_knowledge_refs", True),
        ):
            payload = dict(base_payload, **{key: value})
            code, data = run_save(store, payload, self.tmp_root)
            self.assertEqual(code, 7, (key, data))
            self.assertEqual(data["status"], "INVALID_INPUT")
            self.assertIn("knowledgedock", data["error"])
            self.assertIn(key, data["error"])
            self.assertEqual(len(data["error"].splitlines()), 1)
        self.assertEqual(_store_state(store), tree_before)  # 0 写盘

    def test_td_match_scope_loud_rejection_and_topic_paths_work(self):
        store = make_store()
        code, saved = _topic_save(store, self.tmp_root)
        self.assertEqual(code, 0, saved)
        tree_before = _store_state(store)
        for scope in ("knowledge", "all"):
            code, data = run_cli_json(
                ["match", "--topic", "首条", "--scope", scope,
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 7, (scope, data))
            self.assertEqual(data["status"], "INVALID_INPUT")
            self.assertIn("knowledgedock", data["error"])
            self.assertIn(scope, data["error"])
            self.assertEqual(len(data["error"].splitlines()), 1)
        self.assertEqual(_store_state(store), tree_before)
        for argv in (
            ["match", "--topic", "首条", "--store-dir", str(store), "--json"],
            ["match", "--topic", "首条", "--scope", "topic",
             "--store-dir", str(store), "--json"],
        ):
            code, data = run_cli_json(argv)
            self.assertEqual(code, 0, (argv, data))
            self.assertEqual(data["status"], "OK")
            self.assertNotIn("knowledge", data)
            self.assertNotIn("knowledge_unavailable", data)

    def test_td_export_scope_knowledge_loud_rejection(self):
        store = make_store()
        _topic_save(store, self.tmp_root)
        out = self.tmp_root / "exp-knowledge"
        code, data = run_cli_json(
            ["export", "--out", str(out), "--scope", "knowledge",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertIn("knowledgedock", data["error"])
        self.assertFalse(out.exists())


class TestLegacyStoreTolerance(LegacyTestCase):
    def _published_topic_store(self, topic_id: str = "alpha"):
        store = make_store()
        code, saved = _topic_save(store, self.tmp_root, topic_id)
        self.assertEqual(code, 0, saved)
        return store, saved

    def test_knowledge_trees_never_deleted_or_quarantined_across_heals(self):
        store, _saved = self._published_topic_store()
        snap = _write_knowledge_docs(store)
        _write_ledger(store, {"c" * 32: _knowledge_tombstone("c" * 32, "legacy-k01")})
        for argv in (
            ["save", "--help"],
        ):
            pass
        # 多次触发 heal 的读写命令：knowledge/ 与 k_revs/ 字节恒等
        for argv in (
            ["use", "alpha", "--store-dir", str(store), "--json"],
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"],
            ["doctor", "--store-dir", str(store), "--json"],
            ["list", "--store-dir", str(store), "--json"],
        ):
            code, data = run_cli_json(argv)
            self.assertEqual(code, 0, (argv, data))
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        self.assertEqual(_snapshot_tree(store / "k_revs"), snap["k_revs"])
        # 冲突副本/隔离文件不得出现
        self.assertEqual(list((store / "knowledge").glob("*.corrupt")), [])

    def test_tombstone_kind_knowledge_roundtrip_preserved(self):
        store, _saved = self._published_topic_store()
        knowledge_entry = _knowledge_tombstone("c" * 32, "legacy-k01")
        _write_ledger(store, {"c" * 32: knowledge_entry})
        # 发布封板（bagit export 封板 hop oid），随后 delete 写 topic 墓碑
        code, exported = run_cli_json(
            ["export", "--out", str(self.tmp_root / "seal-bag"),
             "--format", "bagit", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, exported)
        code, deleted = run_cli_json(
            ["delete", "alpha", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, deleted)
        ledger = json.loads(
            (store / "tombstones" / "index.json").read_text(encoding="utf-8")
        )["tombstones"]
        self.assertIn("alpha", ledger)
        self.assertEqual(ledger["c" * 32], knowledge_entry)
        # doctor --rebuild 与 graph export 均保留该条目
        code, _ = run_cli_json(["doctor", "--rebuild", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        ledger2 = json.loads(
            (store / "tombstones" / "index.json").read_text(encoding="utf-8")
        )["tombstones"]
        self.assertEqual(ledger2["c" * 32], knowledge_entry)

    def test_legacy_undo_blocked_then_discard_legacy_reaches_topic_entry(self):
        store, _saved = self._published_topic_store()
        snap = _write_knowledge_docs(store, count=3)
        conn = topicdock.get_or_create_db(topicdock.StoreContext(store))
        try:
            legacy_payload = {
                "pre_files": {str(store / "knowledge" / "legacy-k01.md"): "old"},
                "created": [],
                "new_hop": "",
                "amend": False,
                "k_entries": [{"k_slug": "legacy-k01", "k_uid": "c" * 32}],
            }
            topicdock.push_undo(
                conn, "k_save", "知识 legacy-k01 rev_seq 2", legacy_payload
            )
            conn.commit()
            count = conn.execute("SELECT COUNT(*) FROM undo_stack").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)
        code, blocked = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 7, blocked)
        self.assertEqual(blocked["status"], "INVALID_INPUT")
        self.assertIn("UNDO_BLOCKED", blocked["detail"])
        self.assertTrue(blocked.get("legacy_undo"))
        self.assertIn("--discard-legacy", blocked["hint"])
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # 栈未丢失（回滚恢复）：仍 2 条
        conn = topicdock.get_or_create_db(topicdock.StoreContext(store))
        try:
            count = conn.execute("SELECT COUNT(*) FROM undo_stack").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)
        # --discard-legacy 弹出并记录遗留栈顶
        code, discarded = run_cli_json(
            ["undo", "--discard-legacy", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, discarded)
        self.assertTrue(discarded["discarded"])
        self.assertEqual(discarded["action"], "discard-legacy")
        self.assertEqual(discarded["discarded_legacy"]["op_type"], "k_save")
        self.assertIn("legacy-k01", discarded["note"] + " " +
                      json.dumps(discarded["discarded_legacy"], ensure_ascii=False))
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # 下方 Topic undo 条目重新可达
        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)
        self.assertEqual(undone["op_type"], "save")
        self.assertNotIn("alpha", [row["topic_id"] for row in run_cli_json(
            ["list", "--store-dir", str(store), "--json"])[1].get("items", [])])

    def test_legacy_undo_entry_by_path_and_discard_non_legacy_refusal(self):
        store, _saved = self._published_topic_store()
        conn = topicdock.get_or_create_db(topicdock.StoreContext(store))
        try:
            topicdock.push_undo(
                conn, "save", "含知识路径的旧联合保存",
                {"pre_files": {
                    str(store / "knowledge" / "legacy-k01.md"): "old",
                    str(store / "k_revs" / "krev-0000000000000001.md"): "rev",
                }, "created": [], "new_hop": ""},
            )
            conn.commit()
        finally:
            conn.close()
        code, blocked = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 7, blocked)
        self.assertIn("UNDO_BLOCKED", blocked["detail"])
        code, discarded = run_cli_json(
            ["undo", "--discard-legacy", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, discarded)
        self.assertTrue(discarded["discarded"])
        # 现在栈顶是正常 Topic save 条目：--discard-legacy 拒绝
        code, refused = run_cli_json(
            ["undo", "--discard-legacy", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, refused)
        self.assertEqual(refused["status"], "INVALID_INPUT")
        # 正常 undo 仍可用
        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)

    def test_hop_knowledge_refs_preserved_across_save_merge_export_import(self):
        store = make_store()
        ref = _knowledge_ref()
        _write_legacy_topic(store, "alpha", "H001", knowledge_refs=[ref])
        _write_legacy_topic(store, "beta", "H002", knowledge_refs=[
            _knowledge_ref("f" * 32, "other-slug")
        ], statement="beta 结论")
        # 首次 heal 重建纳管；hop 文件与 knowledge_refs 原样保留
        code, data = run_cli_json(["use", "alpha", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, data)
        hop1 = store / "hops" / "hop-001.md"
        header1 = topicdock.parse_hop_md(hop1.read_text(encoding="utf-8")).header
        self.assertEqual(header1["knowledge_refs"], [ref])
        # 新 hop 继承未知扩展键
        payload = {
            "topic_id": "alpha",
            "base_hop": "H001",
            "base_sha": _sha256_text((store / "topics" / "alpha.md").read_text(encoding="utf-8")),
            "session_id": "ses-01",
            "actor": "tester",
            "summary": "第二跳",
            "mutations": [{"op": "create", "track": "Q", "statement": "新问题"}],
        }
        code, saved = run_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, saved)
        head = saved["head_hop"]
        header2 = topicdock.parse_hop_md(
            (store / "hops" / topicdock.hop_file_name(head)).read_text(encoding="utf-8")
        ).header
        self.assertEqual(header2["knowledge_refs"], [ref])
        # merge：两亲扩展键保序并集
        code, merged = run_cli_json(
            ["merge", "beta", "alpha", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, merged)
        merged_header = topicdock.parse_hop_md(
            (store / "hops" / topicdock.hop_file_name(merged["head_hop"]))
            .read_text(encoding="utf-8")
        ).header
        refs = merged_header["knowledge_refs"]
        self.assertEqual(refs[0], ref)
        self.assertEqual(refs[1]["k_uid"], "f" * 32)
        # BagIt export/import 原样保留 hop knowledge_refs
        bundle = self.tmp_root / "ref-bag"
        code, exported = run_cli_json(
            ["export", "--out", str(bundle), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, exported)
        imported_store = self.tmp_root / "ref-import" / ".topicdock"
        os.environ["HOME"] = str(self.tmp_root / "ref-home")
        (self.tmp_root / "ref-home").mkdir()
        (self.tmp_root / "ref-import").mkdir()
        os.chdir(self.tmp_root / "ref-import")
        code, init = run_cli_json(["init", "--scope", "local", "--path",
                                   str(imported_store), "--json"])
        self.assertEqual(code, 0, init)
        code, imported = run_cli_json(
            ["import", "--from", str(bundle), "--store-dir", str(imported_store),
             "--json"]
        )
        self.assertEqual(code, 0, imported)
        self.assertIn("alpha", imported["topics_imported"])
        hop_files = sorted((imported_store / "hops").glob("hop-*.md"))
        self.assertTrue(hop_files)
        self.assertTrue(any(
            "knowledge_refs" in topicdock.parse_hop_md(p.read_text(encoding="utf-8")).header
            for p in hop_files
        ))

    def test_legacy_dual_dimension_bagit_import_skips_knowledge_files(self):
        source = self.tmp_root / "legacy-source"
        _write_legacy_topic(source, "gamma", "H001", statement="导入主题结论")
        store = make_store()
        # 合成旧双维 BagIt 包（含 2 个 knowledge md + kind:knowledge 墓碑）
        bag = self.tmp_root / "legacy-bag"
        data = bag / "data"
        files = {
            "topics/gamma.md": (source / "topics" / "gamma.md").read_text(encoding="utf-8"),
            "hops/hop-001.md": (source / "hops" / "hop-001.md").read_text(encoding="utf-8"),
            "knowledge/legacy-k01.md": "---\nlegacy knowledge one\n---\n",
            "knowledge/legacy-k02.md": "---\nlegacy knowledge two\n---\n",
        }
        entry = _knowledge_tombstone("c" * 32, "legacy-k01")
        files["tombstones/index.json"] = json.dumps(
            {"v": 1, "tombstones": {"c" * 32: entry}},
            ensure_ascii=False, sort_keys=True, indent=2,
        ) + "\n"
        manifest_lines = []
        for rel, text in sorted(files.items()):
            target = data / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            manifest_lines.append(
                f"{hashlib.sha256(text.encode('utf-8')).hexdigest()}  data/{rel}"
            )
        (bag / "bagit.txt").write_text(
            "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n", encoding="utf-8"
        )
        (bag / "bag-info.txt").write_text("Bag-Software-Agent: topicdock\n", encoding="utf-8")
        (bag / "manifest-sha256.txt").write_text(
            "\n".join(manifest_lines) + "\n", encoding="utf-8"
        )
        # 本地旧 knowledge 目录：导入时绝不可触碰
        local_snap = _write_knowledge_docs(store, count=2)
        code, dry = run_cli_json(
            ["import", "--from", str(bag), "--dry-run",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, dry)
        self.assertEqual(dry["skipped_legacy_knowledge_files"], 2)
        self.assertEqual(dry["incoming_knowledge"], [])
        self.assertEqual(dry["incoming_topics"], ["gamma"])
        code, imported = run_cli_json(
            ["import", "--from", str(bag), "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, imported)
        self.assertEqual(imported["skipped_legacy_knowledge_files"], 2)
        self.assertEqual(imported["topics_imported"], ["gamma"])
        self.assertEqual(_snapshot_tree(store / "knowledge"), local_snap["knowledge"])
        self.assertFalse((store / "knowledge" / "legacy-k02.md").read_text(
            encoding="utf-8").startswith("---\nlegacy"))  # 本地文件未被覆盖
        ledger = json.loads(
            (store / "tombstones" / "index.json").read_text(encoding="utf-8")
        )["tombstones"]
        self.assertEqual(ledger["c" * 32], entry)

    def test_legacy_watermark_knowledge_key_ignored_by_hook_and_recorder(self):
        store = make_store()
        code, saved = _topic_save(store, self.tmp_root)
        self.assertEqual(code, 0, saved)
        row = self._topic_row(store)
        legacy_wm = {
            "v": 1,
            "store_root": str(store.resolve()),
            "updated_at": "2026-12-01T00:00:00Z",
            "topics": {
                "alpha": {
                    "head_hop": "H000",
                    "base_sha": "0" * 64,
                    "unverified": False,
                    "seen_at": "2026-12-01T00:00:00Z",
                    "active": True,
                    "known_bound_k": {"c" * 32: {"rev_oid": "v1:" + "b" * 64}},
                }
            },
            "knowledge": {
                "c" * 32: {
                    "k_slug": "legacy-k01",
                    "head_rev_oid": "v1:" + "a" * 64,
                    "base_sha": "0" * 64,
                    "unverified": False,
                    "seen_at": "2026-12-01T00:00:00Z",
                    "active": True,
                    "known_extensions": [],
                }
            },
        }
        wm_path = self._write_wm("generic", "s-legacy-wm", legacy_wm)
        proc = self._run_hook(
            ["probe", "--session-id", "s-legacy-wm", "--client", "generic",
             "--format", "json"]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(payload["status"], "OK")
        self.assertTrue(payload["changed"])  # 仅 topic advanced
        self.assertEqual([item["kind"] for item in payload["items"]], ["topic"])
        for item in payload["items"]:
            self.assertNotIn("bound", item)
            self.assertNotIn("k_uid", json.dumps(item, ensure_ascii=False))
        pointer = self._run_hook(
            ["probe", "--session-id", "s-legacy-wm", "--client", "generic",
             "--format", "pointer"]
        ).stdout.decode("utf-8")
        self.assertIn("alpha", pointer)
        self.assertNotIn("knowledge", pointer)
        self.assertNotIn("bound_knowledge", pointer)
        self.assertNotIn("topicdock k", pointer)
        # 引擎 recorder 读取旧水位：忽略并原样保留 legacy knowledge 键（0 删除），刷新 topic
        os.environ["TOPICDOCK_SESSION_ID"] = "s-legacy-wm"
        os.environ["TOPICDOCK_CLIENT"] = "generic"
        code, used = run_cli_json(
            ["use", "alpha", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, used)
        wm = json.loads(wm_path.read_text(encoding="utf-8"))
        self.assertEqual(wm["knowledge"], legacy_wm["knowledge"])
        self.assertEqual(wm["topics"]["alpha"]["head_hop"], row["head_hop"])
        # 遗留 known_bound_k 只读忽略、原样保留（0 删除），不被查询或清理
        self.assertEqual(
            wm["topics"]["alpha"]["known_bound_k"],
            legacy_wm["topics"]["alpha"]["known_bound_k"],
        )
        # 新水位不再写 knowledge 键
        os.environ["TOPICDOCK_SESSION_ID"] = "s-fresh-wm"
        code, _ = run_cli_json(["use", "alpha", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        fresh = json.loads(
            self._wm_path("generic", "s-fresh-wm").read_text(encoding="utf-8")
        )
        self.assertEqual(set(fresh), {"v", "store_root", "updated_at", "topics"})
        self.assertEqual(
            set(fresh["topics"]["alpha"]),
            {"head_hop", "base_sha", "unverified", "seen_at", "active"},
        )


class TestLegacyPendingRelocationMatrix(LegacyTestCase):
    """§1.1 AC2 matrix a–e + 宽化谓词 + 后缀不覆写 + abort/forward 语义。"""

    def _fresh_published(self, topic_id="alpha"):
        store = make_store()
        code, saved = _topic_save(store, self.tmp_root, topic_id)
        self.assertEqual(code, 0, saved)
        return store, saved

    def test_matrix_a_heal_commands_exit0_evidence_survives_live_slot_reusable(self):
        store, first = self._fresh_published()
        snap = _write_knowledge_docs(store, count=4)
        _write_ledger(store, {"c" * 32: _knowledge_tombstone("c" * 32, "legacy-k01")})
        # (1) 遗留 k_delete 日志 + 触发 heal 的 topicdock save
        journal = _legacy_k_delete_journal(store)
        _write_pending(store, journal)
        code, saved = _topic_save(
            store, self.tmp_root, base_hop=first["head_hop"],
            base_sha=first["base_sha"], statement="第二跳结论", session="ses-01",
        )
        self.assertEqual(code, 0, saved)
        legacy1 = store / ".topicdock-tombstone-pending-legacy.json"
        self.assertTrue(legacy1.is_file())
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        self.assertEqual(json.loads(legacy1.read_text(encoding="utf-8")), journal)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # doctor 告警且不破坏 Topic 操作
        code, doc = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc)
        warn = [c for c in doc["checks"] if c["name"] == "legacy_pending"][0]
        self.assertEqual(warn["status"], "warning")
        self.assertEqual(
            [item["name"] for item in warn["legacy_pending"]],
            [".topicdock-tombstone-pending-legacy.json"],
        )
        # (2) 第二份遗留日志（k_merge）+ 触发 heal 的 topicdock delete（另一主题）
        code, beta = _topic_save(store, self.tmp_root, "beta")
        self.assertEqual(code, 0, beta)
        merge_journal = _legacy_k_merge_journal(store)
        _write_pending(store, merge_journal)
        code, deleted = run_cli_json(
            ["delete", "beta", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, deleted)
        legacy2 = store / ".topicdock-tombstone-pending-legacy-2.json"
        self.assertTrue(legacy2.is_file())
        self.assertEqual(json.loads(legacy2.read_text(encoding="utf-8")), merge_journal)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # (3) 知识项 import_propagate 日志 + 触发 heal 的 topicdock import
        import_journal = _legacy_import_journal(store)
        _write_pending(store, import_journal)
        # 准备一个最小的合法 bagit 导入包（topic-only 空 payload 不允许，放一个 tombstone 文件）
        bag = self.tmp_root / "matrix-a-bag"
        data = bag / "data"
        (data / "tombstones").mkdir(parents=True)
        ledger_text = json.dumps(
            {"v": 1, "tombstones": {}}, ensure_ascii=False, sort_keys=True, indent=2
        ) + "\n"
        (data / "tombstones" / "index.json").write_text(ledger_text, encoding="utf-8")
        digest = hashlib.sha256(ledger_text.encode("utf-8")).hexdigest()
        (bag / "manifest-sha256.txt").write_text(
            f"{digest}  data/tombstones/index.json\n", encoding="utf-8"
        )
        code, imported = run_cli_json(
            ["import", "--from", str(bag), "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, imported)
        legacy3 = store / ".topicdock-tombstone-pending-legacy-3.json"
        self.assertTrue(legacy3.is_file())
        self.assertEqual(json.loads(legacy3.read_text(encoding="utf-8")), import_journal)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # (4) 后续 topicdock save --amend 正常（live slot 可复用，-legacy 文件不阻塞）
        head_code, mounted = run_cli_json(
            ["use", "alpha", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(head_code, 0, mounted)
        code, amended = _topic_save(
            store, self.tmp_root, base_hop=mounted["head_hop"],
            base_sha=mounted["base_sha"], statement="amend 结论", session="ses-01",
            flags=("--amend",),
        )
        self.assertEqual(code, 0, amended)
        self.assertTrue(amended["amend"])
        # amend-pending（纯 topic，无 k_entries）提交后删除，不产生 -legacy
        self.assertFalse((store / ".topicdock-amend-pending.json").exists())
        self.assertFalse((store / ".topicdock-amend-pending-legacy.json").exists())
        # 所有遗留证据仍在
        for path in (legacy1, legacy2, legacy3):
            self.assertTrue(path.is_file())
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # (5) follow-up Topic 墓碑删除日志仍走 live 槽正常写入/收敛
        code, exported = run_cli_json(
            ["export", "--out", str(self.tmp_root / "matrix-a-seal"),
             "--format", "bagit", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, exported)
        code, deleted_alpha = run_cli_json(
            ["delete", "alpha", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, deleted_alpha)
        ledger = json.loads(
            (store / "tombstones" / "index.json").read_text(encoding="utf-8")
        )["tombstones"]
        self.assertIn("alpha", ledger)
        self.assertEqual(ledger["c" * 32], _knowledge_tombstone("c" * 32, "legacy-k01"))
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])

    def test_matrix_b_k_entries_amend_pending_with_topic_window_survives(self):
        store, first = self._fresh_published()
        snap = _write_knowledge_docs(store, count=2)
        hop_path = store / "hops" / "hop-001.md"
        hop = topicdock.parse_hop_md(hop_path.read_text(encoding="utf-8"))
        hop.header["summary"] = "amend 崩溃窗口新摘要"
        topicdock.atomic_write_text(hop_path, topicdock.render_hop_md(hop))
        new_sha = _sha256_file(hop_path)
        k_entry = {
            "k_slug": "legacy-k01", "k_uid": "c" * 32,
            "old_rev_oid": "v1:" + "a" * 64,
            "new_rev_oid": "v1:" + "b" * 64,
            "expected_md_sha": "9" * 64,
        }
        pending = {
            "hop_id": "H001", "expected_sha": new_sha, "k_entries": [k_entry],
        }
        (store / ".topicdock-amend-pending.json").write_text(
            json.dumps(pending), encoding="utf-8"
        )
        # 触发 heal 的命令：候选 topic 窗口被合法化，Topic 幸存
        code, saved = _topic_save(store, self.tmp_root, "gamma")
        self.assertEqual(code, 0, saved)
        code, view = run_cli_json(
            ["view", "alpha", "--hop", "H001", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, view)
        self.assertEqual(view["header"]["summary"], "amend 崩溃窗口新摘要")
        row = self._topic_row(store, "alpha")
        self.assertIsNotNone(row)  # 未被 cascade 删除
        self.assertFalse((store / ".topicdock-amend-pending.json").exists())
        legacy = store / ".topicdock-amend-pending-legacy.json"
        self.assertTrue(legacy.is_file())
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), pending)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        # 幂等：再跑一轮 heal 不产生 -legacy-2，也不改写/删除既有 -legacy
        before = legacy.read_bytes()
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse((store / ".topicdock-amend-pending-legacy-2.json").exists())
        self.assertEqual(legacy.read_bytes(), before)
        # 医生告警列出 k_entries 遗留文件
        code, doc = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc)
        warn = [c for c in doc["checks"] if c["name"] == "legacy_pending"][0]
        self.assertEqual(warn["status"], "warning")
        self.assertIn(".topicdock-amend-pending-legacy.json",
                      [item["name"] for item in warn["legacy_pending"]])

    def test_matrix_b2_k_entries_dict_tolerance_and_collision_suffix(self):
        store, _first = self._fresh_published()
        _write_knowledge_docs(store, count=2)
        hop_path = store / "hops" / "hop-001.md"
        hop = topicdock.parse_hop_md(hop_path.read_text(encoding="utf-8"))
        hop.header["summary"] = "dict 形态 k_entries 窗口"
        topicdock.atomic_write_text(hop_path, topicdock.render_hop_md(hop))
        new_sha = _sha256_file(hop_path)
        # 预先占用 -legacy.json：迁移必须取 -legacy-2，且不覆写既有文件
        sentinel = store / ".topicdock-amend-pending-legacy.json"
        sentinel.write_text("KEEP-ME\n", encoding="utf-8")
        pending = {
            "hop_id": "H001", "expected_sha": new_sha,
            "k_entries": {"k1": {"k_slug": "legacy-k01", "k_uid": "c" * 32}},
        }
        (store / ".topicdock-amend-pending.json").write_text(
            json.dumps(pending), encoding="utf-8"
        )
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "KEEP-ME\n")
        legacy2 = store / ".topicdock-amend-pending-legacy-2.json"
        self.assertTrue(legacy2.is_file())
        self.assertEqual(json.loads(legacy2.read_text(encoding="utf-8")), pending)
        self.assertIsNotNone(self._topic_row(store, "alpha"))
        self.assertFalse((store / ".topicdock-amend-pending.json").exists())

    def test_matrix_c_knowledge_bearing_import_propagate_leaves_knowledge_identical(self):
        store, _first = self._fresh_published()
        snap = _write_knowledge_docs(store, count=3)
        _write_ledger(store, {"c" * 32: _knowledge_tombstone("c" * 32, "legacy-k01")})
        journal = _legacy_import_journal(store)
        _write_pending(store, journal)
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        legacy = store / ".topicdock-tombstone-pending-legacy.json"
        self.assertTrue(legacy.is_file())
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), journal)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        self.assertEqual(_snapshot_tree(store / "k_revs"), snap["k_revs"])
        self.assertEqual(list((store / "knowledge").glob("*.corrupt")), [])
        # 普通 Topic 操作继续 exit 0
        code, data = _topic_save(store, self.tmp_root, "delta")
        self.assertEqual(code, 0, data)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])

    def test_matrix_d_tombstone_legacy_collision_suffixes_never_overwrite(self):
        store, _first = self._fresh_published()
        _write_knowledge_docs(store, count=2)
        existing = store / ".topicdock-tombstone-pending-legacy.json"
        existing.write_text("ORIGINAL-LEGACY\n", encoding="utf-8")
        journal = _legacy_k_delete_journal(store)
        _write_pending(store, journal)
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(existing.read_text(encoding="utf-8"), "ORIGINAL-LEGACY\n")
        second = store / ".topicdock-tombstone-pending-legacy-2.json"
        self.assertTrue(second.is_file())
        self.assertEqual(json.loads(second.read_text(encoding="utf-8")), journal)
        self.assertFalse((store / ".topicdock-tombstone-pending-legacy-3.json").exists())
        # 再来一份 → -legacy-3
        journal2 = _legacy_k_merge_journal(store)
        _write_pending(store, journal2)
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        third = store / ".topicdock-tombstone-pending-legacy-3.json"
        self.assertTrue(third.is_file())
        self.assertEqual(json.loads(third.read_text(encoding="utf-8")), journal2)
        self.assertEqual(existing.read_text(encoding="utf-8"), "ORIGINAL-LEGACY\n")
        self.assertEqual(json.loads(second.read_text(encoding="utf-8")), journal)

    def test_matrix_e_doctor_pending_status_forward_abort_semantics(self):
        store, _first = self._fresh_published()
        snap = _write_knowledge_docs(store, count=2)
        journal = _legacy_k_delete_journal(store)
        _write_pending(store, journal)
        # status：live 槽遗留日志报告为 legacy
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertTrue(status["legacy"])
        self.assertEqual(status["op"], "k_delete")
        self.assertEqual(status["legacy_pending"][0]["name"],
                         ".topicdock-tombstone-pending.json")
        # forward 拒绝并引导 abort --yes（exit 7）
        code, denied = run_cli_json(
            ["doctor", "--pending", "forward", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, denied)
        self.assertEqual(denied["status"], "INVALID_INPUT")
        self.assertIn("abort --yes", denied["detail"])
        self.assertTrue((store / ".topicdock-tombstone-pending.json").is_file())
        # 无 --yes 预览不落盘
        code, preview = run_cli_json(
            ["doctor", "--pending", "abort", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        self.assertFalse(preview["applied"])
        self.assertTrue(preview.get("legacy"))
        self.assertTrue((store / ".topicdock-tombstone-pending.json").is_file())
        # --pending abort --yes：归档 live 日志 + 日志行 + 清告警；0 知识删除/重放
        code, aborted = run_cli_json(
            ["doctor", "--pending", "abort", "--yes", "--store-dir", str(store),
             "--json"]
        )
        self.assertEqual(code, 0, aborted)
        self.assertTrue(aborted["applied"])
        self.assertEqual(aborted["archived"], ".topicdock-tombstone-pending.json.corrupt")
        self.assertIn("detail", aborted)
        self.assertTrue((store / ".topicdock-tombstone-pending.json.corrupt").is_file())
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        code, doc = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc)
        self.assertNotIn(
            "legacy_pending", [c["name"] for c in doc["checks"]]
        )
        # 迁移后的 -legacy 文件：status 报告 legacy；abort --yes 归档并清除告警
        _write_pending(store, _legacy_k_delete_journal(store))
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        code, status2 = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status2)
        self.assertTrue(status2["legacy"])
        self.assertEqual(
            [item["name"] for item in status2["legacy_pending"]],
            [".topicdock-tombstone-pending-legacy.json"],
        )
        code, forward2 = run_cli_json(
            ["doctor", "--pending", "forward", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, forward2)
        self.assertIn("abort --yes", forward2["detail"])
        code, aborted2 = run_cli_json(
            ["doctor", "--pending", "abort", "--yes", "--store-dir", str(store),
             "--json"]
        )
        self.assertEqual(code, 0, aborted2)
        self.assertTrue(aborted2["applied"])
        self.assertIn(".topicdock-tombstone-pending-legacy.json.corrupt",
                      aborted2["legacy_archived"])
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        code, doc2 = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc2)
        self.assertNotIn(
            "legacy_pending", [c["name"] for c in doc2["checks"]]
        )

    def test_amended_pending_without_k_entries_keeps_pure_topic_semantics(self):
        store, first = self._fresh_published()
        hop_sha = _sha256_file(store / "hops" / "hop-001.md")
        pending = {"hop_id": "H001", "expected_sha": hop_sha}
        (store / ".topicdock-amend-pending.json").write_text(
            json.dumps(pending), encoding="utf-8"
        )
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse((store / ".topicdock-amend-pending.json").exists())
        self.assertFalse((store / ".topicdock-amend-pending-legacy.json").exists())
        code, doc = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc)
        self.assertNotIn(
            "legacy_pending", [c["name"] for c in doc["checks"]]
        )

    def test_knowledge_free_import_propagate_keeps_converge_semantics(self):
        store = make_store()
        # 发布两个主题，导出封板；再用含 topic 墓碑的日志触发 import_propagate
        code, alpha = _topic_save(store, self.tmp_root, "alpha", statement="alpha 结论")
        self.assertEqual(code, 0, alpha)
        code, beta = _topic_save(store, self.tmp_root, "beta", statement="beta 结论")
        self.assertEqual(code, 0, beta)
        code, exported = run_cli_json(
            ["export", "--out", str(self.tmp_root / "conv-bag"), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, exported)
        alpha_hop_oid = topicdock.compute_hop_oid(
            topicdock.parse_hop_md(
                (store / "hops" / "hop-001.md").read_text(encoding="utf-8")
            )
        )
        # 本地台账写入覆盖 alpha head 的 topic 墓碑 → 下一次 import 触发 import_propagate
        entry = {
            "kind": "topic", "slug": "alpha",
            "deleted_at": "2026-12-02T00:00:00Z", "max_rev_seq": 0,
            "last_rev_oid": alpha_hop_oid, "covered_oids": [alpha_hop_oid],
            "absorbed_uids": [], "merged_into_uid": "",
        }
        _write_ledger(store, {"alpha": entry})
        # 用一个 topic-only bagit 包（只含 tombstones）触发 import step A 传播
        bag = self.tmp_root / "conv-in"
        data = bag / "data"
        (data / "tombstones").mkdir(parents=True)
        ledger_text = json.dumps(
            {"v": 1, "tombstones": {"alpha": entry}},
            ensure_ascii=False, sort_keys=True, indent=2,
        ) + "\n"
        (data / "tombstones" / "index.json").write_text(ledger_text, encoding="utf-8")
        digest = hashlib.sha256(ledger_text.encode("utf-8")).hexdigest()
        (bag / "manifest-sha256.txt").write_text(
            f"{digest}  data/tombstones/index.json\n", encoding="utf-8"
        )
        # 清理本地台账让传入台账成为变更源，确保 propagation plan 生成
        _write_ledger(store, {})
        code, imported = run_cli_json(
            ["import", "--from", str(bag), "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, imported)
        self.assertIn("alpha", imported["deleted_locally"])
        self.assertNotIn("alpha", [r["topic_id"] for r in run_cli_json(
            ["list", "--store-dir", str(store), "--json"])[1].get("items", [])])
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        self.assertFalse((store / ".topicdock-tombstone-pending-legacy.json").exists())



class TestAC2IntegratedLegacyFixture(LegacyTestCase):
    """AC2 单一综合夹具：全量遗留工件共存下 stripped topicdock 的非破坏性端到端回归。"""

    def test_full_legacy_fixture_end_to_end(self):
        store = make_store()
        ref = _knowledge_ref()
        _write_legacy_topic(store, "alpha", "H001", knowledge_refs=[ref])
        snap = _write_knowledge_docs(store, count=18)
        knowledge_entry = _knowledge_tombstone("c" * 32, "legacy-k01")
        _write_ledger(store, {"c" * 32: knowledge_entry})
        outputs = []
        # 首次 heal 纳管磁盘主题（legacy knowledge_refs 原样保留）
        code, mounted = run_cli_json(["use", "alpha", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, mounted)
        outputs.append(mounted)
        # 主题 beta 的 undo 条目 + 其上的遗留知识维 undo 条目
        code, beta = _topic_save(store, self.tmp_root, "beta")
        self.assertEqual(code, 0, beta)
        # 遗留 k_delete 日志 live 槽 + 遗留 watermark "knowledge" 键
        journal = _legacy_k_delete_journal(store)
        _write_pending(store, journal)
        self._write_wm("generic", "s-ac2", {
            "v": 1, "store_root": str(store.resolve()),
            "updated_at": "2026-12-01T00:00:00Z",
            "topics": {
                "alpha": {
                    "head_hop": mounted["head_hop"],
                    "base_sha": mounted["base_sha"],
                    "unverified": False, "seen_at": "2026-12-01T00:00:00Z",
                    "active": True,
                }
            },
            "knowledge": {"c" * 32: {"k_slug": "legacy-k01",
                                      "head_rev_oid": "v1:" + "a" * 64}},
        })
        # doctor：heal 迁移 live 槽日志 → 告警；knowledge/ 与 k_revs/ 字节恒等
        code, doc = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc)
        outputs.append(doc)
        warn = [c for c in doc["checks"] if c["name"] == "legacy_pending"][0]
        self.assertEqual(warn["status"], "warning")
        self.assertTrue((store / ".topicdock-tombstone-pending-legacy.json").is_file())
        self.assertFalse((store / ".topicdock-tombstone-pending.json").exists())
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        self.assertEqual(_snapshot_tree(store / "k_revs"), snap["k_revs"])
        # hook：遗留 watermark 键只读忽略，无知识指针、无崩溃
        proc = self._run_hook(
            ["probe", "--session-id", "s-ac2", "--client", "generic", "--format", "json"]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        probe = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(probe["status"], "OK")
        for item in probe["items"]:
            self.assertNotIn("knowledge", json.dumps(item, ensure_ascii=False))
        # topicdock save 第二跳 exit 0；hop knowledge_refs 保留
        code, advanced = _topic_save(
            store, self.tmp_root, "beta", base_hop=beta["head_hop"],
            base_sha=beta["base_sha"], statement="第二跳结论",
        )
        self.assertEqual(code, 0, advanced)
        outputs.append(advanced)
        header = topicdock.parse_hop_md(
            (store / "hops" / "hop-001.md").read_text(encoding="utf-8")
        ).header
        self.assertEqual(header["knowledge_refs"], [ref])
        # 在最新的 Topic undo 条目之上压入遗留知识维条目
        conn = topicdock.get_or_create_db(topicdock.StoreContext(store))
        try:
            topicdock.push_undo(
                conn, "k_save", "知识 legacy-k01 rev_seq 2",
                {"pre_files": {str(store / "knowledge" / "legacy-k01.md"): "old"},
                 "created": [], "new_hop": "", "amend": False},
            )
            conn.commit()
        finally:
            conn.close()
        # 遗留 undo 条目：UNDO_BLOCKED → --discard-legacy → 下方 Topic 条目可达
        code, blocked = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 7, blocked)
        self.assertIn("UNDO_BLOCKED", blocked["detail"])
        outputs.append(blocked)
        code, discarded = run_cli_json(
            ["undo", "--discard-legacy", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, discarded)
        outputs.append(discarded)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)
        outputs.append(undone)
        # 旧双维 BagIt 包导入：Topic 载荷入库 + skipped_legacy_knowledge_files
        source = self.tmp_root / "ac2-source"
        _write_legacy_topic(source, "gamma", "H001", statement="导入主题结论")
        bag = self.tmp_root / "ac2-bag"
        data = bag / "data"
        files = {
            "topics/gamma.md": (source / "topics" / "gamma.md").read_text(encoding="utf-8"),
            "hops/hop-001.md": (source / "hops" / "hop-001.md").read_text(encoding="utf-8"),
            "knowledge/legacy-k01.md": "legacy one\n",
            "knowledge/legacy-k02.md": "legacy two\n",
            "tombstones/index.json": json.dumps(
                {"v": 1, "tombstones": {"c" * 32: knowledge_entry}},
                ensure_ascii=False, sort_keys=True, indent=2,
            ) + "\n",
        }
        manifest_lines = []
        for rel, text in sorted(files.items()):
            target = data / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            manifest_lines.append(
                f"{hashlib.sha256(text.encode('utf-8')).hexdigest()}  data/{rel}"
            )
        (bag / "manifest-sha256.txt").write_text(
            "\n".join(manifest_lines) + "\n", encoding="utf-8"
        )
        code, imported = run_cli_json(
            ["import", "--from", str(bag), "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, imported)
        outputs.append(imported)
        self.assertEqual(imported["topics_imported"], ["gamma"])
        self.assertEqual(imported["skipped_legacy_knowledge_files"], 2)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        ledger = json.loads(
            (store / "tombstones" / "index.json").read_text(encoding="utf-8")
        )["tombstones"]
        self.assertEqual(ledger["c" * 32], knowledge_entry)
        # doctor --pending abort --yes 归档 -legacy 文件并清告警；knowledge/ 不变
        code, aborted = run_cli_json(
            ["doctor", "--pending", "abort", "--yes", "--store-dir", str(store),
             "--json"]
        )
        self.assertEqual(code, 0, aborted)
        self.assertTrue(aborted["applied"])
        outputs.append(aborted)
        self.assertEqual(_snapshot_tree(store / "knowledge"), snap["knowledge"])
        code, doc2 = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, doc2)
        self.assertNotIn(
            "legacy_pending", [c["name"] for c in doc2["checks"]]
        )
        # 4 个已移除输出键从未出现
        found: set = set()
        for payload in outputs:
            _walk_keys(payload, found)
        self.assertEqual(found & _REMOVED_OUTPUT_KEYS, set())
        self.assertNotIn("knowledge_index", found)

if __name__ == "__main__":
    unittest.main()
