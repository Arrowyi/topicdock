"""Knowledge 维度测试 —— L1/L2 纯函数层 + L3 派生表与冷重建。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import signal
import sqlite3
import time
from pathlib import Path
from unittest import mock

from tests.util import (
    TopicDockTestCase,
    build_big_corpus,
    build_rich_store,
    dump_tables,
    make_store,
    run_cli,
    run_cli_json,
    run_save,
)

import topicdock

K_UID = "8f3a1c90e4b24d719a05c6e8f1234567"
TARGET_UID = "3a4b5c6d7e8f901234567890abcdef12"
ORIGIN_UID = "7c8d9e0f1a2b3c4d5e6f708192a3b4c5"
PARENT_OID = "v1:" + "11" * 32
HEAD_OID = "v1:" + "9f" * 32
EXAMPLE_BODY = "想象你要在 100 本书里找哪几页提到了「缓存穿透」。"
MECHANISM_BODY = "如果一篇文章把「缓存」重复唠叨了 100 次，它一定更好吗？"


def _example_section() -> topicdock.KnowledgeSection:
    return topicdock.KnowledgeSection(
        sec_id="S1",
        title="倒排索引与 FTS5 直觉",
        role="mental_model",
        insight="为什么全表扫描慢如翻整本书，而书尾页码表能一秒定位",
        body=EXAMPLE_BODY,
    )


def _mechanism_section() -> topicdock.KnowledgeSection:
    return topicdock.KnowledgeSection(
        sec_id="S2",
        title="BM25 打分三大直觉与算例",
        role="mechanism",
        insight="稀有词加分、唠叨词封顶、长水文打折的具体算分对账",
        body=MECHANISM_BODY,
        examples=[
            {
                "title": "短文 A vs 长水文 B 的 BM25 算分对账",
                "scenario": "短文 A（100 字，含 2 次稀罕词「穿透」）；长水文 B（2000 字，含 10 次常见词「设计」）。",
                "takeaway": "稀罕词单次基础分远高于大路货；重复次数经 k1 封顶后被篇幅打折，短文 A 稳居第一。",
            }
        ],
    )


def _example_doc() -> topicdock.KnowledgeDoc:
    doc = topicdock.KnowledgeDoc(
        k_uid=K_UID,
        k_slug="fulltext-search-and-bm25",
        rev_seq=2,
        title="全文检索 (FTS5) 与 BM25 相关性打分机制",
        domain="search-ir",
        aliases=["BM25", "FTS5", "TF-IDF", "倒排索引", "词频饱和", "长度归一化"],
        summary=(
            "倒排索引像书尾「关键词页码表」负责毫秒级圈出候选；"
            "BM25 则像「防灌水裁判」解决谁排第一。"
        ),
        valid_for="SQLite >= 3.9 FTS5 全文检索与关键词相关性排序；不适用于纯语义向量检索。",
        parent_oids=[PARENT_OID],
        ancestor_oids=[PARENT_OID],
        absorbed_uids=[],
        sec_last_rev={
            "S1": {"rev_oid": PARENT_OID, "rev_seq": 1},
            "S2": {"rev_oid": HEAD_OID, "rev_seq": 2},
        },
        updated_at="2026-12-04T08:00:00Z",
        last_actor="opencode/architect",
        last_model="opencode-go/gemini-4-argon",
        relations=[
            {
                "type": "contrasts",
                "target_slug": "sqlite-wal-sync-safety",
                "target_uid": TARGET_UID,
                "note": "检索派生虚表可随时重建，而 WAL 写盘事务需严防跨端文件撕裂。",
            }
        ],
        origin_topics=[
            {
                "topic_id": "topicdock-match-mechanism-review",
                "topic_uid": ORIGIN_UID,
                "summary": "匹配机制升级 FTS5 与 BM25 分层排序实测。",
            }
        ],
        sections=[_example_section(), _mechanism_section()],
    )
    doc.head_rev_oid = topicdock.compute_krev_oid(doc)
    return doc


def _max_sections_doc() -> topicdock.KnowledgeDoc:
    sections = [_example_section(), _mechanism_section()]
    for index in range(3, 9):
        sections.append(
            topicdock.KnowledgeSection(
                sec_id=f"S{index}",
                title=f"第 {index} 节概念",
                role="mental_model",
                insight=f"第 {index} 节的单句直觉",
                body=f"第 {index} 节正文，含有一个足够具体的例子。",
            )
        )
    doc = _example_doc()
    doc.sections = sections
    doc.head_rev_oid = topicdock.compute_krev_oid(doc)
    return doc


class TestKnowledgeCodecAndInvariants(TopicDockTestCase):
    # ---------- L1 StoreContext ----------

    def test_store_context_knowledge_paths(self):
        root = self.tmp_root / "store"
        ctx = topicdock.StoreContext(root)
        self.assertEqual(ctx.knowledge_dir, root / "knowledge")
        self.assertEqual(ctx.k_revs_dir, root / "k_revs")
        self.assertEqual(ctx.tombstones_path, root / "tombstones" / "index.json")

    def test_ensure_gitignore_fresh_store_contains_corrupt(self):
        ctx = topicdock.StoreContext(self.tmp_root / "store")
        ctx.root.mkdir(parents=True)
        ctx.ensure_gitignore()
        text = ctx.gitignore_path.read_text(encoding="utf-8")
        self.assertEqual(text, topicdock.STORE_GITIGNORE)
        self.assertIn("*.corrupt\n", text)
        for line in (
            "topicdock.db*",
            ".topicdock.lock",
            "*.tmp",
            ".topicdock-undo-pending.json",
            ".topicdock-amend-pending.json",
            ".topicdock-published.json",
        ):
            self.assertIn(line + "\n", text)

    def test_ensure_gitignore_appends_missing_line_to_old_store(self):
        ctx = topicdock.StoreContext(self.tmp_root / "store")
        ctx.root.mkdir(parents=True)
        ctx.gitignore_path.write_text(
            "topicdock.db*\n.topicdock.lock\n*.tmp\n"
            ".topicdock-undo-pending.json\n.topicdock-amend-pending.json\n"
            ".topicdock-published.json\n",
            encoding="utf-8",
        )
        ctx.ensure_gitignore()
        self.assertEqual(
            ctx.gitignore_path.read_text(encoding="utf-8"),
            topicdock.STORE_GITIGNORE,
        )

    def test_ensure_gitignore_second_call_is_no_write(self):
        ctx = topicdock.StoreContext(self.tmp_root / "store")
        ctx.root.mkdir(parents=True)
        ctx.ensure_gitignore()
        with mock.patch("topicdock.atomic_write_text") as writer:
            ctx.ensure_gitignore()
        writer.assert_not_called()

    # ---------- 17 键回合恒等 ----------

    def test_krev_oid_round_trip_example_doc(self):
        doc = _example_doc()
        parsed = topicdock.parse_knowledge_md(topicdock.render_knowledge_md(doc))
        self.assertEqual(topicdock.compute_krev_oid(parsed), doc.head_rev_oid)
        self.assertEqual(parsed.title, doc.title)
        self.assertEqual(parsed.summary, doc.summary)
        self.assertEqual(parsed.valid_for, doc.valid_for)
        self.assertEqual([s.sec_id for s in parsed.sections], ["S1", "S2"])
        self.assertEqual(parsed.sections[1].examples, _mechanism_section().examples)
        self.assertEqual(parsed.relations[0]["target_uid"], TARGET_UID)
        self.assertEqual(parsed.origin_topics[0]["topic_uid"], ORIGIN_UID)

    def test_krev_oid_round_trip_max_eight_sections(self):
        doc = _max_sections_doc()
        self.assertEqual(len(doc.sections), 8)
        parsed = topicdock.parse_knowledge_md(topicdock.render_knowledge_md(doc))
        self.assertEqual(topicdock.compute_krev_oid(parsed), doc.head_rev_oid)
        self.assertEqual([s.sec_id for s in parsed.sections], [f"S{i}" for i in range(1, 9)])

    def test_krev_oid_is_order_sensitive_for_sections(self):
        doc = _example_doc()
        original = doc.head_rev_oid
        doc.sections = list(reversed(doc.sections))
        self.assertNotEqual(topicdock.compute_krev_oid(doc), original)

    def test_unknown_frontmatter_key_is_preserved(self):
        doc = _example_doc()
        doc.frontmatter_extra = {"x_custom": "keep-me"}
        text = topicdock.render_knowledge_md(doc)
        parsed = topicdock.parse_knowledge_md(text)
        self.assertEqual(parsed.frontmatter_extra.get("x_custom"), "keep-me")

    # ---------- validate_knowledge_doc（N7a + 粒度护栏） ----------

    def test_validate_accepts_valid_doc(self):
        topicdock.validate_knowledge_doc(_example_doc())
        topicdock.validate_knowledge_doc(_max_sections_doc())

    def _assert_invalid(self, doc):
        with self.assertRaises(topicdock.InvalidInput):
            topicdock.validate_knowledge_doc(doc)

    def test_validate_k_slug_regex_and_length(self):
        doc = _example_doc()
        doc.k_slug = "Bad_Slug"
        self._assert_invalid(doc)
        doc.k_slug = "a" * 65
        self._assert_invalid(doc)

    def test_validate_domain_regex_and_length(self):
        doc = _example_doc()
        doc.domain = "Search-IR"
        self._assert_invalid(doc)
        doc.domain = "a" * 33
        self._assert_invalid(doc)

    def test_validate_scalar_limits(self):
        for attr, limit in (("title", 60), ("summary", 120), ("valid_for", 120)):
            doc = _example_doc()
            setattr(doc, attr, "字" * (limit + 1))
            self._assert_invalid(doc)
            setattr(doc, attr, "字" * limit)
            topicdock.validate_knowledge_doc(doc)

    def test_validate_aliases_limits(self):
        doc = _example_doc()
        doc.aliases = [f"a{i}" for i in range(7)]
        self._assert_invalid(doc)
        doc.aliases = ["a" * 21]
        self._assert_invalid(doc)
        doc.aliases = ["a" * 20] * 6
        topicdock.validate_knowledge_doc(doc)

    def test_validate_section_title_and_insight_limits(self):
        doc = _example_doc()
        doc.sections[0].title = "字" * 37
        self._assert_invalid(doc)
        doc = _example_doc()
        doc.sections[0].insight = "字" * 81
        self._assert_invalid(doc)

    def test_validate_relation_note_and_origin_summary_limits(self):
        doc = _example_doc()
        doc.relations[0]["note"] = "字" * 121
        self._assert_invalid(doc)
        doc = _example_doc()
        doc.origin_topics[0]["summary"] = "字" * 121
        self._assert_invalid(doc)

    def test_validate_rejects_too_many_sections(self):
        doc = _example_doc()
        doc.sections = doc.sections + [
            topicdock.KnowledgeSection(
                sec_id=f"S{i}", title=f"节 {i}", role="mental_model", insight="直觉"
            )
            for i in range(3, 10)
        ]
        self.assertEqual(len(doc.sections), 9)
        self._assert_invalid(doc)

    def test_validate_mechanism_requires_example(self):
        doc = _example_doc()
        doc.sections[1].examples = []
        self._assert_invalid(doc)

    def test_validate_rejects_too_many_examples(self):
        doc = _example_doc()
        doc.sections[1].examples = [
            {"title": f"算例 {i}", "scenario": "场景", "takeaway": "结论"}
            for i in range(3)
        ]
        self._assert_invalid(doc)

    def test_validate_rejects_example_total_over_800(self):
        doc = _example_doc()
        doc.sections[1].examples = [
            {"title": "长算例", "scenario": "场" * 500, "takeaway": "结" * 301}
        ]
        self._assert_invalid(doc)

    # ---------- krev 缓冲分片 ----------

    def test_krev_render_parse_round_trip_and_file_name(self):
        delta = topicdock.KRevDelta(
            header={
                "v": 1,
                "k_uid": K_UID,
                "k_slug": "fulltext-search-and-bm25",
                "rev_seq": 2,
                "head_rev_oid": HEAD_OID,
                "base_rev_oid": PARENT_OID,
                "updated_at": "2026-12-04T08:00:00Z",
                "last_actor": "opencode/architect",
                "model": "",
            },
            sections=[_example_section(), _mechanism_section()],
        )
        text = topicdock.render_krev_md(delta)
        self.assertTrue(text.startswith("<!-- topicdock-krev: "))
        parsed = topicdock.parse_krev_md(text)
        self.assertEqual(parsed.header, delta.header)
        self.assertEqual([s.sec_id for s in parsed.sections], ["S1", "S2"])
        self.assertEqual(parsed.sections[1].examples, _mechanism_section().examples)
        self.assertEqual(
            topicdock.krev_file_name(HEAD_OID),
            "krev-" + HEAD_OID[3:19] + ".md",
        )
        self.assertEqual(len(HEAD_OID[3:19]), 16)

    # ---------- apply_krev_mutations ----------

    def test_apply_mutations_upsert_replaces_and_appends(self):
        doc = _example_doc()
        topicdock.apply_krev_mutations(
            doc,
            {
                "upsert_section": [
                    {
                        "sec_id": "S1",
                        "title": "改写后的 S1",
                        "role": "mental_model",
                        "insight": "新的直觉",
                        "body": "新的正文",
                    },
                    {
                        "sec_id": "S3",
                        "title": "新增 S3",
                        "role": "related",
                        "insight": "补充直觉",
                        "body": "补充正文",
                    },
                ]
            },
        )
        self.assertEqual([s.sec_id for s in doc.sections], ["S1", "S2", "S3"])
        self.assertEqual(doc.sections[0].title, "改写后的 S1")
        self.assertEqual(doc.sections[0].body, "新的正文")

    def test_apply_mutations_delete_section(self):
        doc = _example_doc()
        topicdock.apply_krev_mutations(doc, {"delete_section": ["S1"]})
        self.assertEqual([s.sec_id for s in doc.sections], ["S2"])
        self.assertNotIn("S1", doc.sec_last_rev)

    def test_apply_mutations_reorder_sections(self):
        doc = _example_doc()
        topicdock.apply_krev_mutations(doc, {"reorder_sections": ["S2", "S1"]})
        self.assertEqual([s.sec_id for s in doc.sections], ["S2", "S1"])

    def test_apply_mutations_patch_meta(self):
        doc = _example_doc()
        topicdock.apply_krev_mutations(
            doc,
            {
                "patch_meta": {
                    "title": "新标题",
                    "domain": "search-ir-v2",
                    "aliases": ["BM25"],
                    "rev_seq": 3,
                    "updated_at": "2026-12-04T09:00:00Z",
                }
            },
        )
        self.assertEqual(doc.title, "新标题")
        self.assertEqual(doc.domain, "search-ir-v2")
        self.assertEqual(doc.aliases, ["BM25"])
        self.assertEqual(doc.rev_seq, 3)
        self.assertEqual(doc.updated_at, "2026-12-04T09:00:00Z")

    def test_apply_mutations_unknown_key_rejected(self):
        doc = _example_doc()
        with self.assertRaises(topicdock.InvalidInput):
            topicdock.apply_krev_mutations(doc, {"unknown_op": {}})

    def test_apply_mutations_do_not_mutate_original_snapshot(self):
        doc = _example_doc()
        snapshot = copy.deepcopy(doc)
        topicdock.apply_krev_mutations(doc, {"delete_section": "S2"})
        self.assertEqual(len(snapshot.sections), 2)
        self.assertEqual(len(doc.sections), 1)

    # ---------- 多行正文（含空白续行 / 转义前缀）往返 ----------

    def test_body_round_trip_preserves_blank_and_escaped_lines(self):
        body = (
            "甲段\n"
            "\n"
            "乙段\n"
            "### [S2] 伪章节标题\n"
            "- 场景: 伪例证字段\n"
            "\\ 反斜杠开头"
        )
        doc = _example_doc()
        doc.sections[0].body = body
        doc.head_rev_oid = topicdock.compute_krev_oid(doc)
        parsed = topicdock.parse_knowledge_md(topicdock.render_knowledge_md(doc))
        self.assertEqual(parsed.sections[0].body, body)
        self.assertEqual(topicdock.compute_krev_oid(parsed), doc.head_rev_oid)

    def test_body_round_trip_preserves_trailing_blank_line(self):
        body = "甲段\n\n"
        doc = _example_doc()
        doc.sections[0].body = body
        doc.head_rev_oid = topicdock.compute_krev_oid(doc)
        parsed = topicdock.parse_knowledge_md(topicdock.render_knowledge_md(doc))
        self.assertEqual(parsed.sections[0].body, body)

    def test_body_round_trip_preserves_leading_blank_lines(self):
        for body in ("\n乙段", "\n\n乙段"):
            with self.subTest(body=body):
                doc = _example_doc()
                doc.sections[0].body = body
                doc.head_rev_oid = topicdock.compute_krev_oid(doc)
                parsed = topicdock.parse_knowledge_md(
                    topicdock.render_knowledge_md(doc)
                )
                self.assertEqual(parsed.sections[0].body, body)

    def test_krev_body_round_trip_preserves_leading_blank_line(self):
        body = "\n乙段"
        delta = topicdock.KRevDelta(
            header={
                "v": 1,
                "k_uid": K_UID,
                "k_slug": "fulltext-search-and-bm25",
                "rev_seq": 2,
                "head_rev_oid": HEAD_OID,
                "base_rev_oid": PARENT_OID,
                "updated_at": "2026-12-04T08:00:00Z",
                "last_actor": "opencode/architect",
                "model": "",
            },
            sections=[
                topicdock.KnowledgeSection(
                    sec_id="S1",
                    title="首行空正文",
                    role="mental_model",
                    insight="首行为空",
                    body=body,
                )
            ],
        )
        parsed = topicdock.parse_krev_md(topicdock.render_krev_md(delta))
        self.assertEqual(parsed.sections[0].body, body)

    def test_krev_body_round_trip_preserves_blank_lines(self):
        body = "甲段\n\n乙段\n"
        delta = topicdock.KRevDelta(
            header={
                "v": 1,
                "k_uid": K_UID,
                "k_slug": "fulltext-search-and-bm25",
                "rev_seq": 2,
                "head_rev_oid": HEAD_OID,
                "base_rev_oid": PARENT_OID,
                "updated_at": "2026-12-04T08:00:00Z",
                "last_actor": "opencode/architect",
                "model": "",
            },
            sections=[
                topicdock.KnowledgeSection(
                    sec_id="S1",
                    title="多行正文",
                    role="mental_model",
                    insight="保留空白行",
                    body=body,
                )
            ],
        )
        parsed = topicdock.parse_krev_md(topicdock.render_krev_md(delta))
        self.assertEqual(parsed.sections[0].body, body)

    # ---------- frontmatter 必需键 / 畸形 JSON / 错误类型 fail-fast ----------

    def _rendered(self) -> str:
        return topicdock.render_knowledge_md(_example_doc())

    def test_parse_rejects_missing_required_frontmatter_key(self):
        for key in (
            "schema_version",
            "k_uid",
            "k_slug",
            "rev_seq",
            "title",
            "domain",
            "aliases",
            "valid_for",
            "head_rev_oid",
            "parent_oids",
            "ancestor_oids",
            "absorbed_uids",
            "sec_last_rev",
            "updated_at",
            "last_actor",
            "last_model",
        ):
            with self.subTest(key=key):
                text = "\n".join(
                    line
                    for line in self._rendered().split("\n")
                    if not line.startswith(key + ": ")
                )
                with self.assertRaises(ValueError):
                    topicdock.parse_knowledge_md(text)

    def test_parse_rejects_malformed_json_frontmatter(self):
        cases = (
            ("aliases", "[broken"),
            ("parent_oids", "v1:not-json"),
            ("ancestor_oids", "[broken"),
            ("absorbed_uids", "{broken"),
            ("sec_last_rev", "{broken"),
        )
        for key, bad_value in cases:
            with self.subTest(key=key):
                text = _replace_frontmatter_line(self._rendered(), key, bad_value)
                with self.assertRaises(ValueError):
                    topicdock.parse_knowledge_md(text)

    def test_parse_rejects_wrong_type_frontmatter(self):
        cases = (
            ("aliases", "{}"),
            ("parent_oids", "null"),
            ("ancestor_oids", '"v1:not-a-list"'),
            ("absorbed_uids", "42"),
            ("sec_last_rev", "[]"),
            ("rev_seq", '"two"'),
            ("schema_version", "not-an-int"),
        )
        for key, bad_value in cases:
            with self.subTest(key=key):
                text = _replace_frontmatter_line(self._rendered(), key, bad_value)
                with self.assertRaises(ValueError):
                    topicdock.parse_knowledge_md(text)

    def test_parse_rejects_malformed_sec_last_rev_entries(self):
        cases = (
            '{"S1": "not-a-dict"}',
            '{"S1": {"rev_seq": 1}}',
            '{"S1": {"rev_oid": "v1:abc"}}',
            '{"S1": {"rev_oid": "v1:abc", "rev_seq": "1"}}',
            '{"S1": {"rev_oid": 5, "rev_seq": 1}}',
        )
        for bad_value in cases:
            with self.subTest(value=bad_value):
                text = _replace_frontmatter_line(
                    self._rendered(), "sec_last_rev", bad_value
                )
                with self.assertRaises(ValueError):
                    topicdock.parse_knowledge_md(text)

    def test_parse_accepts_legitimate_empty_ancestor_and_sec_last_rev(self):
        doc = _example_doc()
        doc.ancestor_oids = []
        doc.sec_last_rev = {}
        doc.head_rev_oid = topicdock.compute_krev_oid(doc)
        parsed = topicdock.parse_knowledge_md(topicdock.render_knowledge_md(doc))
        self.assertEqual(parsed.ancestor_oids, [])
        self.assertEqual(parsed.sec_last_rev, {})
        self.assertEqual(topicdock.compute_krev_oid(parsed), doc.head_rev_oid)


def _replace_frontmatter_line(text: str, key: str, value: str) -> str:
    lines = text.split("\n")
    return "\n".join(
        f"{key}: {value}" if line.startswith(key + ": ") else line
        for line in lines
    )


# ---------- M2：L3 派生表 / 双 FTS5 / 冷重建纳管 ----------

OK_UID = "a" * 32
SUSPECT_UID = "b" * 32
MERGED_UID = "c" * 32
DELETED_UID = "d" * 32
MISSING_UID = "e" * 32
RING_A_UID = "f" * 32
RING_B_UID = "0" * 32
CROSS_TOPIC_HEAD_OID = "v1:" + "22" * 32


def _connect(store_root) -> sqlite3.Connection:
    conn = sqlite3.connect(str(Path(store_root) / "topicdock.db"))
    conn.row_factory = sqlite3.Row
    return conn


def _write_knowledge_doc(store_root, doc) -> Path:
    path = Path(store_root) / "knowledge" / f"{doc.k_slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    topicdock.atomic_write_text(path, topicdock.render_knowledge_md(doc))
    return path


def _inject_knowledge_refs(store_root, hop_id: str, refs: list[dict]) -> None:
    path = Path(store_root) / "hops" / topicdock.hop_file_name(hop_id)
    hop = topicdock.parse_hop_md(path.read_text(encoding="utf-8"))
    hop.header["knowledge_refs"] = refs
    topicdock.atomic_write_text(path, topicdock.render_hop_md(hop))


def _seed_bound_alpha(store_root):
    build_rich_store(store_root)
    doc = _example_doc()
    _write_knowledge_doc(store_root, doc)
    _inject_knowledge_refs(
        store_root,
        "H004",
        [
            {
                "k_uid": doc.k_uid,
                "k_slug": doc.k_slug,
                "rev_oid": doc.head_rev_oid,
                "note": "alpha 绑定",
            }
        ],
    )
    return doc


def _doc_with_identity(uid: str, slug: str):
    doc = _example_doc()
    doc.k_uid = uid
    doc.k_slug = slug
    doc.head_rev_oid = topicdock.compute_krev_oid(doc)
    return doc


class TestM6GitignoreConstant(TopicDockTestCase):
    """D6/§3.1.1 第 5 条：STORE_GITIGNORE 含 pending 日志行且旧库幂等追加。"""

    def test_store_gitignore_contains_pending_and_corrupt(self):
        self.assertIn(".topicdock-tombstone-pending.json", topicdock.STORE_GITIGNORE)
        self.assertIn("*.corrupt", topicdock.STORE_GITIGNORE)

    def test_legacy_gitignore_idempotent_appends_pending_line(self):
        store = make_store()
        ctx = topicdock.StoreContext(Path(store))
        legacy = (
            "topicdock.db*\n.topicdock.lock\n*.tmp\n"
            ".topicdock-undo-pending.json\n.topicdock-amend-pending.json\n"
            ".topicdock-published.json\n*.corrupt\n"
        )
        ctx.gitignore_path.write_text(legacy, encoding="utf-8")
        ctx.ensure_gitignore()
        first = ctx.gitignore_path.read_text(encoding="utf-8")
        self.assertIn(".topicdock-tombstone-pending.json\n", first)
        self.assertIn("*.corrupt\n", first)
        self.assertEqual(
            sorted(first.splitlines()),
            sorted(topicdock.STORE_GITIGNORE.splitlines()),
        )
        ctx.ensure_gitignore()
        self.assertEqual(ctx.gitignore_path.read_text(encoding="utf-8"), first)


class TestKnowledgeStorageAndColdRebuild(TopicDockTestCase):
    def test_schema_creates_knowledge_tables_and_indexes(self):
        store = make_store()
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
                )
            }
        finally:
            conn.close()
        for table in (
            "knowledge_docs",
            "knowledge_edges",
            "knowledge_absorbed",
            "topic_knowledge_refs",
            "knowledge_tombstones",
            "knowledge_fts",
        ):
            self.assertIn(table, names)
        for index in ("idx_k_edges_dst", "idx_tk_refs_kuid"):
            self.assertIn(index, names)

    def test_doctor_rebuild_is_equivalent_with_topic_knowledge_bindings(self):
        store = make_store()
        doc = _seed_bound_alpha(store)
        code, seeded = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        names = {check["name"] for check in seeded["checks"]}
        self.assertIn("knowledge_index", names)
        self.assertIn("tombstones_ledger", names)

        conn = _connect(store)
        before = dump_tables(conn)
        probe_before = topicdock.probe_knowledge_refs(conn, "alpha")
        conn.close()
        self.assertEqual([entry["status"] for entry in probe_before], ["ok"])
        self.assertEqual(probe_before[0]["k_uid"], doc.k_uid)

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        after = dump_tables(conn)
        probe_after = topicdock.probe_knowledge_refs(conn, "alpha")
        conn.close()
        self.assertEqual(
            {k: v for k, v in after.items() if k != "meta"},
            {k: v for k, v in before.items() if k != "meta"},
        )
        self.assertEqual(probe_before, probe_after)

    def test_rebuild_filters_tombstoned_knowledge_and_reports_valid_ledger(self):
        store = make_store()
        build_rich_store(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps(
                {
                    "v": 1,
                    "tombstones": {
                        doc.k_uid: {
                            "kind": "knowledge",
                            "slug": doc.k_slug,
                            "deleted_at": "2026-12-05T00:00:00Z",
                            "max_rev_seq": doc.rev_seq,
                            "last_rev_oid": doc.head_rev_oid,
                            "covered_oids": [doc.head_rev_oid],
                            "absorbed_uids": [],
                            "merged_into_uid": "",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        code, report = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        ledger_checks = [
            check for check in report["checks"] if check["name"] == "tombstones_ledger"
        ]
        self.assertEqual([check["status"] for check in ledger_checks], ["ok"])
        conn = _connect(store)
        count = conn.execute(
            "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 0)

    def test_rebuild_with_corrupt_ledger_adopts_survivors_and_reports_invalid(self):
        store = make_store()
        build_rich_store(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text("{broken", encoding="utf-8")
        code, report = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        ledger_checks = [
            check for check in report["checks"] if check["name"] == "tombstones_ledger"
        ]
        self.assertEqual([check["status"] for check in ledger_checks], ["invalid"])
        conn = _connect(store)
        count = conn.execute(
            "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)

    def test_read_tombstones_ledger_three_states(self):
        ctx = topicdock.StoreContext(self.tmp_root / "ledger-store")
        ctx.root.mkdir()
        self.assertEqual(topicdock.read_tombstones_ledger(ctx), ({}, False))

        ctx.tombstones_path.parent.mkdir(parents=True)
        for bad in ("{broken", "[]", '{"v": 2, "tombstones": {}}'):
            with self.subTest(bad=bad):
                ctx.tombstones_path.write_text(bad, encoding="utf-8")
                self.assertEqual(topicdock.read_tombstones_ledger(ctx), ({}, True))

        entry = {
            "kind": "knowledge",
            "slug": "fulltext-search-and-bm25",
            "deleted_at": "2026-12-05T00:00:00Z",
            "max_rev_seq": 2,
            "last_rev_oid": HEAD_OID,
            "covered_oids": [HEAD_OID],
            "absorbed_uids": [],
            "merged_into_uid": "",
        }
        ctx.tombstones_path.write_text(
            json.dumps({"v": 1, "tombstones": {K_UID: entry}}), encoding="utf-8"
        )
        self.assertEqual(
            topicdock.read_tombstones_ledger(ctx), ({K_UID: entry}, False)
        )

    def test_migrate_knowledge_index_degrades_without_touching_topic_fts(self):
        store = make_store()
        build_rich_store(store)
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            before = [
                tuple(row)
                for row in conn.execute(
                    "SELECT topic_id, md_sha256 FROM topic_fts ORDER BY topic_id"
                )
            ]
            original_topic_availability = topicdock._FTS5_AVAILABLE
            topicdock._K_FTS_AVAILABLE = False
            report = topicdock.migrate_knowledge_index(ctx, conn)
            after = [
                tuple(row)
                for row in conn.execute(
                    "SELECT topic_id, md_sha256 FROM topic_fts ORDER BY topic_id"
                )
            ]
            self.assertEqual(report["name"], "knowledge_index")
            self.assertEqual(report["status"], "unavailable")
            self.assertEqual(after, before)
            self.assertEqual(topicdock._FTS5_AVAILABLE, original_topic_availability)
        finally:
            conn.close()

    def test_probe_knowledge_refs_reports_five_states_and_protects_cycles(self):
        store = make_store()
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            ok_doc = _doc_with_identity(OK_UID, "ok-knowledge")
            suspect_doc = _doc_with_identity(SUSPECT_UID, "suspect-knowledge")
            topicdock.upsert_knowledge_doc(conn, ok_doc, "sha-ok")
            topicdock.upsert_knowledge_doc(conn, suspect_doc, "sha-suspect")
            conn.execute(
                "INSERT INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (MERGED_UID, OK_UID),
            )
            conn.execute(
                "INSERT INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (RING_A_UID, RING_B_UID),
            )
            conn.execute(
                "INSERT INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (RING_B_UID, RING_A_UID),
            )
            conn.execute(
                "INSERT INTO knowledge_tombstones(uid, kind, slug, deleted_at,"
                " max_rev_seq, last_rev_oid, covered_oids_json, absorbed_uids_json,"
                " merged_into_uid) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    DELETED_UID,
                    "knowledge",
                    "deleted-knowledge",
                    "2026-12-05T00:00:00Z",
                    2,
                    HEAD_OID,
                    json.dumps([HEAD_OID]),
                    "[]",
                    "",
                ),
            )
            refs = [
                ("ok-knowledge", OK_UID, ok_doc.head_rev_oid),
                ("suspect-knowledge", SUSPECT_UID, CROSS_TOPIC_HEAD_OID),
                ("merged-knowledge", MERGED_UID, HEAD_OID),
                ("deleted-knowledge", DELETED_UID, HEAD_OID),
                ("missing-knowledge", MISSING_UID, HEAD_OID),
                ("ring-a", RING_A_UID, HEAD_OID),
            ]
            conn.executemany(
                "INSERT INTO topic_knowledge_refs(topic_id, k_uid, k_slug,"
                " bound_rev_oid, note) VALUES('bound-topic',?,?,?, '')",
                [(uid, slug, oid) for slug, uid, oid in refs],
            )
            conn.commit()
            states = {
                entry["k_slug"]: entry["status"]
                for entry in topicdock.probe_knowledge_refs(conn, "bound-topic")
            }
        finally:
            conn.close()
        self.assertEqual(states["ok-knowledge"], "ok")
        self.assertEqual(states["suspect-knowledge"], "suspect")
        self.assertEqual(states["merged-knowledge"], "merged")
        self.assertEqual(states["deleted-knowledge"], "deleted")
        self.assertEqual(states["missing-knowledge"], "missing")
        self.assertEqual(states["ring-a"], "missing")

    def test_apply_cascade_removes_topic_knowledge_refs_and_matches_rebuild(self):
        store = make_store()
        _seed_bound_alpha(store)
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        ctx = topicdock.StoreContext(Path(store))
        conn = _connect(store)
        try:
            before = conn.execute(
                "SELECT COUNT(*) FROM topic_knowledge_refs WHERE topic_id='alpha'"
            ).fetchone()[0]
            self.assertEqual(before, 1)
            plan = topicdock.plan_cascade(conn, ctx, ["alpha"])
            topicdock.apply_cascade(conn, plan)
            conn.commit()
            after = conn.execute(
                "SELECT COUNT(*) FROM topic_knowledge_refs WHERE topic_id='alpha'"
            ).fetchone()[0]
            self.assertEqual(after, 0)
        finally:
            conn.close()
        (Path(store) / "topics" / "alpha.md").unlink()
        conn = _connect(store)
        before_rebuild = dump_tables(conn)
        conn.close()
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        after_rebuild = dump_tables(conn)
        conn.close()
        self.assertEqual(
            {k: v for k, v in before_rebuild.items() if k != "meta"},
            {k: v for k, v in after_rebuild.items() if k != "meta"},
        )

    def test_ensure_gitignore_second_call_writes_nothing(self):
        store = make_store()
        ctx = topicdock.StoreContext(Path(store))
        with mock.patch("topicdock.atomic_write_text") as writer:
            ctx.ensure_gitignore()
        writer.assert_not_called()


class TestKnowledgeStorageReviewFixes(TopicDockTestCase):
    """code-reviewer M2 复核：墓碑冷重建、FTS 独立生命周期、核心接口行为。"""

    def test_rebuild_derives_knowledge_tombstones_and_preserves_probe_states(self):
        store = make_store()
        build_rich_store(store)
        live = _doc_with_identity(OK_UID, "live-knowledge")
        deleted = _doc_with_identity(DELETED_UID, "deleted-knowledge")
        merged = _doc_with_identity(MERGED_UID, "merged-knowledge")
        for doc in (live, deleted, merged):
            _write_knowledge_doc(store, doc)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps(
                {
                    "v": 1,
                    "tombstones": {
                        DELETED_UID: {
                            "kind": "knowledge",
                            "slug": deleted.k_slug,
                            "deleted_at": "2026-12-05T00:00:00Z",
                            "max_rev_seq": deleted.rev_seq,
                            "last_rev_oid": deleted.head_rev_oid,
                            "covered_oids": [deleted.head_rev_oid],
                            "absorbed_uids": [SUSPECT_UID],
                            "merged_into_uid": "",
                        },
                        MERGED_UID: {
                            "kind": "knowledge",
                            "slug": merged.k_slug,
                            "deleted_at": "2026-12-05T00:00:00Z",
                            "max_rev_seq": merged.rev_seq,
                            "last_rev_oid": merged.head_rev_oid,
                            "covered_oids": [merged.head_rev_oid],
                            "absorbed_uids": [],
                            "merged_into_uid": live.k_uid,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        _inject_knowledge_refs(
            store,
            "H004",
            [
                {
                    "k_uid": doc.k_uid,
                    "k_slug": doc.k_slug,
                    "rev_oid": doc.head_rev_oid,
                    "note": "",
                }
                for doc in (live, deleted, merged)
            ],
        )
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            states = {
                entry["k_slug"]: entry["status"]
                for entry in topicdock.probe_knowledge_refs(conn, "alpha")
            }
            tombstone_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_tombstones"
            ).fetchone()[0]
            deleted_row = conn.execute(
                "SELECT covered_oids_json, absorbed_uids_json"
                " FROM knowledge_tombstones WHERE uid=?",
                (DELETED_UID,),
            ).fetchone()
            doc_count = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]
            before = dump_tables(conn)
            probe_before = topicdock.probe_knowledge_refs(conn, "alpha")
        finally:
            conn.close()
        self.assertEqual(doc_count, 1)
        self.assertEqual(tombstone_count, 2)
        self.assertEqual(states[live.k_slug], "ok")
        self.assertEqual(states[deleted.k_slug], "deleted")
        self.assertEqual(states[merged.k_slug], "merged")
        self.assertEqual(json.loads(deleted_row["covered_oids_json"]), [deleted.head_rev_oid])
        self.assertEqual(json.loads(deleted_row["absorbed_uids_json"]), [SUSPECT_UID])

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
            probe_after = topicdock.probe_knowledge_refs(conn, "alpha")
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in after.items() if k != "meta"},
            {k: v for k, v in before.items() if k != "meta"},
        )
        self.assertEqual(probe_before, probe_after)

    def test_knowledge_fts_probes_independently_of_topic_fts_health(self):
        store = make_store()
        topicdock._FTS5_AVAILABLE = False
        topicdock._K_FTS_AVAILABLE = None
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertTrue(topicdock._K_FTS_AVAILABLE)
            self.assertFalse(topicdock._FTS5_AVAILABLE)
            self.assertIn("knowledge_fts", names)
            doc = _doc_with_identity(OK_UID, "independent-knowledge")
            topicdock.upsert_knowledge_doc(conn, doc, "sha-independent")
            hits = topicdock.match_knowledge(conn, ["BM25"])
            self.assertEqual([row["k_uid"] for row in hits], [doc.k_uid])
        finally:
            conn.close()

    def _query_doc(self, uid, slug, title, domain):
        doc = _doc_with_identity(uid, slug)
        doc.title = title
        doc.domain = domain
        doc.head_rev_oid = topicdock.compute_krev_oid(doc)
        return doc

    def test_match_knowledge_domain_and_tier_behavior(self):
        store = make_store()
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            alpha_doc = self._query_doc("1" * 32, "alpha-guide", "Alpha Quickstart", "search-ir")
            beta_doc = self._query_doc("2" * 32, "beta-guide", "Beta Manual", "storage")
            topicdock.upsert_knowledge_doc(conn, alpha_doc, "sha-a")
            topicdock.upsert_knowledge_doc(conn, beta_doc, "sha-b")
            conn.commit()

            results = topicdock.match_knowledge(conn, ["alpha"])
            self.assertEqual([row["k_uid"] for row in results], [alpha_doc.k_uid])
            self.assertEqual(results[0]["tier"], "all")
            self.assertIn("head_rev_oid", results[0])
            self.assertIn("score", results[0])

            scoped = topicdock.match_knowledge(conn, ["manual"], domain="storage")
            self.assertEqual([row["k_uid"] for row in scoped], [beta_doc.k_uid])
            self.assertEqual(topicdock.match_knowledge(conn, ["manual"], domain="search-ir"), [])

            partial_all = topicdock.match_knowledge(conn, ["alpha", "zzzznomatch"])
            self.assertEqual(partial_all, [])
            partial = topicdock.match_knowledge(
                conn, ["alpha", "zzzznomatch"], tier="partial"
            )
            self.assertEqual([row["k_uid"] for row in partial], [alpha_doc.k_uid])
            self.assertEqual(partial[0]["tier"], "partial")
            self.assertEqual(partial[0]["matched_terms"], 1)
        finally:
            conn.close()

    def test_plan_and_apply_k_cascade_clears_rows_and_returns_file_snapshot(self):
        store = make_store()
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            doc = _doc_with_identity(OK_UID, "cascade-knowledge")
            doc.absorbed_uids = [SUSPECT_UID]
            doc.head_rev_oid = topicdock.compute_krev_oid(doc)
            md_path = _write_knowledge_doc(store, doc)
            topicdock.upsert_knowledge_doc(conn, doc, "sha-cascade")
            conn.commit()

            plan = topicdock.plan_k_cascade(conn, ctx, [doc.k_uid])
            self.assertEqual(plan.k_uids, [doc.k_uid])
            self.assertEqual(plan.k_slugs[doc.k_uid], doc.k_slug)
            self.assertIn(str(md_path), plan.pre_files)
            self.assertEqual(
                plan.pre_files[str(md_path)],
                md_path.read_text(encoding="utf-8"),
            )

            topicdock.apply_k_cascade(conn, plan)
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM knowledge_fts WHERE k_uid=?", (doc.k_uid,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM knowledge_edges WHERE src_k_uid=?",
                    (doc.k_uid,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM knowledge_absorbed WHERE target_k_uid=?",
                    (doc.k_uid,),
                ).fetchone()[0],
                0,
            )
            self.assertTrue(md_path.is_file())
        finally:
            conn.close()

    def test_migrate_knowledge_index_database_error_rolls_back_only_knowledge_savepoint(self):
        store = make_store()
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            doc = _doc_with_identity(OK_UID, "migration-knowledge")
            topicdock.upsert_knowledge_doc(conn, doc, "sha-migrate")
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('outer_marker', 'kept')"
            )
            topic_before = [
                tuple(row)
                for row in conn.execute(
                    "SELECT topic_id, md_sha256 FROM topic_fts ORDER BY topic_id"
                )
            ]
            knowledge_count_before = conn.execute(
                "SELECT COUNT(*) FROM knowledge_fts"
            ).fetchone()[0]
            self.assertGreater(knowledge_count_before, 0)

            def boom(_store, target_conn):
                target_conn.execute("DELETE FROM knowledge_fts")
                raise sqlite3.DatabaseError("injected migration failure")

            with mock.patch.object(
                topicdock, "_migrate_knowledge_index_once", side_effect=boom
            ):
                report = topicdock.migrate_knowledge_index(ctx, conn)

            self.assertEqual(report["name"], "knowledge_index")
            self.assertEqual(report["status"], "unavailable")
            self.assertFalse(topicdock._K_FTS_AVAILABLE)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM knowledge_fts").fetchone()[0],
                knowledge_count_before,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT value FROM meta WHERE key='outer_marker'"
                ).fetchone()[0],
                "kept",
            )
            topic_after = [
                tuple(row)
                for row in conn.execute(
                    "SELECT topic_id, md_sha256 FROM topic_fts ORDER BY topic_id"
                )
            ]
            self.assertEqual(topic_after, topic_before)
            conn.commit()
        finally:
            conn.close()


# ---------- M3：L4 七步自愈扩展 / 单通快筛 / k_revs 归零 ----------


def _krev_delta_for_doc(doc, base_rev_oid=""):
    return topicdock.KRevDelta(
        header={
            "v": doc.schema_version,
            "k_uid": doc.k_uid,
            "k_slug": doc.k_slug,
            "rev_seq": doc.rev_seq,
            "head_rev_oid": doc.head_rev_oid,
            "base_rev_oid": base_rev_oid,
            "title": doc.title,
            "domain": doc.domain,
            "aliases": list(doc.aliases),
            "summary": doc.summary,
            "valid_for": doc.valid_for,
            "parent_oids": list(doc.parent_oids),
            "ancestor_oids": list(doc.ancestor_oids),
            "absorbed_uids": list(doc.absorbed_uids),
            "sec_last_rev": copy.deepcopy(doc.sec_last_rev),
            "updated_at": doc.updated_at,
            "last_actor": doc.last_actor,
            "last_model": doc.last_model,
            "relations": copy.deepcopy(doc.relations),
            "origin_topics": copy.deepcopy(doc.origin_topics),
        },
        sections=copy.deepcopy(doc.sections),
    )


def _write_krev_for_doc(store_root, doc, base_rev_oid=""):
    path = Path(store_root) / "k_revs" / topicdock.krev_file_name(doc.head_rev_oid)
    topicdock.atomic_write_text(
        path, topicdock.render_krev_md(_krev_delta_for_doc(doc, base_rev_oid))
    )
    return path


def _write_tombstone_ledger(store_root, entries):
    path = Path(store_root) / "tombstones" / "index.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"v": 1, "tombstones": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


class TestStorageCompactionAndHeal(TopicDockTestCase):
    """M3：快筛 0-open、崩溃纳管、.corrupt 隔离、k_revs 归零与 amend 追平。"""

    def _ensure_db(self, store):
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        conn.close()

    def _heal(self, store):
        conn, reports = topicdock.ensure_store_healthy(
            topicdock.StoreContext(Path(store))
        )
        conn.close()
        return reports

    def _seed_knowledge_store(self):
        store = make_store()
        build_rich_store(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        return store, doc

    def _drop_corrupt_gitignore_line(self, store):
        path = Path(store) / ".gitignore"
        lines = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line != "*.corrupt"
        ]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _count_knowledge_opens(self, store, callback):
        knowledge_dir = Path(store) / "knowledge"
        opened = []
        real_open = Path.open

        def spy(path, *args, **kwargs):
            if knowledge_dir in path.parents:
                opened.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", spy):
            callback()
        return opened

    def _storage_bytes(self, store):
        total = 0
        for sub in ("knowledge", "k_revs", "tombstones"):
            directory = Path(store) / sub
            if directory.is_dir():
                total += sum(path.stat().st_size for path in directory.iterdir())
        return total

    def _apply_inplace_updates(self, conn, store, doc, md_path, start, count):
        """模拟 count 次原地更新；返回 (新 doc, 最近 3 个 krev 文件名)。"""
        recent = []
        for index in range(start, start + count):
            old_text = md_path.read_text(encoding="utf-8")
            doc = copy.deepcopy(doc)
            doc.summary = f"第 {index + 1:03d} 次原地更新的核心定论"
            doc.rev_seq = int(doc.rev_seq) + 1
            doc.parent_oids = [doc.head_rev_oid]
            doc.ancestor_oids = (doc.ancestor_oids + [doc.head_rev_oid])[-16:]
            doc.head_rev_oid = topicdock.compute_krev_oid(doc)
            new_text = topicdock.render_knowledge_md(doc)
            topicdock.atomic_write_text(md_path, new_text)
            stat = md_path.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                doc,
                topicdock.sha256_text(new_text),
                stat.st_mtime_ns,
                stat.st_size,
            )
            krev_path = _write_krev_for_doc(
                store, doc, base_rev_oid=doc.parent_oids[0]
            )
            recent.append(krev_path.name)
            recent = recent[-3:]
            topicdock.push_undo(
                conn,
                "save",
                f"更新 {index + 1}",
                {
                    "new_krev_oid": doc.head_rev_oid,
                    "pre_files": {str(md_path): old_text},
                },
            )
            conn.commit()
        return doc, recent

    def test_krevs_gc_keeps_only_undo_window_and_does_not_grow(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        conn = topicdock.get_or_create_db(ctx)
        try:
            doc, recent = self._apply_inplace_updates(
                conn, store, doc, md_path, 0, 100
            )
        finally:
            conn.close()

        krev_dir = Path(store) / "k_revs"
        self.assertEqual(len(list(krev_dir.glob("krev-*.md"))), 100)
        self._heal(store)
        after_100 = sorted(path.name for path in krev_dir.glob("krev-*.md"))
        self.assertEqual(len(after_100), 3)
        self.assertEqual(after_100, sorted(recent))
        steady_bytes = self._storage_bytes(store)

        conn = topicdock.get_or_create_db(ctx)
        try:
            doc, _recent = self._apply_inplace_updates(
                conn, store, doc, md_path, 100, 100
            )
        finally:
            conn.close()
        self._heal(store)
        after_200 = list(krev_dir.glob("krev-*.md"))
        self.assertEqual(len(after_200), 3)
        late_bytes = self._storage_bytes(store)
        self.assertLessEqual(abs(late_bytes - steady_bytes), 1024)
        self.assertEqual(len(list((Path(store) / "knowledge").glob("*.md"))), 1)

    def test_krev_gc_keeps_old_and_new_k_entries_rev_oids(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        old = _doc_with_identity("3" * 32, "gc-old-window")
        new = _doc_with_identity("4" * 32, "gc-new-window")
        old_path = _write_krev_for_doc(
            store, old, base_rev_oid=old.parent_oids[0]
        )
        new_path = _write_krev_for_doc(
            store, new, base_rev_oid=new.parent_oids[0]
        )
        conn = topicdock.get_or_create_db(ctx)
        try:
            topicdock.push_undo(
                conn,
                "save",
                "amend 窗口 old/new",
                {
                    "k_entries": [
                        {
                            "k_uid": new.k_uid,
                            "k_slug": new.k_slug,
                            "old_rev_oid": old.head_rev_oid,
                            "new_rev_oid": new.head_rev_oid,
                            "expected_md_sha": "window",
                        }
                    ]
                },
            )
            conn.commit()
        finally:
            conn.close()

        self._heal(store)
        self.assertTrue(old_path.is_file())  # 窗口内 old 互备分片必须保留
        self.assertTrue(new_path.is_file())

        conn = topicdock.get_or_create_db(ctx)
        try:
            for index in range(3):
                topicdock.push_undo(
                    conn,
                    "save",
                    f"后续 {index + 1}",
                    {"new_krev_oid": new.head_rev_oid},
                )
                conn.commit()
        finally:
            conn.close()
        self._heal(store)
        self.assertFalse(old_path.exists())  # 原条目出窗 → old 回收
        self.assertTrue(new_path.is_file())  # 仍被最近 3 条引用

    def test_commit_failure_keeps_deferred_krev_files(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        new = _doc_with_identity("5" * 32, "gc-commit-new")
        old = _doc_with_identity("6" * 32, "gc-commit-old")
        new_path = _write_krev_for_doc(
            store, new, base_rev_oid=new.parent_oids[0]
        )
        conn = topicdock.get_or_create_db(ctx)
        try:
            topicdock.push_undo(
                conn,
                "save",
                "窗口内引用",
                {"new_krev_oid": new.head_rev_oid},
            )
            conn.commit()
        finally:
            conn.close()
        old_path = _write_krev_for_doc(
            store, old, base_rev_oid=old.parent_oids[0]
        )
        old_md = _write_knowledge_doc(store, old)
        conn = topicdock.get_or_create_db(ctx)
        try:
            stat = old_md.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                old,
                topicdock.file_sha256(old_md),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
        finally:
            conn.close()

        real_connect = sqlite3.connect
        commits = {"count": 0}

        class _FailLateCommit(sqlite3.Connection):
            def commit(self):
                commits["count"] += 1
                if commits["count"] >= 2:
                    raise sqlite3.OperationalError("commit failed")
                return super().commit()

        def fake_connect(*args, **kwargs):
            kwargs["factory"] = _FailLateCommit
            return real_connect(*args, **kwargs)

        with mock.patch.object(sqlite3, "connect", fake_connect):
            with self.assertRaises(sqlite3.OperationalError):
                topicdock.ensure_store_healthy(ctx)
        self.assertTrue(old_path.is_file())  # deferred 在提交失败时不得 unlink
        self.assertTrue(new_path.is_file())

    def test_krev_window_survives_gc_and_restores_corrupt_md(self):
        store, doc = self._seed_knowledge_store()
        ctx = topicdock.StoreContext(Path(store))
        md_path = Path(store) / "knowledge" / f"{doc.k_slug}.md"
        krev_path = _write_krev_for_doc(
            store, doc, base_rev_oid=doc.parent_oids[0]
        )
        conn = topicdock.get_or_create_db(ctx)
        try:
            topicdock.push_undo(
                conn,
                "save",
                "窗口内修订",
                {"new_krev_oid": doc.head_rev_oid},
            )
            conn.commit()
        finally:
            conn.close()

        self._heal(store)
        self.assertTrue(krev_path.is_file())  # 窗口内引用：GC 必须保留
        text = md_path.read_text(encoding="utf-8")
        md_path.write_text(
            text.replace(EXAMPLE_BODY, "窗口内 md 损坏正文"), encoding="utf-8"
        )
        reports = self._heal(store)
        self.assertIn("knowledge_md_restored", [r["name"] for r in reports])
        self.assertEqual(
            topicdock.parse_knowledge_md(
                md_path.read_text(encoding="utf-8")
            ).head_rev_oid,
            doc.head_rev_oid,
        )

    def test_corrupt_rename_wild_file_fills_gitignore(self):
        store = make_store()
        self._ensure_db(store)
        self._drop_corrupt_gitignore_line(store)
        bad = Path(store) / "knowledge" / "wild-bad.md"
        bad.write_text("garbage", encoding="utf-8")
        reports = self._heal(store)
        self.assertFalse(bad.exists())
        self.assertTrue(
            (Path(store) / "knowledge" / (
                "wild-bad-" + topicdock.sha256_text("garbage")[:8] + ".md.corrupt"
            )).is_file()
        )
        self.assertIn(
            "*.corrupt", (Path(store) / ".gitignore").read_text(encoding="utf-8").splitlines()
        )
        self.assertIn("knowledge_quarantined", [r["name"] for r in reports])

    def test_corrupt_rename_tombstone_mismatch_fills_gitignore(self):
        store = make_store()
        self._ensure_db(store)
        self._drop_corrupt_gitignore_line(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        _write_tombstone_ledger(
            store,
            {
                doc.k_uid: {
                    "kind": "knowledge",
                    "slug": doc.k_slug,
                    "deleted_at": "2026-12-05T00:00:00Z",
                    "max_rev_seq": int(doc.rev_seq) + 5,
                    "last_rev_oid": "v1:" + "aa" * 32,
                    "covered_oids": ["v1:" + "bb" * 32],
                    "absorbed_uids": [],
                    "merged_into_uid": "",
                }
            },
        )
        reports = self._heal(store)
        target = (
            Path(store)
            / "knowledge"
            / f"{doc.k_slug}-{doc.k_uid[:8]}.md.corrupt"
        )
        self.assertTrue(target.is_file())
        self.assertIn(
            "*.corrupt", (Path(store) / ".gitignore").read_text(encoding="utf-8").splitlines()
        )
        self.assertIn("blocked_by_tombstone", [r["name"] for r in reports])

    def test_corrupt_rename_sha_selfcheck_failure_fills_gitignore(self):
        store, doc = self._seed_knowledge_store()
        self._drop_corrupt_gitignore_line(store)
        md_path = Path(store) / "knowledge" / f"{doc.k_slug}.md"
        text = md_path.read_text(encoding="utf-8")
        md_path.write_text(
            text.replace(EXAMPLE_BODY, "被篡改的正文内容"), encoding="utf-8"
        )
        reports = self._heal(store)
        self.assertFalse(md_path.exists())
        target = (
            Path(store)
            / "knowledge"
            / f"{doc.k_slug}-{doc.k_uid[:8]}.md.corrupt"
        )
        self.assertTrue(target.is_file())
        self.assertIn(
            "*.corrupt", (Path(store) / ".gitignore").read_text(encoding="utf-8").splitlines()
        )
        self.assertIn("knowledge_quarantined", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_quarantine_rename_failure_keeps_active_rows(self):
        store, doc = self._seed_knowledge_store()
        md_path = Path(store) / "knowledge" / f"{doc.k_slug}.md"
        text = md_path.read_text(encoding="utf-8")
        md_path.write_text(
            text.replace(EXAMPLE_BODY, "隔离失败但应保留索引的正文"),
            encoding="utf-8",
        )
        with mock.patch.object(
            Path, "rename", side_effect=OSError("rename denied")
        ):
            reports = self._heal(store)
        self.assertTrue(md_path.is_file())
        self.assertIn("knowledge_quarantined", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            doc_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
            fts_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_fts WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(doc_count, 1)
        self.assertEqual(fts_count, 1)

        reports = self._heal(store)
        self.assertIn("knowledge_quarantined", [r["name"] for r in reports])
        self.assertFalse(md_path.exists())

    def test_knowledge_scan_error_preserves_active_rows(self):
        store, doc = self._seed_knowledge_store()
        knowledge_dir = Path(store) / "knowledge"
        md_path = knowledge_dir / f"{doc.k_slug}.md"
        real_scandir = os.scandir
        real_is_file = Path.is_file

        def scandir_spy(path):
            if Path(path) == knowledge_dir:
                raise PermissionError("knowledge dir denied")
            return real_scandir(path)

        def is_file_spy(path):
            if path.parent == knowledge_dir and path.suffix == ".md":
                return False
            return real_is_file(path)

        with mock.patch("os.scandir", scandir_spy), mock.patch.object(
            Path, "is_file", is_file_spy
        ):
            reports = self._heal(store)
        self.assertNotIn(
            "knowledge_missing_cleaned", [r["name"] for r in reports]
        )
        self.assertTrue(md_path.is_file())
        conn = _connect(store)
        try:
            doc_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
            fts_count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_fts WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(doc_count, 1)
        self.assertEqual(fts_count, 1)

    def test_tmp_sweep_covers_five_directories(self):
        store = make_store()
        self._ensure_db(store)
        for sub in ("topics", "hops", "knowledge", "k_revs", "tombstones"):
            (Path(store) / sub / "leftover.tmp").write_text("tmp", encoding="utf-8")
        reports = self._heal(store)
        for sub in ("topics", "hops", "knowledge", "k_revs", "tombstones"):
            self.assertFalse((Path(store) / sub / "leftover.tmp").exists())
        self.assertEqual(
            sum(1 for report in reports if report["name"] == "tmp_sweep"), 5
        )

    def test_quarantined_file_is_never_opened_again(self):
        store = make_store()
        self._ensure_db(store)
        bad = Path(store) / "knowledge" / "wild-bad.md"
        bad.write_text("garbage", encoding="utf-8")
        hash_bad = _doc_with_identity("9" * 32, "wild-hash")
        hash_path = _write_knowledge_doc(store, hash_bad)
        hash_path.write_text(
            hash_path.read_text(encoding="utf-8").replace(
                EXAMPLE_BODY, "未更新 head 的篡改正文"
            ),
            encoding="utf-8",
        )
        self._heal(store)
        self.assertFalse(bad.exists())
        self.assertTrue(
            (Path(store) / "knowledge" / (
                "wild-bad-" + topicdock.sha256_text("garbage")[:8] + ".md.corrupt"
            )).is_file()
        )
        self.assertFalse(hash_path.exists())
        self.assertTrue(
            (
                Path(store)
                / "knowledge"
                / f"wild-hash-{'9' * 8}.md.corrupt"
            ).is_file()
        )
        corrupt_path = (
            Path(store)
            / "knowledge"
            / ("wild-bad-" + topicdock.sha256_text("garbage")[:8] + ".md.corrupt")
        )
        counted = self._count_knowledge_opens(
            store, lambda: corrupt_path.read_text(encoding="utf-8")
        )
        self.assertIn(corrupt_path, counted)  # 计数须覆盖 .md.corrupt
        opened = self._count_knowledge_opens(store, lambda: self._heal(store))
        self.assertEqual(opened, [])

    def test_corrupt_ledger_freezes_normal_heal_but_rebuild_adopts(self):
        store = make_store()
        self._ensure_db(store)
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.write_text("{broken", encoding="utf-8")
        reports = self._heal(store)
        self.assertTrue(md_path.is_file())
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)
        self.assertNotIn("knowledge_adopt", [r["name"] for r in reports])

        code, report = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)
        statuses = [
            check["status"]
            for check in report["checks"]
            if check["name"] == "tombstones_ledger"
        ]
        self.assertEqual(statuses, ["invalid"])

    def test_heal_uses_single_knowledge_scandir(self):
        store, _doc = self._seed_knowledge_store()
        knowledge_dir = Path(store) / "knowledge"
        real_scandir = os.scandir
        calls = []

        def spy(path):
            if Path(path) == knowledge_dir:
                calls.append(path)
            return real_scandir(path)

        with mock.patch("os.scandir", spy):
            self._heal(store)
        self.assertEqual(len(calls), 1)

    def test_warm_store_zero_knowledge_open(self):
        store, _doc = self._seed_knowledge_store()
        commands = (
            ["use", "alpha"],
            ["match", "--recent"],
            ["list"],
            ["view", "alpha"],
            ["doctor"],
        )

        def run_commands():
            for argv in commands:
                code, _ = run_cli_json(
                    [*argv, "--store-dir", str(store), "--json"]
                )
                self.assertEqual(code, 0, argv)

        opened = self._count_knowledge_opens(store, run_commands)
        self.assertEqual(opened, [])

    def test_crashed_new_knowledge_and_newer_revision_are_adopted(self):
        store = make_store()
        self._ensure_db(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        reports = self._heal(store)
        self.assertIn("knowledge_adopt", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT head_rev_oid, rev_seq FROM knowledge_docs WHERE k_uid=?",
                (doc.k_uid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["head_rev_oid"], doc.head_rev_oid)

        newer = copy.deepcopy(doc)
        newer.summary = doc.summary + " 第二版补充。"
        newer.rev_seq = int(doc.rev_seq) + 1
        newer.parent_oids = [doc.head_rev_oid]
        newer.ancestor_oids = (doc.ancestor_oids + [doc.head_rev_oid])[-16:]
        newer.head_rev_oid = topicdock.compute_krev_oid(newer)
        _write_knowledge_doc(store, newer)
        reports = self._heal(store)
        self.assertIn("knowledge_adopt", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT head_rev_oid, rev_seq FROM knowledge_docs WHERE k_uid=?",
                (doc.k_uid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["head_rev_oid"], newer.head_rev_oid)
        self.assertEqual(int(row["rev_seq"]), int(newer.rev_seq))

    def test_crashed_knowledge_tombstone_same_head_is_unlinked(self):
        store = make_store()
        self._ensure_db(store)
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        _write_tombstone_ledger(
            store,
            {
                doc.k_uid: {
                    "kind": "knowledge",
                    "slug": doc.k_slug,
                    "deleted_at": "2026-12-05T00:00:00Z",
                    "max_rev_seq": int(doc.rev_seq),
                    "last_rev_oid": doc.head_rev_oid,
                    "covered_oids": [doc.head_rev_oid],
                    "absorbed_uids": [],
                    "merged_into_uid": "",
                }
            },
        )
        reports = self._heal(store)
        self.assertFalse(md_path.exists())
        self.assertIn(
            "knowledge_tombstone_cleanup", [r["name"] for r in reports]
        )
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_crashed_knowledge_merge_settles_absorbed_src(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        src = _doc_with_identity("1" * 32, "absorbed-src")
        dst = _doc_with_identity("2" * 32, "merge-dst")
        dst.absorbed_uids = [src.k_uid]
        dst.head_rev_oid = topicdock.compute_krev_oid(dst)
        src_path = _write_knowledge_doc(store, src)
        _write_knowledge_doc(store, dst)
        conn = topicdock.get_or_create_db(ctx)
        try:
            stat = src_path.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                src,
                topicdock.file_sha256(src_path),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
        finally:
            conn.close()
        reports = self._heal(store)
        self.assertIn(
            "knowledge_merged_cleanup", [r["name"] for r in reports]
        )
        conn = _connect(store)
        try:
            uids = {
                row["k_uid"]
                for row in conn.execute("SELECT k_uid FROM knowledge_docs")
            }
            absorbed = conn.execute(
                "SELECT target_k_uid FROM knowledge_absorbed WHERE absorbed_uid=?",
                (src.k_uid,),
            ).fetchone()
            before = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(uids, {dst.k_uid})
        self.assertEqual(absorbed["target_k_uid"], dst.k_uid)
        self.assertFalse(src_path.exists())

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in before.items() if k != "meta"},
            {k: v for k, v in after.items() if k != "meta"},
        )

    def test_absorbed_cleanup_independent_of_scan_order(self):
        store = make_store()
        self._ensure_db(store)
        src = _doc_with_identity("1" * 32, "zzz-absorbed-src")
        dst = _doc_with_identity("2" * 32, "aaa-merge-dst")
        dst.absorbed_uids = [src.k_uid]
        dst.head_rev_oid = topicdock.compute_krev_oid(dst)
        src_path = _write_knowledge_doc(store, src)
        _write_knowledge_doc(store, dst)  # 文件名先于 src 被扫描
        reports = self._heal(store)
        self.assertIn(
            "knowledge_merged_cleanup", [r["name"] for r in reports]
        )
        conn = _connect(store)
        try:
            uids = {
                row["k_uid"]
                for row in conn.execute("SELECT k_uid FROM knowledge_docs")
            }
            absorbed = conn.execute(
                "SELECT target_k_uid FROM knowledge_absorbed WHERE absorbed_uid=?",
                (src.k_uid,),
            ).fetchone()
            before = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(uids, {dst.k_uid})
        self.assertEqual(absorbed["target_k_uid"], dst.k_uid)
        self.assertFalse(src_path.exists())

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in before.items() if k != "meta"},
            {k: v for k, v in after.items() if k != "meta"},
        )

    def test_absorbed_cleanup_when_dst_already_registered_and_advanced(self):
        store = make_store()
        build_rich_store(store)
        src = _doc_with_identity("1" * 32, "zzz-src")
        dst_old = _doc_with_identity("2" * 32, "aaa-dst")
        src_path = _write_knowledge_doc(store, src)
        _write_knowledge_doc(store, dst_old)
        _inject_knowledge_refs(
            store,
            "H004",
            [
                {
                    "k_uid": src.k_uid,
                    "k_slug": src.k_slug,
                    "rev_oid": src.head_rev_oid,
                    "note": "src 绑定",
                }
            ],
        )
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            self.assertEqual(
                [entry["status"] for entry in topicdock.probe_knowledge_refs(conn, "alpha")],
                ["ok"],
            )
        finally:
            conn.close()

        dst_new = copy.deepcopy(dst_old)
        dst_new.absorbed_uids = [src.k_uid]
        dst_new.rev_seq = int(dst_old.rev_seq) + 1
        dst_new.parent_oids = [dst_old.head_rev_oid]
        dst_new.ancestor_oids = (
            dst_old.ancestor_oids + [dst_old.head_rev_oid]
        )[-16:]
        dst_new.head_rev_oid = topicdock.compute_krev_oid(dst_new)
        _write_knowledge_doc(store, dst_new)

        reports = self._heal(store)
        self.assertIn(
            "knowledge_merged_cleanup", [r["name"] for r in reports]
        )
        conn = _connect(store)
        try:
            src_row = conn.execute(
                "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (src.k_uid,)
            ).fetchone()
            dst_row = conn.execute(
                "SELECT head_rev_oid FROM knowledge_docs WHERE k_uid=?",
                (dst_new.k_uid,),
            ).fetchone()
            before = dump_tables(conn)
            probe_before = topicdock.probe_knowledge_refs(conn, "alpha")
        finally:
            conn.close()
        self.assertIsNone(src_row)
        self.assertEqual(dst_row["head_rev_oid"], dst_new.head_rev_oid)
        self.assertFalse(src_path.exists())
        self.assertEqual([entry["status"] for entry in probe_before], ["merged"])
        self.assertEqual(probe_before[0]["merged_into"], dst_new.k_uid)

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
            probe_after = topicdock.probe_knowledge_refs(conn, "alpha")
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in before.items() if k != "meta"},
            {k: v for k, v in after.items() if k != "meta"},
        )
        self.assertEqual(probe_before, probe_after)

    def test_crashed_k_delete_residue_is_completed(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        conn = topicdock.get_or_create_db(ctx)
        try:
            stat = md_path.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                doc,
                topicdock.file_sha256(md_path),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
            text = md_path.read_text(encoding="utf-8")
            plan = topicdock.plan_k_cascade(conn, ctx, [doc.k_uid])
            topicdock.apply_k_cascade(conn, plan)
            topicdock.push_undo(
                conn,
                "k_delete",
                "删除知识",
                {
                    "deleted_uids": [doc.k_uid],
                    "pre_files": {str(md_path): text},
                },
            )
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(md_path.is_file())
        reports = self._heal(store)
        self.assertFalse(md_path.exists())
        self.assertIn("knowledge_delete_cleanup", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_crashed_k_delete_residue_on_crlf_file_is_completed(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        text = md_path.read_text(encoding="utf-8")
        md_path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
        pre_text = md_path.read_text(encoding="utf-8")  # CRLF → LF 归一
        conn = topicdock.get_or_create_db(ctx)
        try:
            topicdock.push_undo(
                conn,
                "k_delete",
                "删除 CRLF 知识",
                {
                    "deleted_uids": [doc.k_uid],
                    "pre_files": {str(md_path): pre_text},
                },
            )
            conn.commit()
        finally:
            conn.close()
        reports = self._heal(store)
        self.assertFalse(md_path.exists())
        self.assertIn("knowledge_delete_cleanup", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_amend_rollforward_rewrites_topic_knowledge_refs(self):
        store = make_store()
        build_rich_store(store)
        doc = _example_doc()
        _write_knowledge_doc(store, doc)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        refs = [
            {
                "k_uid": doc.k_uid,
                "k_slug": doc.k_slug,
                "rev_oid": doc.head_rev_oid,
                "note": "alpha 绑定",
            }
        ]
        hop_path = Path(store) / "hops" / topicdock.hop_file_name("H004")
        _inject_knowledge_refs(store, "H004", refs)
        new_sha = topicdock.file_sha256(hop_path)
        topicdock.atomic_write_text(
            Path(store) / ".topicdock-amend-pending.json",
            json.dumps(
                {"hop_id": "H004", "expected_sha": new_sha}, ensure_ascii=False
            ),
        )
        reports = self._heal(store)
        self.assertIn("amend_rollforward", [r["name"] for r in reports])

        conn = _connect(store)
        try:
            probe = topicdock.probe_knowledge_refs(conn, "alpha")
            before = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual([entry["status"] for entry in probe], ["ok"])
        self.assertEqual(probe[0]["k_uid"], doc.k_uid)

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in before.items() if k != "meta"},
            {k: v for k, v in after.items() if k != "meta"},
        )

    def test_knowledge_amend_pending_k_entries_roll_forward(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        old = _example_doc()
        md_path = _write_knowledge_doc(store, old)
        conn = topicdock.get_or_create_db(ctx)
        try:
            stat = md_path.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                old,
                topicdock.file_sha256(md_path),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
        finally:
            conn.close()

        newer = copy.deepcopy(old)
        newer.summary = old.summary + " k_entries 追平。"
        newer.head_rev_oid = topicdock.compute_krev_oid(newer)
        _write_knowledge_doc(store, newer)
        expected_sha = topicdock.file_sha256(md_path)
        topicdock.atomic_write_text(
            Path(store) / ".topicdock-amend-pending.json",
            json.dumps(
                {
                    "hop_id": "",
                    "expected_sha": "",
                    "k_entries": [
                        {
                            "k_uid": newer.k_uid,
                            "k_slug": newer.k_slug,
                            "old_rev_oid": old.head_rev_oid,
                            "new_rev_oid": newer.head_rev_oid,
                            "expected_md_sha": expected_sha,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )
        reports = self._heal(store)
        self.assertIn("knowledge_amend_rollforward", [r["name"] for r in reports])
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT head_rev_oid, rev_seq FROM knowledge_docs WHERE k_uid=?",
                (old.k_uid,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["head_rev_oid"], newer.head_rev_oid)
        self.assertEqual(int(row["rev_seq"]), int(newer.rev_seq))

    def test_missing_md_restores_from_krev_or_cleans_dangling_row(self):
        store = make_store()
        self._ensure_db(store)
        ctx = topicdock.StoreContext(Path(store))
        doc = _example_doc()
        md_path = _write_knowledge_doc(store, doc)
        conn = topicdock.get_or_create_db(ctx)
        try:
            stat = md_path.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                doc,
                topicdock.file_sha256(md_path),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
        finally:
            conn.close()
        md_path.unlink()
        _write_krev_for_doc(store, doc, base_rev_oid=doc.parent_oids[0])
        reports = self._heal(store)
        self.assertTrue(md_path.is_file())
        self.assertEqual(
            topicdock.parse_knowledge_md(
                md_path.read_text(encoding="utf-8")
            ).head_rev_oid,
            doc.head_rev_oid,
        )
        self.assertIn("knowledge_md_restored", [r["name"] for r in reports])

        store2 = make_store()
        self._ensure_db(store2)
        ctx2 = topicdock.StoreContext(Path(store2))
        doc2 = _example_doc()
        md_path2 = _write_knowledge_doc(store2, doc2)
        conn = topicdock.get_or_create_db(ctx2)
        try:
            stat = md_path2.stat()
            topicdock.upsert_knowledge_doc(
                conn,
                doc2,
                topicdock.file_sha256(md_path2),
                stat.st_mtime_ns,
                stat.st_size,
            )
            conn.commit()
        finally:
            conn.close()
        md_path2.unlink()
        reports = self._heal(store2)
        self.assertIn("knowledge_missing_cleaned", [r["name"] for r in reports])
        conn = _connect(store2)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (doc2.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_topic_merge_crash_window_clears_src_refs_and_matches_rebuild(self):
        store = make_store()
        builders = build_rich_store(store)
        refs = [
            {
                "k_uid": K_UID,
                "k_slug": _example_doc().k_slug,
                "rev_oid": _example_doc().head_rev_oid,
                "note": "merge 绑定",
            }
        ]
        _inject_knowledge_refs(store, "H004", refs)
        _inject_knowledge_refs(store, "H005", refs)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            counts = {
                row["topic_id"]: row["count"]
                for row in conn.execute(
                    "SELECT topic_id, COUNT(*) AS count FROM topic_knowledge_refs"
                    " GROUP BY topic_id"
                )
            }
        finally:
            conn.close()
        self.assertEqual(counts.get("alpha"), 1)
        self.assertEqual(counts.get("beta"), 1)

        alpha = builders["alpha"]
        alpha.add_hop(
            "H007",
            ["H004", "H005"],
            [
                topicdock.HopBlock(
                    item_id="C9",
                    op="create",
                    status="verified",
                    fields={
                        "结论正文": "合流后新增结论",
                        "一句话依据": "合流崩溃窗口测试",
                    },
                )
            ],
            created_at="2026-11-01T00:06:00Z",
            summary="并入 beta",
        )
        alpha.write_md()

        self._heal(store)
        conn = _connect(store)
        try:
            beta_row = conn.execute(
                "SELECT 1 FROM topics WHERE topic_id='beta'"
            ).fetchone()
            beta_refs = conn.execute(
                "SELECT COUNT(*) FROM topic_knowledge_refs WHERE topic_id='beta'"
            ).fetchone()[0]
            before = dump_tables(conn)
        finally:
            conn.close()
        self.assertIsNone(beta_row)
        self.assertEqual(beta_refs, 0)
        self.assertFalse((Path(store) / "topics" / "beta.md").exists())

        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(
            {k: v for k, v in before.items() if k != "meta"},
            {k: v for k, v in after.items() if k != "meta"},
        )


    def _new_peer(self, name):
        path = self.tmp_root / f"peer-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save_k(self, store, slug="peer-knowledge", **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out, fmt="bagit", *extra):
        return run_cli_json(
            [
                "export", "--out", str(out), "--format", fmt,
                "--store-dir", str(store), "--json", *extra,
            ]
        )

    def _import(self, store, src, *extra):
        return run_cli_json(
            [
                "import", "--from", str(src),
                "--store-dir", str(store), "--json", *extra,
            ]
        )

    def test_export_graph_structure(self):
        store = make_store()
        self._save_k(store, "graph-alpha", domain="search-ir")
        self._save_k(store, "graph-beta", domain="db-core")
        out = self.tmp_root / "graph-out"
        code, data = self._export(store, out, "graph")
        self.assertEqual(code, 0, data)
        self.assertTrue((out / "graph.json").is_file())
        self.assertTrue((out / "knowledge" / "graph-alpha.md").is_file())
        moc = out / "_MOC-search-ir.md"
        self.assertTrue(moc.is_file())
        text = moc.read_text(encoding="utf-8")
        self.assertIn("```mermaid", text)
        self.assertIn("graph-alpha.md", text)
        graph = json.loads((out / "graph.json").read_text(encoding="utf-8"))
        slugs = {node["slug"] for node in graph["nodes"]}
        self.assertEqual(slugs, {"graph-alpha", "graph-beta"})
        self.assertTrue((out / "manifest-sha256.txt").is_file())

    def test_export_bagit_manifest_and_published_ledger(self):
        store = make_store()
        saved = self._save_k(store, "bagit-alpha")
        out = self.tmp_root / "bagit-out"
        code, data = self._export(store, out, "bagit")
        self.assertEqual(code, 0, data)
        for name in ("bagit.txt", "manifest-sha256.txt", "tagmanifest-sha256.txt"):
            self.assertTrue((out / name).is_file(), name)
        self.assertTrue((out / "data" / "knowledge" / "bagit-alpha.md").is_file())
        manifest = (out / "manifest-sha256.txt").read_text(encoding="utf-8")
        lines = [line for line in manifest.splitlines() if line.strip()]
        self.assertTrue(lines)
        for line in lines:
            digest, rel_path = line.split("  ", 1)
            computed = hashlib.sha256((out / rel_path).read_bytes()).hexdigest()
            self.assertEqual(digest, computed, rel_path)
        published = json.loads(
            (Path(store) / ".topicdock-published.json").read_text(encoding="utf-8")
        )
        self.assertIn(saved["head_rev_oid"], published["published_oids"])

    def test_import_merges_tombstone_and_propagates_local_delete(self):
        source = self._new_peer("src")
        target = self._new_peer("dst")
        self._save_k(source, "spread-knowledge")
        first_pkg = self.tmp_root / "pkg-first"
        code, _ = self._export(source, first_pkg, "bagit")
        self.assertEqual(code, 0)
        code, data = self._import(target, first_pkg, "--dry-run")
        self.assertEqual(code, 0, data)
        self.assertTrue(data["dry_run"])
        code, data = self._import(target, first_pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("spread-knowledge", data["imported"])
        self.assertTrue((target / "knowledge" / "spread-knowledge.md").is_file())

        code, deleted = run_cli_json(
            [
                "k", "delete", "spread-knowledge", "--yes",
                "--store-dir", str(source), "--json",
            ]
        )
        self.assertEqual(code, 0, deleted)
        second_pkg = self.tmp_root / "pkg-second"
        code, _ = self._export(source, second_pkg, "bagit")
        self.assertEqual(code, 0)

        code, data = self._import(target, second_pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("spread-knowledge", data["deleted_locally"])
        self.assertFalse((target / "knowledge" / "spread-knowledge.md").exists())

    def test_import_fast_forward_and_section_merge(self):
        source = self._new_peer("ff-src")
        target = self._new_peer("ff-dst")
        base = self._save_k(source, "merge-knowledge")
        base_pkg = self.tmp_root / "merge-base"
        self._export(source, base_pkg, "bagit")
        code, _ = self._import(target, base_pkg)
        self.assertEqual(code, 0)

        # fast-forward: source moves ahead, target is an ancestor
        rev = _k_revision_payload(
            "merge-knowledge", base["k_uid"], base["head_rev_oid"], base["base_sha"],
            patch_meta={"summary": "快进摘要"},
        )
        code, second = _run_k_save(source, rev, self.tmp_root)
        self.assertEqual(code, 0, second)
        ff_pkg = self.tmp_root / "merge-forward"
        self._export(source, ff_pkg, "bagit")
        code, data = self._import(target, ff_pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("merge-knowledge", data["fast_forwarded"])

        # both sides concurrently edit the same section from the shared rev2 base
        target_md = target / "knowledge" / "merge-knowledge.md"
        base_doc = topicdock.parse_knowledge_md(target_md.read_text(encoding="utf-8"))
        base_sha = topicdock.sha256_text(target_md.read_text(encoding="utf-8"))

        def revise(store, body):
            payload = _k_revision_payload(
                "merge-knowledge", base_doc.k_uid, base_doc.head_rev_oid, base_sha,
                upsert_section=_k_section_payload(body=body),
            )
            return _run_k_save(store, payload, self.tmp_root)

        code, side_a = revise(source, "A 侧并发修订正文")
        self.assertEqual(code, 0, side_a)
        code, side_b = revise(target, "B 侧并发修订正文")
        self.assertEqual(code, 0, side_b)
        conflict_pkg = self.tmp_root / "merge-conflict"
        self._export(target, conflict_pkg, "bagit")
        code, data = self._import(source, conflict_pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("merge-knowledge", data["merged"])

        doc = topicdock.parse_knowledge_md(
            (source / "knowledge" / "merge-knowledge.md").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.rev_seq, 4)
        self.assertEqual(
            doc.parent_oids, [side_a["head_rev_oid"], side_b["head_rev_oid"]]
        )
        self.assertEqual(
            doc.ancestor_oids[:2], [side_a["head_rev_oid"], side_b["head_rev_oid"]]
        )
        s1 = next(section for section in doc.sections if section.sec_id == "S1")
        self.assertIn("A 侧并发修订正文", s1.body)
        self.assertIn("B 侧并发修订正文", s1.body)
        self.assertIn("--- [并发修订待合流] ---", s1.body)
        self.assertEqual(doc.sec_last_rev["S1"]["rev_seq"], 4)

    def test_import_eight_section_overflow_folds_losslessly(self):
        source = self._new_peer("ov-src")
        target = self._new_peer("ov-dst")
        base = self._save_k(source, "overflow-knowledge")
        base_pkg = self.tmp_root / "ov-base"
        self._export(source, base_pkg, "bagit")
        code, _ = self._import(target, base_pkg)
        self.assertEqual(code, 0)

        def extra_sections(start, count):
            return [
                _k_section_payload(
                    sec_id=f"S{start + offset}",
                    title=f"第 {start + offset} 节概念",
                    insight=f"第 {start + offset} 节直觉",
                    body=f"第 {start + offset} 节正文内容。",
                )
                for offset in range(count)
            ]

        def add_sections(store, sections):
            payload = _k_revision_payload(
                "overflow-knowledge", base["k_uid"], base["head_rev_oid"],
                base["base_sha"], upsert_section=sections,
            )
            return _run_k_save(store, payload, self.tmp_root)

        code, _ = add_sections(source, extra_sections(3, 4))  # S3..S6
        self.assertEqual(code, 0)
        code, _ = add_sections(target, extra_sections(7, 4))  # S7..S10
        self.assertEqual(code, 0)
        pkg = self.tmp_root / "ov-merge"
        self._export(target, pkg, "bagit")
        code, data = self._import(source, pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("overflow-knowledge", data["merged"])

        doc = topicdock.parse_knowledge_md(
            (source / "knowledge" / "overflow-knowledge.md").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(len(doc.sections), 8)
        folded = "\n".join(section.body for section in doc.sections)
        for index in range(9, 11):
            self.assertIn(f"第 {index} 节概念", folded)
        eighth = next(section for section in doc.sections if section.sec_id == "S8")
        self.assertEqual(eighth.examples, [])


# ---------- M4：L5 联合写路径（td k save / td save 内联 knowledge_mutations） ----------


def _k_uid_for(slug: str) -> str:
    return hashlib.md5(slug.encode("utf-8")).hexdigest()


def _k_section_payload(
    sec_id="S1",
    role="mental_model",
    title="倒排索引与 FTS5 直觉",
    insight="书尾页码表一秒定位",
    body=EXAMPLE_BODY,
    examples=None,
):
    payload = {
        "sec_id": sec_id,
        "title": title,
        "role": role,
        "insight": insight,
        "body": body,
    }
    if examples is not None:
        payload["examples"] = examples
    return payload


def _k_sections_payload(count=2):
    sections = [
        _k_section_payload(),
        _k_section_payload(
            sec_id="S2",
            role="mechanism",
            title="BM25 打分三大直觉与算例",
            insight="稀有词加分、重复封顶、长文打折",
            body=MECHANISM_BODY,
            examples=[
                {
                    "title": "短文 A vs 长水文 B 对账",
                    "scenario": "短文 A 含稀罕词 2 次；长水文 B 含常见词 10 次。",
                    "takeaway": "稀罕词基础分更高且重复被 k1 封顶，短文 A 稳居第一。",
                }
            ],
        ),
    ]
    for index in range(3, count + 1):
        sections.append(
            _k_section_payload(
                sec_id=f"S{index}",
                title=f"第 {index} 节概念",
                insight=f"第 {index} 节的单句直觉",
                body=f"第 {index} 节正文，含有一个足够具体的例子。",
            )
        )
    return sections


def _k_save_payload(slug="joint-knowledge", uid=None, *, sections=None, **overrides):
    payload = {
        "k_slug": slug,
        "k_uid": uid or _k_uid_for(slug),
        "base_rev_oid": None,
        "base_sha": None,
        "title": f"{slug} 教程标题",
        "domain": "search-ir",
        "aliases": ["BM25", "FTS5"],
        "summary": "倒排索引负责圈候选，BM25 负责谁排第一。",
        "valid_for": "SQLite FTS5 全文检索与关键词相关性排序。",
        "relations": [],
        "origin_topics": [],
        "sections": sections if sections is not None else _k_sections_payload(),
        "actor": "tester",
        "model": "test-model",
    }
    payload.update(overrides)
    return payload


def _k_revision_payload(slug, uid, base_rev_oid, base_sha, *, amend=False, **mutations):
    payload = {
        "k_slug": slug,
        "k_uid": uid,
        "base_rev_oid": base_rev_oid,
        "base_sha": base_sha,
        "mutations": mutations,
        "actor": "tester",
        "model": "test-model",
    }
    if amend:
        payload["amend"] = True
    return payload


def _join_topic_payload(topic_id="joint-topic", knowledge_mutations=None, **overrides):
    payload = {
        "topic_id": topic_id,
        "title": f"{topic_id} 主题标题",
        "base_hop": None,
        "base_sha": None,
        "session_id": "ses-joint",
        "actor": "tester",
        "summary": "联合蒸馏首轮",
        "mutations": [
            {
                "op": "create",
                "track": "C",
                "statement": "联合保存单轮落盘",
                "evidence_status": "verified",
                "basis": "基准证据",
            }
        ],
    }
    if knowledge_mutations is not None:
        payload["knowledge_mutations"] = knowledge_mutations
    payload.update(overrides)
    return payload


def _run_k_save(store, payload, tmp, *flags):
    path = Path(tmp) / "k-save-payload.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return run_cli_json(
        [
            "k", "save", "--json-file", str(path),
            "--store-dir", str(store), "--json", *flags,
        ]
    )


def _knowledge_md_path(store, slug):
    return Path(store) / "knowledge" / f"{slug}.md"


def _krev_path(store, rev_oid):
    return Path(store) / "k_revs" / topicdock.krev_file_name(rev_oid)


def _hop_header(store, hop_id):
    path = Path(store) / "hops" / topicdock.hop_file_name(hop_id)
    return topicdock.parse_hop_md(path.read_text(encoding="utf-8")).header


def _probe(store, topic_id):
    conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
    try:
        return topicdock.probe_knowledge_refs(conn, topic_id)
    finally:
        conn.close()


def _write_tombstone(store, uid, slug, max_rev_seq, last_rev_oid):
    entry = {
        "kind": "knowledge",
        "slug": slug,
        "deleted_at": "2026-12-05T00:00:00Z",
        "max_rev_seq": int(max_rev_seq),
        "last_rev_oid": str(last_rev_oid),
        "covered_oids": [str(last_rev_oid)],
        "absorbed_uids": [],
        "merged_into_uid": "",
    }
    path = Path(store) / "tombstones" / "index.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"v": 1, "tombstones": {uid: entry}}, ensure_ascii=False),
        encoding="utf-8",
    )
    conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO knowledge_tombstones(uid, kind, slug,"
            " deleted_at, max_rev_seq, last_rev_oid, covered_oids_json,"
            " absorbed_uids_json, merged_into_uid)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                uid, entry["kind"], slug, entry["deleted_at"], entry["max_rev_seq"],
                entry["last_rev_oid"], json.dumps(entry["covered_oids"]),
                json.dumps([]), "",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return entry


def _drop_knowledge_rows(store, uid, slug):
    ctx = topicdock.StoreContext(Path(store))
    conn = topicdock.get_or_create_db(ctx)
    try:
        plan = topicdock.plan_k_cascade(conn, ctx, [uid])
        topicdock.apply_k_cascade(conn, plan)
        conn.commit()
    finally:
        conn.close()
    md_path = _knowledge_md_path(store, slug)
    if md_path.is_file():
        md_path.unlink()


class TestSingleTurnJointSaveAndCAS(TopicDockTestCase):
    """M4：单轮联合落盘、双端 CAS、绑定继承/刷新/摘除、undo 双维回滚。"""

    def test_joint_save_lands_knowledge_binding_in_one_call(self):
        store = make_store()
        payload = _join_topic_payload(knowledge_mutations=[_k_save_payload()])
        code, data = run_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "OK")
        self.assertEqual(data["head_hop"], "H001")
        self.assertEqual(len(data["knowledge"]), 1)
        entry = data["knowledge"][0]
        self.assertEqual(entry["k_slug"], "joint-knowledge")
        self.assertRegex(entry["rev_oid"], r"^v1:[0-9a-f]{64}$")

        header = _hop_header(store, "H001")
        self.assertEqual(
            header["knowledge_refs"],
            [
                {
                    "k_uid": _k_uid_for("joint-knowledge"),
                    "k_slug": "joint-knowledge",
                    "rev_oid": entry["rev_oid"],
                    "note": "",
                }
            ],
        )
        probe = _probe(store, "joint-topic")
        self.assertEqual(len(probe), 1)
        self.assertEqual(probe[0]["status"], "ok")
        self.assertEqual(probe[0]["head_rev_oid"], entry["rev_oid"])

        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            row = conn.execute(
                "SELECT rev_seq, head_rev_oid, md_sha256 FROM knowledge_docs"
                " WHERE k_uid=?",
                (_k_uid_for("joint-knowledge"),),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["rev_seq"], 1)
        self.assertEqual(row["head_rev_oid"], entry["rev_oid"])
        md = _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
        self.assertEqual(topicdock.sha256_text(md), row["md_sha256"])

    def test_joint_save_cas_failure_writes_nothing_before_allocate(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        meta_path = Path(store) / ".topicdock-meta.json"
        meta_before = meta_path.read_bytes()
        hop_before = sorted(p.name for p in (Path(store) / "hops").glob("hop-*.md"))
        topic_md = (Path(store) / "topics" / "joint-topic.md").read_text(
            encoding="utf-8"
        )
        k_entry = first["knowledge"][0]

        bad_knowledge = {
            "k_slug": "joint-knowledge",
            "k_uid": k_entry["k_uid"],
            "base_rev_oid": "v1:" + "ff" * 32,
            "base_sha": "0" * 64,
            "mutations": {
                "patch_meta": {"summary": "不应落盘的摘要"}
            },
        }
        code, data = run_save(
            store,
            _join_topic_payload(
                base_hop="H001", base_sha=first["base_sha"],
                summary="知识 CAS 失败",
                knowledge_mutations=[bad_knowledge],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 4)
        self.assertEqual(data["status"], "STALE_BASE")
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(
            sorted(p.name for p in (Path(store) / "hops").glob("hop-*.md")),
            hop_before,
        )
        self.assertEqual(
            (Path(store) / "topics" / "joint-topic.md").read_text(encoding="utf-8"),
            topic_md,
        )

        good_knowledge = {
            "k_slug": "joint-knowledge",
            "k_uid": k_entry["k_uid"],
            "base_rev_oid": k_entry["rev_oid"],
            "base_sha": topicdock.sha256_text(
                _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
            ),
            "mutations": {"patch_meta": {"summary": "同样不应落盘"}},
        }
        code, data = run_save(
            store,
            _join_topic_payload(
                base_hop="H001", base_sha="0" * 64,
                summary="主题 CAS 失败",
                knowledge_mutations=[good_knowledge],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 4)
        self.assertEqual(data["status"], "STALE_BASE")
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(
            (Path(store) / "topics" / "joint-topic.md").read_text(encoding="utf-8"),
            topic_md,
        )

    def test_k_save_rev_seq_rules_and_amend(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0, first)
        self.assertEqual(first["rev_seq"], 1)
        self.assertRegex(first["echo"], r"^⚓ TopicDock-K: joint-knowledge \([0-9a-f]{6}@[0-9a-f]{6}\)$")

        revision = _k_revision_payload(
            "joint-knowledge", first["k_uid"], first["head_rev_oid"], first["base_sha"],
            patch_meta={"summary": "第二轮修订摘要"},
        )
        code, second = _run_k_save(store, revision, self.tmp_root)
        self.assertEqual(code, 0, second)
        self.assertEqual(second["rev_seq"], 2)
        self.assertNotEqual(second["head_rev_oid"], first["head_rev_oid"])

        amend = _k_revision_payload(
            "joint-knowledge", second["k_uid"], second["head_rev_oid"], second["base_sha"],
            amend=True, patch_meta={"summary": "原地 amend 摘要"},
        )
        code, third = _run_k_save(store, amend, self.tmp_root, "--amend")
        self.assertEqual(code, 0, third)
        self.assertEqual(third["rev_seq"], 2)
        self.assertNotEqual(third["head_rev_oid"], second["head_rev_oid"])
        doc = topicdock.parse_knowledge_md(
            _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.summary, "原地 amend 摘要")
        self.assertEqual(doc.rev_seq, 2)
        self.assertEqual(doc.parent_oids, [first["head_rev_oid"]])

        stale = _k_revision_payload(
            "joint-knowledge", third["k_uid"], first["head_rev_oid"], first["base_sha"],
            patch_meta={"summary": "过期基"},
        )
        code, data = _run_k_save(store, stale, self.tmp_root)
        self.assertEqual(code, 4)
        self.assertEqual(data["status"], "STALE_BASE")

    def test_k_save_amend_crash_window_rolls_forward_via_k_entries(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        amend = _k_revision_payload(
            "joint-knowledge", first["k_uid"], first["head_rev_oid"], first["base_sha"],
            amend=True, patch_meta={"summary": "崩溃窗口内的 amend 摘要"},
        )
        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected crash")
        ):
            code, _data = _run_k_save(store, amend, self.tmp_root, "--amend")
        self.assertEqual(code, 1)
        pending = Path(store) / ".topicdock-amend-pending.json"
        self.assertTrue(pending.is_file())
        pending_data = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(pending_data["k_entries"][0]["k_slug"], "joint-knowledge")
        disk = topicdock.parse_knowledge_md(
            _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
        )
        self.assertEqual(disk.summary, "崩溃窗口内的 amend 摘要")

        code, _ = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(pending.exists())
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            row = conn.execute(
                "SELECT rev_seq, head_rev_oid, md_sha256 FROM knowledge_docs"
                " WHERE k_uid=?",
                (first["k_uid"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["rev_seq"], 1)
        self.assertEqual(row["head_rev_oid"], disk.head_rev_oid)
        self.assertEqual(
            row["md_sha256"],
            topicdock.sha256_text(
                _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
            ),
        )

    def test_joint_amend_crash_window_rolls_forward_both_dimensions(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        entry = first["knowledge"][0]
        amend_payload = {
            "topic_id": "joint-topic",
            "base_hop": "H001",
            "base_sha": first["base_sha"],
            "session_id": "ses-joint",
            "actor": "tester",
            "summary": "联合 amend 崩溃窗口",
            "mutations": [],
            "knowledge_mutations": [
                _k_revision_payload(
                    entry["k_slug"], entry["k_uid"], entry["rev_oid"],
                    topicdock.sha256_text(
                        _knowledge_md_path(store, entry["k_slug"]).read_text(
                            encoding="utf-8"
                        )
                    ),
                    amend=True,
                    patch_meta={"summary": "联合 amend 的知识摘要"},
                )
            ],
        }
        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected crash")
        ):
            code, _data = run_save(store, amend_payload, self.tmp_root, "--amend")
        self.assertEqual(code, 1)
        pending = Path(store) / ".topicdock-amend-pending.json"
        self.assertTrue(pending.is_file())
        pending_data = json.loads(pending.read_text(encoding="utf-8"))
        self.assertTrue(pending_data["k_entries"])
        self.assertEqual(pending_data["hop_id"], "H001")

        disk = topicdock.parse_knowledge_md(
            _knowledge_md_path(store, entry["k_slug"]).read_text(encoding="utf-8")
        )
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(pending.exists())
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            krow = conn.execute(
                "SELECT head_rev_oid, md_sha256 FROM knowledge_docs WHERE k_uid=?",
                (entry["k_uid"],),
            ).fetchone()
            trow = conn.execute(
                "SELECT head_hop, md_sha256 FROM topics WHERE topic_id='joint-topic'"
            ).fetchone()
            hops = conn.execute(
                "SELECT COUNT(*) FROM hops WHERE hop_id='H001'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(krow["head_rev_oid"], disk.head_rev_oid)
        self.assertEqual(hops, 1)
        self.assertEqual(
            trow["md_sha256"],
            topicdock.sha256_text(
                (Path(store) / "topics" / "joint-topic.md").read_text(encoding="utf-8")
            ),
        )
        probe = _probe(store, "joint-topic")
        self.assertEqual(probe[0]["status"], "ok")
        self.assertEqual(probe[0]["head_rev_oid"], disk.head_rev_oid)

    def test_undo_rolls_back_topic_and_knowledge_in_one_step(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        entry = first["knowledge"][0]
        md_before = _knowledge_md_path(store, entry["k_slug"]).read_text(encoding="utf-8")

        revision = _join_topic_payload(
            base_hop="H001",
            base_sha=first["base_sha"],
            summary="联合修订第二轮",
            knowledge_mutations=[
                _k_revision_payload(
                    entry["k_slug"], entry["k_uid"], entry["rev_oid"],
                    topicdock.sha256_text(md_before),
                    patch_meta={"summary": "第二轮知识摘要"},
                )
            ],
        )
        code, second = run_save(store, revision, self.tmp_root)
        self.assertEqual(code, 0)
        self.assertNotEqual(second["knowledge"][0]["rev_oid"], entry["rev_oid"])

        code, undo = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(undo["op_type"], "save")
        self.assertEqual(
            _knowledge_md_path(store, entry["k_slug"]).read_text(encoding="utf-8"),
            md_before,
        )
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            topic = conn.execute(
                "SELECT head_hop FROM topics WHERE topic_id='joint-topic'"
            ).fetchone()
            doc = conn.execute(
                "SELECT rev_seq, head_rev_oid FROM knowledge_docs WHERE k_uid=?",
                (entry["k_uid"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(topic["head_hop"], "H001")
        self.assertEqual(doc["rev_seq"], 1)
        self.assertEqual(doc["head_rev_oid"], entry["rev_oid"])
        probe = _probe(store, "joint-topic")
        self.assertEqual(probe[0]["status"], "ok")
        self.assertEqual(probe[0]["bound_rev_oid"], entry["rev_oid"])

        code, undo = run_cli_json(
            ["undo", "--force", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(_knowledge_md_path(store, entry["k_slug"]).exists())
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM topics WHERE topic_id='joint-topic'"
                ).fetchone()
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (entry["k_uid"],)
                ).fetchone()
            )
        finally:
            conn.close()

    def test_knowledge_refs_inherit_suspect_refresh_and_deleted_cleanup(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        entry = first["knowledge"][0]
        md_text = _knowledge_md_path(store, entry["k_slug"]).read_text(encoding="utf-8")

        revision = _k_revision_payload(
            entry["k_slug"], entry["k_uid"], entry["rev_oid"],
            topicdock.sha256_text(md_text),
            patch_meta={"summary": "知识已前进到第二轮"},
        )
        code, second = _run_k_save(store, revision, self.tmp_root)
        self.assertEqual(code, 0)
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "suspect")

        inherit = _join_topic_payload(
            base_hop="H001", base_sha=first["base_sha"], summary="继承绑定",
            knowledge_mutations=[],
        )
        code, h2 = run_save(store, inherit, self.tmp_root)
        self.assertEqual(code, 0)
        self.assertEqual(h2["head_hop"], "H002")
        inherited = _hop_header(store, "H002")["knowledge_refs"]
        self.assertEqual(inherited[0]["rev_oid"], entry["rev_oid"])
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "suspect")

        refresh = _join_topic_payload(
            base_hop="H002", base_sha=h2["base_sha"], summary="显式刷新绑定",
            refresh_knowledge_refs=True,
            knowledge_mutations=[],
        )
        code, h3 = run_save(store, refresh, self.tmp_root)
        self.assertEqual(code, 0)
        refreshed = _hop_header(store, "H003")["knowledge_refs"]
        self.assertEqual(refreshed[0]["rev_oid"], second["head_rev_oid"])
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "ok")

        _write_tombstone(
            store, entry["k_uid"], entry["k_slug"], max_rev_seq=9,
            last_rev_oid=second["head_rev_oid"],
        )
        _drop_knowledge_rows(store, entry["k_uid"], entry["k_slug"])
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "deleted")
        cleanup = _join_topic_payload(
            base_hop="H003", base_sha=h3["base_sha"], summary="摘除死引用",
            knowledge_mutations=[],
        )
        code, h4 = run_save(store, cleanup, self.tmp_root)
        self.assertEqual(code, 0)
        self.assertNotIn("knowledge_refs", _hop_header(store, "H004"))
        self.assertEqual(_probe(store, "joint-topic"), [])

    def test_krev_mutual_backup_restores_hash_identical_md(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        md_path = _knowledge_md_path(store, "joint-knowledge")
        md_before = md_path.read_text(encoding="utf-8")
        krev_path = _krev_path(store, first["head_rev_oid"])
        self.assertTrue(krev_path.is_file())
        delta = topicdock.parse_krev_md(krev_path.read_text(encoding="utf-8"))
        for key in (
            "k_uid", "k_slug", "rev_seq", "head_rev_oid", "title", "domain",
            "aliases", "summary", "valid_for", "parent_oids", "ancestor_oids",
            "absorbed_uids", "sec_last_rev", "updated_at", "last_actor",
            "last_model", "relations", "origin_topics",
        ):
            self.assertIn(key, delta.header)
        self.assertEqual(len(delta.sections), 2)

        md_path.unlink()
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(md_path.is_file())
        restored = topicdock.parse_knowledge_md(md_path.read_text(encoding="utf-8"))
        self.assertEqual(restored.head_rev_oid, first["head_rev_oid"])
        self.assertEqual(
            topicdock.compute_krev_oid(restored), first["head_rev_oid"]
        )
        self.assertEqual(
            topicdock.sha256_text(md_path.read_text(encoding="utf-8")),
            topicdock.sha256_text(md_before),
        )

    def test_doctor_rebuild_equivalent_with_real_bindings(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        probe_before = _probe(store, "joint-topic")
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            before = dump_tables(conn)
        finally:
            conn.close()
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(before, after)
        self.assertEqual(_probe(store, "joint-topic"), probe_before)

    def test_merge_unions_refs_clears_src_rows_and_matches_rebuild(self):
        store = make_store()
        code, dst = run_save(
            store,
            _join_topic_payload(
                topic_id="dst-topic",
                knowledge_mutations=[_k_save_payload(slug="dst-knowledge")],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        code, src = run_save(
            store,
            _join_topic_payload(
                topic_id="src-topic",
                knowledge_mutations=[_k_save_payload(slug="src-knowledge")],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        dst_ref = dst["knowledge"][0]
        src_ref = src["knowledge"][0]

        code, data = run_cli_json(
            [
                "merge", "src-topic", "dst-topic", "--summary", "并流绑定",
                "--store-dir", str(store), "--json",
            ]
        )
        self.assertEqual(code, 0, data)
        refs = _hop_header(store, data["head_hop"])["knowledge_refs"]
        self.assertEqual(
            [ref["k_uid"] for ref in refs], [dst_ref["k_uid"], src_ref["k_uid"]]
        )
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            counts = {
                row["topic_id"]: row["count"]
                for row in conn.execute(
                    "SELECT topic_id, COUNT(*) AS count FROM topic_knowledge_refs"
                    " GROUP BY topic_id"
                )
            }
            before = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(counts.get("dst-topic"), 2)
        self.assertNotIn("src-topic", counts)
        self.assertEqual(
            [entry["status"] for entry in _probe(store, "dst-topic")],
            ["ok", "ok"],
        )
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            after = dump_tables(conn)
        finally:
            conn.close()
        self.assertEqual(before, after)

        code, _ = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            counts = {
                row["topic_id"]: row["count"]
                for row in conn.execute(
                    "SELECT topic_id, COUNT(*) AS count FROM topic_knowledge_refs"
                    " GROUP BY topic_id"
                )
            }
        finally:
            conn.close()
        self.assertEqual(counts.get("dst-topic"), 1)
        self.assertEqual(counts.get("src-topic"), 1)

    def test_k_save_recovers_uid_from_tombstone_and_clears_corrupt(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        corrupt = (
            Path(store) / "knowledge"
            / f"joint-knowledge-{first['k_uid'][:8]}.md.corrupt"
        )
        corrupt.write_text("隔离稿旧内容", encoding="utf-8")
        _write_tombstone(
            store, first["k_uid"], "joint-knowledge", max_rev_seq=5,
            last_rev_oid=first["head_rev_oid"],
        )
        _drop_knowledge_rows(store, first["k_uid"], "joint-knowledge")

        recover_payload = _k_save_payload(
            slug="joint-knowledge", uid=first["k_uid"],
            recover_uid=first["k_uid"],
            summary="从墓碑恢复的摘要",
        )
        code, data = _run_k_save(store, recover_payload, self.tmp_root)
        self.assertEqual(code, 0, data)
        self.assertEqual(data["rev_seq"], 6)
        doc = topicdock.parse_knowledge_md(
            _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.rev_seq, 6)
        self.assertEqual(doc.parent_oids, [first["head_rev_oid"]])
        self.assertFalse(corrupt.exists())
        ledger, is_corrupt = topicdock.read_tombstones_ledger(
            topicdock.StoreContext(Path(store))
        )
        self.assertFalse(is_corrupt)
        self.assertNotIn(first["k_uid"], ledger)

    def test_similar_knowledge_hint_for_new_doc(self):
        store = make_store()
        code, _ = _run_k_save(
            store,
            _k_save_payload(slug="fts-bm25-basics", title="FTS5 与 BM25 入门"),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        code, data = _run_k_save(
            store,
            _k_save_payload(slug="fts-bm25-advanced", title="FTS5 与 BM25 进阶"),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        hints = data.get("similar_knowledge") or []
        self.assertTrue(hints)
        self.assertEqual(hints[0]["k_slug"], "fts-bm25-basics")
        self.assertGreaterEqual(hints[0]["score"], 35)

    def test_single_section_payload_ratio_and_fifty_docs_disk(self):
        store = make_store()
        sections = _k_sections_payload(6)
        for section in sections:
            section["body"] = "费曼式正文段落。" * 30
        full = _k_save_payload(slug="six-sections", sections=sections)
        code, first = _run_k_save(store, full, self.tmp_root)
        self.assertEqual(code, 0)
        modified = copy.deepcopy(sections[2])
        modified["title"] = "第 3 节局部更新"
        modified["body"] = "只修改单个章节的正文载荷。"
        single = _k_revision_payload(
            "six-sections", first["k_uid"], first["head_rev_oid"], first["base_sha"],
            upsert_section=[modified],
        )
        full_rewrite_sections = copy.deepcopy(sections)
        full_rewrite_sections[2] = modified
        full_rewrite = _k_revision_payload(
            "six-sections", first["k_uid"], first["head_rev_oid"], first["base_sha"],
            upsert_section=full_rewrite_sections,
        )
        single_bytes = len(json.dumps(single, ensure_ascii=False).encode("utf-8"))
        full_bytes = len(json.dumps(full_rewrite, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(single_bytes * 4, full_bytes)

        for index in range(50):
            slug = f"corpus-{index:02d}"
            max_sections = _k_sections_payload(8)
            for section in max_sections:
                section["body"] = "满配费曼正文。" * 25
                if "examples" not in section:
                    section["examples"] = [
                        {
                            "title": f"{section['sec_id']} 算例",
                            "scenario": "输入 3 条样本，命中 2 个候选。",
                            "takeaway": "按分数排序后取前 2。",
                        }
                    ]
            code, _ = _run_k_save(
                store,
                _k_save_payload(
                    slug=slug,
                    uid=_k_uid_for(slug),
                    sections=max_sections,
                ),
                self.tmp_root,
            )
            self.assertEqual(code, 0, slug)
        total = 0
        for sub in ("knowledge", "k_revs", "tombstones"):
            directory = Path(store) / sub
            if directory.is_dir():
                total += sum(p.stat().st_size for p in directory.iterdir())
        self.assertLess(total, 1024 * 1024)


class TestKnowledgeWriteGuards(TopicDockTestCase):
    """M4：封板台账对知识修订 undo 的恒强制拦截。"""

    def test_undo_blocked_when_new_krev_oid_is_published(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        (Path(store) / ".topicdock-published.json").write_text(
            json.dumps(
                {"v": 1, "published_oids": [first["head_rev_oid"]]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        md_before = _knowledge_md_path(store, "joint-knowledge").read_text(
            encoding="utf-8"
        )
        code, data = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 7)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertIn("UNDO_BLOCKED", data["error"])
        self.assertEqual(
            _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8"),
            md_before,
        )
        code, data = run_cli_json(
            ["undo", "--force", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7)
        self.assertIn("UNDO_BLOCKED", data["error"])

    def test_k_save_ensure_gitignore_is_idempotent(self):
        store = make_store()
        gitignore = Path(store) / ".gitignore"
        lines = [
            line
            for line in gitignore.read_text(encoding="utf-8").splitlines()
            if line != "*.corrupt"
        ]
        gitignore.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        content = gitignore.read_text(encoding="utf-8")
        self.assertIn("*.corrupt", content.splitlines())
        stat_before = gitignore.stat().st_mtime_ns
        revision = _k_revision_payload(
            "joint-knowledge", first["k_uid"], first["head_rev_oid"],
            first["base_sha"], patch_meta={"summary": "第二次知识保存"},
        )
        code, _ = _run_k_save(store, revision, self.tmp_root)
        self.assertEqual(code, 0)
        self.assertEqual(gitignore.stat().st_mtime_ns, stat_before)


class TestM4ReviewFixes(TopicDockTestCase):
    """M4 审查修复：head 缺失预演/绑定继承、refresh 保留 missing/merged、
    无墓碑 .corrupt 恢复、fork + knowledge_mutations。"""

    def test_head_missing_update_retract_keeps_bindings(self):
        store = make_store()
        payload = _join_topic_payload(knowledge_mutations=[_k_save_payload()])
        payload["mutations"].append(
            {"op": "create", "track": "Q", "statement": "断链前的未决问题"}
        )
        code, first = run_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, first)
        entry = first["knowledge"][0]
        (Path(store) / "hops" / "hop-001.md").unlink()

        code, data = run_save(
            store,
            {
                "topic_id": "joint-topic",
                "base_hop": "H001",
                "base_sha": first["base_sha"],
                "session_id": "ses-joint",
                "actor": "tester",
                "summary": "断链后续写",
                "mutations": [
                    {"op": "update", "item_id": "C1", "statement": "断链后更新的结论"},
                    {"op": "retract", "item_id": "Q1"},
                ],
            },
            self.tmp_root,
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["head_hop"], "H002")
        md = (Path(store) / "topics" / "joint-topic.md").read_text(encoding="utf-8")
        self.assertIn("断链后更新的结论", md)
        self.assertNotIn("[joint-topic:Q1]", md)
        refs = _hop_header(store, "H002")["knowledge_refs"]
        self.assertEqual(refs[0]["k_uid"], entry["k_uid"])
        self.assertEqual(refs[0]["rev_oid"], entry["rev_oid"])
        probe = _probe(store, "joint-topic")
        self.assertEqual(probe[0]["status"], "ok")

    def test_refresh_keeps_missing_and_merged_bindings(self):
        store = make_store()
        code, first = run_save(
            store, _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        entry = first["knowledge"][0]
        _drop_knowledge_rows(store, entry["k_uid"], entry["k_slug"])
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "missing")

        refresh = _join_topic_payload(
            base_hop="H001", base_sha=first["base_sha"], summary="刷新 missing 绑定",
            refresh_knowledge_refs=True, knowledge_mutations=[],
        )
        code, h2 = run_save(store, refresh, self.tmp_root)
        self.assertEqual(code, 0)
        refs = _hop_header(store, "H002")["knowledge_refs"]
        self.assertEqual(refs[0]["k_uid"], entry["k_uid"])
        self.assertEqual(refs[0]["rev_oid"], entry["rev_oid"])
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "missing")

        code, target = _run_k_save(
            store, _k_save_payload(slug="merged-target"), self.tmp_root
        )
        self.assertEqual(code, 0)
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            conn.execute(
                "INSERT OR REPLACE INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (entry["k_uid"], target["k_uid"]),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(_probe(store, "joint-topic")[0]["status"], "merged")

        explicit = _join_topic_payload(
            base_hop="H002", base_sha=h2["base_sha"], summary="显式保留 merged 绑定",
            knowledge_refs=[dict(refs[0], note="merged 保留")],
            knowledge_mutations=[],
        )
        code, h3 = run_save(store, explicit, self.tmp_root)
        self.assertEqual(code, 0)
        kept = _hop_header(store, "H003")["knowledge_refs"]
        self.assertEqual(kept[0]["k_uid"], entry["k_uid"])
        self.assertEqual(kept[0]["note"], "merged 保留")
        probe = _probe(store, "joint-topic")
        self.assertEqual(probe[0]["status"], "merged")

    def test_recover_uid_from_real_corrupt_quarantine_without_tombstone(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0)
        krev = _krev_path(store, first["head_rev_oid"])
        krev.unlink()
        md_path = _knowledge_md_path(store, "joint-knowledge")
        text = md_path.read_text(encoding="utf-8")
        md_path.write_text(
            text.replace(EXAMPLE_BODY, "被篡改但可解析的正文"), encoding="utf-8"
        )
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        corrupt = (
            Path(store) / "knowledge"
            / f"joint-knowledge-{first['k_uid'][:8]}.md.corrupt"
        )
        self.assertTrue(corrupt.is_file())
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (first["k_uid"],)
                ).fetchone()
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM knowledge_tombstones WHERE uid=?",
                    (first["k_uid"],),
                ).fetchone()
            )
        finally:
            conn.close()
        ledger, is_corrupt = topicdock.read_tombstones_ledger(
            topicdock.StoreContext(Path(store))
        )
        self.assertFalse(is_corrupt)
        self.assertNotIn(first["k_uid"], ledger)
        corrupt_doc = topicdock.parse_knowledge_md(
            corrupt.read_text(encoding="utf-8")
        )
        self.assertEqual(corrupt_doc.rev_seq, 1)

        recover = _k_save_payload(
            slug="joint-knowledge", uid=first["k_uid"],
            recover_uid=first["k_uid"], summary="无墓碑隔离稿恢复",
        )
        code, data = _run_k_save(store, recover, self.tmp_root)
        self.assertEqual(code, 0, data)
        self.assertEqual(data["rev_seq"], 1)
        doc = topicdock.parse_knowledge_md(
            _knowledge_md_path(store, "joint-knowledge").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.rev_seq, 1)
        self.assertEqual(doc.parent_oids, [first["head_rev_oid"]])
        self.assertFalse(corrupt.exists())

    def test_fork_inherits_and_merges_knowledge_with_cas_guard(self):
        store = make_store()
        code, source = run_save(
            store,
            _join_topic_payload(
                topic_id="src-topic",
                knowledge_mutations=[_k_save_payload(slug="src-knowledge")],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 0)
        inherited = source["knowledge"][0]
        base_md = _knowledge_md_path(store, inherited["k_slug"]).read_text(
            encoding="utf-8"
        )
        revision = _k_revision_payload(
            inherited["k_slug"], inherited["k_uid"], inherited["rev_oid"],
            topicdock.sha256_text(base_md),
            patch_meta={"summary": "fork 同轮修订"},
        )
        new_doc = _k_save_payload(slug="fork-new-knowledge")
        fork_payload = _join_topic_payload(
            topic_id="src-topic", base_hop="H001", base_sha=source["base_sha"],
            summary="分叉并合入知识",
            knowledge_mutations=[revision, new_doc],
        )
        code, fork = run_save(
            store, fork_payload, self.tmp_root, "--fork-as", "fork-topic"
        )
        self.assertEqual(code, 0, fork)
        self.assertEqual(fork["topic_id"], "fork-topic")
        refs = _hop_header(store, fork["head_hop"])["knowledge_refs"]
        self.assertEqual(
            [ref["k_uid"] for ref in refs],
            [inherited["k_uid"], new_doc["k_uid"]],
        )
        self.assertEqual(refs[0]["rev_oid"], fork["knowledge"][0]["rev_oid"])
        self.assertNotEqual(refs[0]["rev_oid"], inherited["rev_oid"])
        self.assertEqual(
            [entry["status"] for entry in _probe(store, "fork-topic")],
            ["ok", "ok"],
        )

        meta_path = Path(store) / ".topicdock-meta.json"
        meta_before = meta_path.read_bytes()
        hops_before = sorted(p.name for p in (Path(store) / "hops").glob("hop-*.md"))
        bad = _k_revision_payload(
            inherited["k_slug"], inherited["k_uid"], "v1:" + "ff" * 32, "0" * 64,
            patch_meta={"summary": "不应落盘"},
        )
        bad_fork = _join_topic_payload(
            topic_id="src-topic", base_hop="H001", base_sha=source["base_sha"],
            summary="CAS 失败分叉",
            knowledge_mutations=[bad],
        )
        code, data = run_save(
            store, bad_fork, self.tmp_root, "--fork-as", "fork-bad"
        )
        self.assertEqual(code, 4)
        self.assertEqual(data["status"], "STALE_BASE")
        self.assertFalse((Path(store) / "topics" / "fork-bad.md").exists())
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(
            sorted(p.name for p in (Path(store) / "hops").glob("hop-*.md")),
            hops_before,
        )

    def _real_corrupt_quarantine(self, store, slug):
        code, first = _run_k_save(
            store, _k_save_payload(slug=slug), self.tmp_root
        )
        self.assertEqual(code, 0, first)
        _krev_path(store, first["head_rev_oid"]).unlink()
        md_path = _knowledge_md_path(store, slug)
        text = md_path.read_text(encoding="utf-8")
        md_path.write_text(
            text.replace(EXAMPLE_BODY, "被篡改但可解析的正文"), encoding="utf-8"
        )
        code, _ = run_cli_json(["doctor", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        corrupt = (
            Path(store) / "knowledge"
            / f"{slug}-{first['k_uid'][:8]}.md.corrupt"
        )
        self.assertTrue(corrupt.is_file())
        return first, corrupt

    def test_recover_uid_rejects_illegal_corrupt_lineage(self):
        cases = {
            "rev_seq_zero": (
                r"^rev_seq: .*$", "rev_seq: 0"
            ),
            "head_malformed": (
                r"^head_rev_oid: .*$", 'head_rev_oid: "v1:short"'
            ),
            "parent_malformed": (
                r"^parent_oids: .*$", 'parent_oids: ["not-an-oid"]'
            ),
            "ancestor_over_limit": (
                r"^ancestor_oids: .*$",
                "ancestor_oids: " + json.dumps(
                    ["v1:" + f"{index:02x}" * 32 for index in range(17)]
                ),
            ),
        }
        store = make_store()
        for name, (pattern, replacement) in cases.items():
            with self.subTest(case=name):
                slug = f"corrupt-{name.replace('_', '-')}"
                first, corrupt = self._real_corrupt_quarantine(store, slug)
                text = corrupt.read_text(encoding="utf-8")
                mutated = re.sub(
                    pattern, replacement, text, count=1, flags=re.MULTILINE
                )
                self.assertNotEqual(mutated, text)
                corrupt.write_text(mutated, encoding="utf-8")
                recover = _k_save_payload(
                    slug=slug, uid=first["k_uid"],
                    recover_uid=first["k_uid"],
                    summary=f"非法血统 {name}",
                )
                code, data = _run_k_save(store, recover, self.tmp_root)
                self.assertEqual(code, 7, data)
                self.assertEqual(data["status"], "INVALID_INPUT")
                self.assertTrue(corrupt.exists())
                self.assertFalse(_knowledge_md_path(store, slug).exists())
                conn = topicdock.get_or_create_db(
                    topicdock.StoreContext(Path(store))
                )
                try:
                    self.assertIsNone(
                        conn.execute(
                            "SELECT 1 FROM knowledge_docs WHERE k_uid=?",
                            (first["k_uid"],),
                        ).fetchone()
                    )
                finally:
                    conn.close()

    def test_recover_corrupt_undo_restores_quarantine_and_removes_published(self):
        store = make_store()
        first, corrupt = self._real_corrupt_quarantine(
            store, "corrupt-undo"
        )
        original = corrupt.read_text(encoding="utf-8")
        recover = _k_save_payload(
            slug="corrupt-undo", uid=first["k_uid"],
            recover_uid=first["k_uid"], summary="恢复后可 undo",
        )
        code, data = _run_k_save(store, recover, self.tmp_root)
        self.assertEqual(code, 0, data)
        new_krev = _krev_path(store, data["head_rev_oid"])
        self.assertTrue(new_krev.is_file())
        self.assertFalse(corrupt.exists())

        code, undo = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undo)
        self.assertTrue(corrupt.is_file())
        self.assertEqual(corrupt.read_text(encoding="utf-8"), original)
        self.assertFalse(_knowledge_md_path(store, "corrupt-undo").exists())
        self.assertFalse(new_krev.exists())
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM knowledge_docs WHERE k_uid=?", (first["k_uid"],)
                ).fetchone()
            )
        finally:
            conn.close()


# ---------- M5：读路径与知识命令集（td match/use/view + td k list/use/view/match） ----------


class TestKnowledgeRetrievalAndPointView(TopicDockTestCase):
    """M5：QS-K2 渐进披露（自截断脉络卡 + 两层分页）与 QS-K3 零 open/预算。"""

    def _bound_store(self, *, slug="joint-knowledge", sections=None, **overrides):
        """真实 `td save` 联合落盘：topic joint-topic + 1 篇绑定知识（状态 ok）。"""
        store = make_store()
        payload = _join_topic_payload(
            mutations=[
                {
                    "op": "create",
                    "track": "C",
                    "statement": "BM25 检索机制与倒排索引",
                    "evidence_status": "verified",
                    "basis": "基准证据",
                }
            ],
            knowledge_mutations=[
                _k_save_payload(slug=slug, sections=sections, **overrides)
            ],
        )
        code, data = run_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, data)
        return store, data

    def _save_doc(self, store, slug, *, sections=None, **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, sections=sections, **overrides),
            self.tmp_root,
        )
        self.assertEqual(code, 0, data)
        return data

    def _count_knowledge_opens(self, store, callback):
        knowledge_dir = Path(store) / "knowledge"
        opened = []
        real_open = Path.open

        def spy(path, *args, **kwargs):
            if knowledge_dir in path.parents:
                opened.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", spy):
            callback()
        return opened

    def _seed_bulk_knowledge(self, store, count=100):
        """QS-K3 accepted 场景：40 Topic + 100 Knowledge 温库（0 open 基线）。"""
        build_big_corpus(store, n_topics=40, hops_per_topic=1)
        for index in range(count):
            doc = copy.deepcopy(_example_doc())
            doc.k_uid = hashlib.md5(f"bulk-{index}".encode("utf-8")).hexdigest()
            doc.k_slug = f"bulk-{index:03d}"
            doc.title = f"知识包 {index:03d} BM25 教程"
            doc.summary = f"第 {index:03d} 篇知识包摘要：倒排索引圈候选，BM25 排座次。"
            doc.updated_at = (
                f"2026-12-04T08:{index // 60:02d}:{index % 60:02d}Z"
            )
            doc.head_rev_oid = topicdock.compute_krev_oid(doc)
            _write_knowledge_doc(store, doc)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)

    # ---- td match：results + Top≤5 知识卡 ----

    def test_match_returns_results_and_knowledge_cards(self):
        store, _saved = self._bound_store()
        code, data = run_cli_json(
            ["match", "--topic", "BM25", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertIn("results", data)
        self.assertIn("knowledge", data)
        self.assertTrue(data["results"])
        self.assertEqual(len(data["knowledge"]), 1)
        card = data["knowledge"][0]
        for key in (
            "k_uid", "k_slug", "title", "domain", "aliases", "summary",
            "valid_for", "tier", "matched_terms", "score", "head_rev_oid",
            "outline",
        ):
            self.assertIn(key, card)
        self.assertEqual(card["k_slug"], "joint-knowledge")
        self.assertEqual(card["outline"][0].split(":")[0], "S1")

    def test_match_cards_are_self_truncated_and_top_five(self):
        store = make_store()
        long_summary = (
            "倒排索引先圈候选，BM25 再排座次，稀有词得分高、长文打折。" * 5
        )[:120]
        long_valid = (
            "适用于 SQLite FTS5 全文检索与关键词相关性排序；不适用于纯语义向量检索。"
            * 4
        )[:120]
        aliases = [
            ("BM25" + "概念" * 8)[:20], ("FTS5" + "概念" * 8)[:20],
            ("TFIDF" + "概念" * 8)[:20], ("倒排索引" + "概念" * 6)[:20],
            ("词频饱和" + "概念" * 6)[:20], ("长度归一化" + "概念" * 5)[:20],
        ]

        def maxed_sections():
            def section(number, role="mental_model", example=False):
                payload = {
                    "sec_id": f"S{number}",
                    "title": (f"第{number}节" + "超长章节标题预算压力测试")[:36],
                    "role": role,
                    "insight": (f"第{number}节直觉" + "用于压力测试的单句洞察描述")[:80],
                    "body": "正文示例。",
                }
                if example:
                    payload["examples"] = [
                        {"title": "算例", "scenario": "场景", "takeaway": "结论"}
                    ]
                return payload

            return [section(1), section(2, "mechanism", True)] + [
                section(number) for number in range(3, 9)
            ]

        # 秒粒度平局夹具：全部保存固定同一 _utc_now，updated_at DESC 平局恒定成立，
        # 由 k_slug ASC 决定性生效（跨秒边界时 budget-0 会跌出 Top-5 导致 KeyError 抖动）。
        with mock.patch.object(
            topicdock, "_utc_now", lambda: "2026-12-04T08:00:00Z"
        ):
            for index in range(6):
                sections = maxed_sections() if index == 0 else _k_sections_payload(2)
                code, data = _run_k_save(
                    store,
                    _k_save_payload(
                        slug=f"budget-{index}",
                        sections=sections,
                        summary=long_summary,
                        valid_for=long_valid,
                        aliases=aliases,
                        title="满配知识卡自截断预算与 Top5 聚合上限" + "主题",
                    ),
                    self.tmp_root,
                )
                self.assertEqual(code, 0, data)

        code, data = run_cli_json(
            ["match", "--topic", "BM25", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        cards = data["knowledge"]
        self.assertLessEqual(len(cards), 5)
        for card in cards:
            size = len(
                json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
            )
            self.assertLessEqual(size, 1450, card["k_slug"])
        maxed = {card["k_slug"]: card for card in cards}["budget-0"]
        self.assertTrue(
            len(maxed["outline"]) < 8 or maxed["outline"][-1].endswith("…"),
            "满配 8 节卡未被自截断",
        )
        embedded = json.dumps(
            {"knowledge": cards}, ensure_ascii=False, indent=2
        ).encode("utf-8")
        baseline = json.dumps(
            {"knowledge": []}, ensure_ascii=False, indent=2
        ).encode("utf-8")
        self.assertLessEqual(len(embedded) - len(baseline), 8000)
        for card in cards:
            one = json.dumps(
                {"knowledge": [card]}, ensure_ascii=False, indent=2
            ).encode("utf-8")
            one_base = json.dumps(
                {"knowledge": []}, ensure_ascii=False, indent=2
            ).encode("utf-8")
            self.assertLessEqual(len(one) - len(one_base), 1600, card["k_slug"])

    def test_match_scope_all_degrades_when_knowledge_index_unavailable(self):
        store, _saved = self._bound_store()
        with mock.patch.object(topicdock, "_K_FTS_AVAILABLE", False):
            code, data = run_cli_json(
                ["match", "--topic", "BM25", "--scope", "all",
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, data)
            self.assertIn("results", data)
            self.assertEqual(data["knowledge"], [])
            self.assertTrue(data["knowledge_unavailable"])

            code, _ = run_cli_json(
                ["match", "--topic", "BM25", "--scope", "knowledge",
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 1)

        code, data = run_cli_json(
            ["match", "--topic", "BM25", "--scope", "topic",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertNotIn("knowledge", data)

    # ---- td k list：两层分页 + domains 汇总 ----

    def test_k_list_default_two_layer_and_expanded_detail(self):
        store = make_store()
        domains = ("search-ir", "database", "http")
        for index in range(5):
            self._save_doc(
                store, f"list-{index}", domain=domains[index % 3],
                summary=f"第 {index} 篇摘要：概念气味词与短直觉。",
            )

        code, data = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["status"], "OK")
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["page_size"], 10)
        self.assertEqual(data["total"], 5)
        self.assertEqual(sum(data["domains"].values()), 5)
        self.assertEqual(
            sorted(item["index"] for item in data["items"]), [1, 2, 3, 4, 5]
        )
        self.assertNotIn("outline", data["items"][0])
        self.assertNotIn("_outlines", data)

        code, out = run_cli(["k", "list", "--store-dir", str(store)])
        self.assertEqual(code, 0)
        self.assertIn("- [1]", out)
        self.assertNotIn("1.1", out)  # total>3：默认折叠第 3 层
        for line in out.splitlines():
            self.assertFalse(line.strip().startswith("|"), line)
            self.assertNotIn("|---", line)
        for hint in ("下一页", "只看", "看 1"):
            self.assertIn(hint, out)

        code, expanded = run_cli_json(
            ["k", "list", "--detail", "expanded",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, expanded)
        self.assertTrue(expanded["items"][0]["outline"])

        # total<=3 自动展开第 3 层章节菜单（独立 store，避免 local 指针复用）
        small = self.tmp_root / "small-store"
        code, _init = run_cli_json(
            ["init", "--scope", "local", "--path", str(small), "--json"]
        )
        self.assertEqual(code, 0)
        self._save_doc(small, "small-a")
        self._save_doc(small, "small-b")
        code, out = run_cli(["k", "list", "--store-dir", str(small)])
        self.assertEqual(code, 0)
        self.assertIn("1.1", out)

    # ---- td k view：--outline 与 index.sec 点号直达 ----

    def test_k_view_outline_and_point_direct(self):
        store = make_store()
        self._save_doc(store, "point-view")

        code, outline = run_cli_json(
            ["k", "view", "1", "--outline",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, outline)
        self.assertEqual(outline["k_slug"], "point-view")
        indices = [entry["index"] for entry in outline["outline"]]
        self.assertEqual(indices, ["1.1", "1.2"])

        code, section = run_cli_json(
            ["k", "view", "1.2", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, section)
        self.assertEqual(section["section"]["sec_id"], "S2")
        self.assertIn(MECHANISM_BODY, section["text"])
        self.assertNotIn(EXAMPLE_BODY, section["text"])

        code, full = run_cli_json(
            ["k", "view", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, full)
        self.assertIn(EXAMPLE_BODY, full["text"])
        self.assertIn(MECHANISM_BODY, full["text"])

    # ---- td use --knowledge / td view --knowledge ----

    def test_use_knowledge_inline_full_and_section(self):
        store, _saved = self._bound_store()

        code, data = run_cli_json(
            ["use", "joint-topic", "--knowledge", "full",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(len(data["bound_knowledge"]), 1)
        self.assertEqual(data["bound_knowledge"][0]["status"], "ok")
        self.assertEqual(len(data["knowledge"]), 1)
        self.assertIn(EXAMPLE_BODY, data["knowledge"][0]["text"])
        self.assertIn(MECHANISM_BODY, data["knowledge"][0]["text"])

        code, sliced = run_cli_json(
            ["use", "joint-topic", "--knowledge", "joint-knowledge:S2",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, sliced)
        self.assertIn(MECHANISM_BODY, sliced["knowledge"][0]["text"])
        self.assertNotIn(EXAMPLE_BODY, sliced["knowledge"][0]["text"])

        code, plain = run_cli_json(
            ["use", "joint-topic", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, plain)
        self.assertIn("bound_knowledge", plain)
        self.assertNotIn("knowledge", plain)

        code, viewed = run_cli_json(
            ["view", "joint-topic", "--knowledge",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, viewed)
        self.assertIn("artifacts", viewed)
        self.assertEqual(len(viewed["bound_knowledge"]), 1)
        self.assertIn(EXAMPLE_BODY, viewed["knowledge"][0]["text"])
        self.assertIn(MECHANISM_BODY, viewed["knowledge"][0]["text"])

    def test_k_use_without_selector_reuses_list_view(self):
        store = make_store()
        self._save_doc(store, "use-a")
        self._save_doc(store, "use-b")
        code, data = run_cli_json(
            ["k", "use", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["items"]), 2)

    # ---- QS-K3：温库零 open 与 100 知识包 match 预算 ----

    def test_read_commands_zero_knowledge_open_and_match_budget(self):
        store = make_store()
        self._seed_bulk_knowledge(store, 100)
        self.assertEqual(
            len(list((Path(store) / "topics").glob("*.md"))), 40
        )
        self.assertEqual(
            len(list((Path(store) / "knowledge").glob("*.md"))), 100
        )
        commands = (
            ["match", "--topic", "BM25"],
            ["use", "t001"],
            ["k", "list"],
            ["k", "view", "1", "--outline"],
            ["k", "match", "--query", "BM25"],
        )

        def run_commands():
            for argv in commands:
                code, _ = run_cli_json(
                    [*argv, "--store-dir", str(store), "--json"]
                )
                self.assertEqual(code, 0, argv)

        self.assertEqual(self._count_knowledge_opens(store, run_commands), [])

        # 预热一次后计时：60ms 预算的 2× 余量断言（≤120ms）。
        run_cli_json(["match", "--topic", "BM25", "--store-dir", str(store), "--json"])
        started = time.perf_counter()
        code, data = run_cli_json(
            ["match", "--topic", "BM25", "--store-dir", str(store), "--json"]
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(code, 0, data)
        self.assertLessEqual(elapsed, 0.120, f"match 端到端 {elapsed * 1000:.1f}ms")

    # ---- review r1：卡片截断必须终止（四字节极限字段） ----

    def test_match_card_truncation_terminates_for_four_byte_fields(self):
        emoji = "\U0001F600"
        outline = [
            {
                "sec_id": f"S{number}",
                "title": emoji * 36,
                "role": "mental_model",
                "insight": emoji * 80,
            }
            for number in range(1, 9)
        ]
        row = {
            "k_uid": "a" * 32,
            "k_slug": "slug-" + "x" * 58,
            "title": emoji * 60,
            "domain": "domain",
            "aliases_json": json.dumps(
                [chr(0x1F600 + offset) * 20 for offset in range(6)],
                ensure_ascii=False,
            ),
            "summary": emoji * 120,
            "valid_for": emoji * 120,
            "outline_json": json.dumps(outline, ensure_ascii=False),
            "head_rev_oid": "v1:" + "f" * 64,
            "tier": "all",
            "matched_terms": 2,
            "score": 97,
        }

        def _timeout(_signum, _frame):
            raise TimeoutError("卡片自截断循环未终止")

        previous = signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(5)
        try:
            card = topicdock._project_knowledge_match_card(row)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

        card_size = len(
            json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
        )
        self.assertLessEqual(card_size, 1450)
        baseline = json.dumps(
            {"knowledge": []}, ensure_ascii=False, indent=2
        ).encode("utf-8")
        one = json.dumps(
            {"knowledge": [card]}, ensure_ascii=False, indent=2
        ).encode("utf-8")
        self.assertLessEqual(len(one) - len(baseline), 1600)
        five = [card] * 5
        embedded = json.dumps(
            {"knowledge": five}, ensure_ascii=False, indent=2
        ).encode("utf-8")
        self.assertLessEqual(len(embedded) - len(baseline), 8000)

    # ---- review r1：过滤视图全局序号与数字选择器同空间 ----

    def test_k_list_filtered_view_uses_global_numbering(self):
        store = make_store()
        entries = (
            ("alpha-db", "database"),
            ("beta-ir", "search-ir"),
            ("gamma-db", "database"),
            ("delta-ir", "search-ir"),
            ("epsilon-db", "database"),
        )
        for slug, domain in entries:
            self._save_doc(store, slug, domain=domain)

        code, full = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, full)
        global_index = {
            item["k_slug"]: item["index"] for item in full["items"]
        }
        self.assertEqual(sorted(global_index.values()), [1, 2, 3, 4, 5])

        code, filtered = run_cli_json(
            ["k", "list", "--domain", "database",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, filtered)
        self.assertEqual(filtered["total"], 3)
        self.assertTrue(
            any(
                item["index"] != position
                for position, item in enumerate(filtered["items"], 1)
            ),
            "过滤视图未保留全局序号（疑似从 1 重新编号）",
        )
        for item in filtered["items"]:
            self.assertEqual(item["index"], global_index[item["k_slug"]])
            number = str(item["index"])

            code, viewed = run_cli_json(
                ["k", "view", number, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, viewed)
            self.assertEqual(viewed["k_slug"], item["k_slug"])

            code, outline = run_cli_json(
                ["k", "view", number, "--outline",
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, outline)
            self.assertTrue(
                all(
                    chapter["index"].startswith(f"{number}.")
                    for chapter in outline["outline"]
                )
            )

            code, used = run_cli_json(
                ["k", "use", number, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, used)
            self.assertEqual(used["k_slug"], item["k_slug"])

        first = filtered["items"][0]
        code, point = run_cli_json(
            ["k", "view", f"{first['index']}.1",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, point)
        self.assertEqual(point["k_slug"], first["k_slug"])
        self.assertEqual(point["section"]["sec_id"], "S1")

    # ---- review r1：未知 sec_id 失败关闭 ----

    def test_k_view_unknown_section_id_is_invalid(self):
        store, _saved = self._bound_store()
        code, data = run_cli_json(
            ["k", "view", "1", "--section", "S99",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

    def test_use_knowledge_unknown_section_id_is_invalid(self):
        store, _saved = self._bound_store()
        code, data = run_cli_json(
            ["use", "joint-topic", "--knowledge", "joint-knowledge:S99",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

    # ---- review r1：空库人类模式引导 ----

    def test_k_use_empty_store_human_shows_hint_without_actions(self):
        store = make_store()
        for argv in (["k", "use"], ["k", "list"]):
            code, out = run_cli([*argv, "--store-dir", str(store)])
            self.assertEqual(code, 0, (argv, out))
            self.assertIn("知识库为空", out)
            self.assertIn("td k save", out)
            self.assertNotIn("删 1", out)
            self.assertNotIn("操作:", out)

    # ---- review r1：untestedInterfaces a ----

    def test_k_match_domain_and_tier_direct(self):
        store = make_store()
        self._save_doc(store, "doc-a", domain="search-ir", aliases=["zzalpha"])
        self._save_doc(
            store, "doc-b", domain="search-ir", aliases=["zzalpha", "zzbeta"]
        )
        self._save_doc(store, "doc-c", domain="database", aliases=["zzalpha"])

        code, data = run_cli_json(
            ["k", "match", "--query", "zzalpha", "--domain", "database",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(len(data["knowledge"]), 1)
        card = data["knowledge"][0]
        self.assertEqual(card["k_slug"], "doc-c")
        self.assertEqual(card["domain"], "database")
        self.assertTrue(card["outline"])
        self.assertEqual(data["recall"]["total"], 3)

        code, layered = run_cli_json(
            ["k", "match", "--query", "zzalpha", "--query", "zzbeta",
             "--tier", "all", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, layered)
        self.assertEqual(
            [item["k_slug"] for item in layered["knowledge"]], ["doc-b"]
        )
        self.assertEqual(layered["recall"]["all_terms"], 1)
        self.assertEqual(layered["recall"]["partial"], 2)
        self.assertEqual(layered["recall"]["any_term"], 3)
        self.assertEqual(layered["recall"]["returned"], 1)
        self.assertIn("hint", layered)

        code, any_tier = run_cli_json(
            ["k", "match", "--query", "zzalpha", "--query", "zzbeta",
             "--tier", "any", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, any_tier)
        self.assertEqual(len(any_tier["knowledge"]), 3)

        with mock.patch.object(topicdock, "_K_FTS_AVAILABLE", False):
            code, _ = run_cli_json(
                ["k", "match", "--query", "zzalpha",
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 1)

    # ---- review r1：untestedInterfaces b ----

    def test_k_use_selector_returns_metadata_relations_and_active_topics(self):
        relation = {
            "type": "related",
            "target_slug": "other-doc",
            "target_uid": "1" * 32,
            "note": "关联说明",
        }
        store, saved = self._bound_store(relations=[relation])
        saved_oid = saved["knowledge"][0]["rev_oid"]

        code, data = run_cli_json(
            ["k", "use", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["k_slug"], "joint-knowledge")
        self.assertEqual(data["rev_seq"], 1)
        self.assertEqual(data["head_rev_oid"], saved_oid)
        self.assertRegex(data["base_sha"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            [entry["target_slug"] for entry in data["relations"]],
            ["other-doc"],
        )
        self.assertIn(
            "joint-topic",
            [entry["topic_id"] for entry in data["active_topics"]],
        )
        self.assertIn(EXAMPLE_BODY, data["text"])

        code, sliced = run_cli_json(
            ["k", "use", "1", "--section", "S2",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, sliced)
        self.assertIn(MECHANISM_BODY, sliced["text"])
        self.assertNotIn(EXAMPLE_BODY, sliced["text"])

    # ---- review r1：untestedInterfaces c ----

    def test_use_knowledge_outline_none_and_unbound_empty(self):
        store, _saved = self._bound_store()

        code, outline = run_cli_json(
            ["use", "joint-topic", "--knowledge", "outline",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, outline)
        self.assertEqual(len(outline["bound_knowledge"]), 1)
        self.assertTrue(outline["knowledge"][0]["outline"])
        self.assertNotIn("text", outline["knowledge"][0])

        code, none = run_cli_json(
            ["use", "joint-topic", "--knowledge", "none",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, none)
        self.assertNotIn("knowledge", none)
        self.assertEqual(len(none["bound_knowledge"]), 1)

        unbound = self.tmp_root / "unbound-store"
        code, _init = run_cli_json(
            ["init", "--scope", "local", "--path", str(unbound), "--json"]
        )
        self.assertEqual(code, 0)
        code, _saved_topic = run_save(
            unbound, _join_topic_payload(), self.tmp_root
        )
        self.assertEqual(code, 0)
        code, plain = run_cli_json(
            ["use", "joint-topic", "--store-dir", str(unbound), "--json"]
        )
        self.assertEqual(code, 0, plain)
        self.assertEqual(plain["bound_knowledge"], [])

    # ---- review r1：untestedInterfaces d ----

    def test_k_read_commands_zero_write_on_healthy_store(self):
        store, _saved = self._bound_store()
        root = Path(store)

        def snapshot_files():
            files = {}
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                if path.name.startswith("topicdock.db"):
                    continue  # sqlite 可写 WAL/journal；语义等价另用 dump_tables
                files[str(path.relative_to(root))] = path.read_bytes()
            return files

        def snapshot_tables():
            conn = topicdock.get_or_create_db(topicdock.StoreContext(root))
            try:
                return dump_tables(conn)
            finally:
                conn.close()

        before_files = snapshot_files()
        before_tables = snapshot_tables()
        commands = (
            ["k", "list"],
            ["k", "use", "1"],
            ["k", "view", "1"],
            ["k", "view", "1", "--outline"],
            ["k", "match", "--query", "BM25"],
        )
        for argv in commands:
            code, data = run_cli_json(
                [*argv, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, (argv, data))
        self.assertEqual(snapshot_files(), before_files)
        self.assertEqual(snapshot_tables(), before_tables)

    # ---- review r1-1：空库 / 筛选零命中 / 页码越界三态区分 ----

    def test_k_list_filter_zero_match_is_not_empty_library(self):
        store = make_store()
        self._save_doc(store, "only-doc", domain="database")

        for extra in (["--domain", "nope"], ["--filter", "zzz-no-hit"]):
            code, data = run_cli_json(
                ["k", "list", *extra, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, data)
            self.assertEqual(data["total"], 0)
            self.assertTrue(data["domains"])
            self.assertIn("hint", data)
            self.assertNotIn("知识库为空", data["hint"])

            code, out = run_cli(
                ["k", "list", *extra, "--store-dir", str(store)]
            )
            self.assertEqual(code, 0, out)
            self.assertIn("无匹配", out)
            self.assertIn("database", out)  # domains 速览保留
            self.assertNotIn("知识库为空", out)

    def test_k_list_page_out_of_range_hint_and_actions(self):
        store = make_store()
        self._save_doc(store, "page-a")

        code, data = run_cli_json(
            ["k", "list", "--page", "99", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertGreater(data["total"], 0)
        self.assertEqual(data["items"], [])
        self.assertIn("hint", data)
        self.assertIn("第 1 页", data["hint"])
        self.assertNotIn("知识库为空", data["hint"])

        code, out = run_cli(
            ["k", "list", "--page", "99", "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, out)
        self.assertIn("第 1 页", out)
        self.assertIn("操作:", out)
        self.assertIn("看 1", out)
        self.assertNotIn("知识库为空", out)

    # ---- M1：整篇连贯读侧渲染（k list 动作条 + k view 人类整篇渲染） ----

    def test_k_list_action_bar_focuses_whole_doc_reading(self):
        store = make_store()
        for index in range(4):
            self._save_doc(store, f"bar-{index}")

        code, out = run_cli(["k", "list", "--store-dir", str(store)])
        self.assertEqual(code, 0, out)
        self.assertIn(
            "操作: 看 1（阅读全文） / 聊 1（挂载深聊） / 下一页 / 只看 <领域> / 删 1",
            out,
        )
        self.assertNotIn("目录 1", out)
        self.assertNotIn("看 1.2", out)

    def test_k_view_human_renders_coherent_full_document(self):
        store = make_store()
        self._save_doc(store, "peer-knowledge")
        store, _saved = self._bound_store(
            relations=[{
                "type": "related",
                "target_slug": "peer-knowledge",
                "target_uid": _k_uid_for("peer-knowledge"),
                "note": "互补的召回直觉",
            }],
        )

        code, out = run_cli(["k", "view", "1", "--store-dir", str(store)])
        self.assertEqual(code, 0, out)
        self.assertNotIn("[S1]", out)
        self.assertNotIn("(role=", out)
        self.assertNotIn("k_uid:", out)
        self.assertNotIn("base_sha:", out)
        self.assertNotIn("head_rev_oid:", out)
        self.assertNotIn("rev_seq:", out)
        self.assertIn("# joint-knowledge 教程标题", out)
        self.assertIn("领域: search-ir", out)
        self.assertIn("概念标签: BM25 · FTS5", out)
        self.assertRegex(out, r"更新: \d{4}-\d{2}-\d{2}")
        self.assertIn("> 倒排索引负责圈候选，BM25 负责谁排第一。", out)
        self.assertIn("适用边界: SQLite FTS5 全文检索与关键词相关性排序。", out)
        self.assertIn("## 倒排索引与 FTS5 直觉", out)
        self.assertIn("核心要点: 书尾页码表一秒定位", out)
        self.assertIn(EXAMPLE_BODY, out)
        self.assertIn("## BM25 打分三大直觉与算例", out)
        self.assertIn("核心要点: 稀有词加分、重复封顶、长文打折", out)
        self.assertIn(MECHANISM_BODY, out)
        self.assertIn("例：短文 A vs 长水文 B 对账", out)
        self.assertIn("场景: 短文 A 含稀罕词 2 次；长水文 B 含常见词 10 次。", out)
        self.assertIn("结论: 稀罕词基础分更高且重复被 k1 封顶，短文 A 稳居第一。", out)
        self.assertIn("关联知识:", out)
        self.assertIn(
            "- peer-knowledge（peer-knowledge 教程标题）: 互补的召回直觉", out
        )
        self.assertIn("绑定主题:", out)
        self.assertIn("- joint-topic（joint-topic 主题标题）", out)

    def test_k_view_human_folds_overlong_lines_and_json_stays_intact(self):
        store = make_store()
        long_body = "长" * 2000
        self._save_doc(
            store, "fold-doc",
            sections=[_k_section_payload(sec_id="S1", body=long_body)],
        )

        code, out = run_cli(["k", "view", "1", "--store-dir", str(store)])
        self.assertEqual(code, 0, out)
        physical = out.splitlines()
        self.assertTrue(physical)
        for line in physical:
            self.assertLessEqual(len(line.encode("utf-8")), 1500, line[:40])
        self.assertTrue(any(line.startswith("↪ ") for line in physical))
        code, data = run_cli_json(
            ["k", "view", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertIn(long_body, data["text"])  # --json 不折叠

    def test_k_json_payloads_key_sets_and_no_internal_leak(self):
        store, _saved = self._bound_store()
        base_keys = {
            "status", "k_uid", "k_slug", "rev_seq", "title", "domain",
            "aliases", "summary", "valid_for", "head_rev_oid", "base_sha",
            "updated_at", "text", "relations", "active_topics",
        }

        code, data = run_cli_json(
            ["k", "view", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(set(data), base_keys)

        code, sliced = run_cli_json(
            ["k", "view", "1.2", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, sliced)
        self.assertEqual(set(sliced) - {"section"}, base_keys)
        self.assertIn("section", sliced)

        code, used = run_cli_json(
            ["k", "use", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, used)
        self.assertEqual(set(used), base_keys)

        code, inline_full = run_cli_json(
            ["use", "joint-topic", "--knowledge", "full",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, inline_full)
        code, inline_pick = run_cli_json(
            ["use", "joint-topic", "--knowledge", "joint-knowledge:S2",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, inline_pick)
        self.assertIn("section", inline_pick["knowledge"][0])
        code, viewed = run_cli_json(
            ["view", "joint-topic", "--knowledge",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, viewed)
        for payload in (inline_full, inline_pick, viewed):
            for entry in payload["knowledge"]:
                for key in entry:
                    self.assertFalse(str(key).startswith("_"), key)

    def test_knowledge_inline_human_has_no_internal_key_noise(self):
        store, _saved = self._bound_store()

        code, out = run_cli(
            ["use", "joint-topic", "--knowledge", "full",
             "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, out)
        self.assertNotIn("_sections", out)
        for line in out.splitlines():
            self.assertFalse(line.lstrip().startswith("_"), line)
        code, viewed = run_cli(
            ["view", "joint-topic", "--knowledge",
             "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, viewed)
        self.assertNotIn("_sections", viewed)

    def test_k_view_section_slice_flows_through_coherent_renderer(self):
        store = make_store()
        self._save_doc(store, "slice-doc")

        code, out = run_cli(
            ["k", "view", "1", "--section", "S2", "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, out)
        self.assertIn("## BM25 打分三大直觉与算例", out)
        self.assertNotIn("## 倒排索引与 FTS5 直觉", out)
        self.assertIn("例：短文 A vs 长水文 B 对账", out)

        code, data = run_cli_json(
            ["k", "view", "1", "--outline", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(
            [entry["index"] for entry in data["outline"]], ["1.1", "1.2"]
        )

    def test_k_view_empty_aliases_meta_line_has_no_concept_segment(self):
        store = make_store()
        self._save_doc(store, "no-alias-doc", aliases=[])

        code, out = run_cli(["k", "view", "1", "--store-dir", str(store)])
        self.assertEqual(code, 0, out)
        self.assertIn("# no-alias-doc 教程标题", out)
        self.assertIn("领域: search-ir", out)
        self.assertRegex(out, r"更新: \d{4}-\d{2}-\d{2}")
        self.assertNotIn("概念标签:", out)
        self.assertNotIn("  ", out)

    def test_k_view_index_sec_human_slice_is_coherent_without_machine_noise(self):
        store, _saved = self._bound_store()

        code, out = run_cli(["k", "view", "1.2", "--store-dir", str(store)])
        self.assertEqual(code, 0, out)
        self.assertIn("# joint-knowledge 教程标题", out)
        self.assertIn("领域: search-ir", out)
        self.assertIn("## BM25 打分三大直觉与算例", out)
        self.assertIn(MECHANISM_BODY, out)
        self.assertIn("例：短文 A vs 长水文 B 对账", out)
        self.assertNotIn("## 倒排索引与 FTS5 直觉", out)
        self.assertNotIn(EXAMPLE_BODY, out)
        self.assertNotIn("[S2]", out)
        self.assertNotIn("(role=", out)
        self.assertNotIn("k_uid:", out)
        self.assertNotIn("base_sha:", out)

    def test_k_use_text_has_no_role_tag(self):
        store, _saved = self._bound_store()
        code, data = run_cli_json(
            ["k", "use", "1", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertNotIn("(role=", data["text"])


# ---------- M6：td k delete / td k merge / tombstone（Delete-Wins、封板、N4/N8a） ----------


class TestKnowledgeDeleteMergeAndTombstones(TopicDockTestCase):
    """M6：对称知识删除/合并、Delete-Wins 墓碑、封板拦截与 recover_uid 复活。"""

    def _save_doc(self, store, slug="alpha-knowledge", **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _k_delete(self, store, expr, *flags):
        return run_cli_json(
            ["k", "delete", expr, "--store-dir", str(store), "--json", *flags]
        )

    def _k_merge(self, store, src, dst):
        return run_cli_json(
            ["k", "merge", src, dst, "--store-dir", str(store), "--json"]
        )

    def _export(self, store, out, fmt="bagit", *extra):
        return run_cli_json(
            ["export", "--out", str(out), "--format", fmt,
             "--store-dir", str(store), "--json", *extra]
        )

    def _import(self, store, src, *extra):
        return run_cli_json(
            ["import", "--from", str(src),
             "--store-dir", str(store), "--json", *extra]
        )

    def _ledger(self, store):
        path = Path(store) / "tombstones" / "index.json"
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))["tombstones"]

    def test_k_delete_preview_expression_and_yes_explicit(self):
        store = make_store()
        # 秒粒度平局夹具：两笔保存固定同一 _utc_now，序号表达式 "1" 由
        # k_slug ASC 决定性命中 alpha-knowledge（跨秒边界时会命中 beta）。
        with mock.patch.object(
            topicdock, "_utc_now", lambda: "2026-12-04T08:00:00Z"
        ):
            self._save_doc(store, "alpha-knowledge")
            self._save_doc(store, "beta-knowledge")

        code, data = self._k_delete(store, "1", "--dry-run")
        self.assertEqual(code, 0, data)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["count"], 1)
        item = data["items"][0]
        self.assertEqual(item["k_slug"], "alpha-knowledge")
        self.assertEqual(item["referenced_by_topics"], [])
        self.assertEqual(item["referenced_by_knowledge"], [])
        self.assertIn("exclusive_revs", item)
        self.assertFalse(item["exported"])

        # --yes only accepts explicit k_slug lists, never index expressions
        code, data = self._k_delete(store, "keep 1", "--yes")
        self.assertEqual(code, 7)
        self.assertEqual(data["status"], "INVALID_INPUT")

        code, data = self._k_delete(store, "alpha-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["deleted"], ["alpha-knowledge"])
        self.assertFalse(
            (Path(store) / "knowledge" / "alpha-knowledge.md").exists()
        )
        code, listing = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["k_slug"], "beta-knowledge")

    def test_unexported_delete_writes_zero_tombstone_and_undo_restores(self):
        store = make_store()
        self._save_doc(store, "alpha-knowledge")
        code, data = self._k_delete(store, "alpha-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["tombstones_written"], [])
        self.assertFalse(
            (Path(store) / "tombstones" / "index.json").exists()
        )

        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        self.assertTrue(
            (Path(store) / "knowledge" / "alpha-knowledge.md").is_file()
        )
        code, listing = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(listing["total"], 1)

    def test_unexported_delete_crash_completed_by_heal(self):
        store = make_store()
        self._save_doc(store, "crash-knowledge")
        knowledge_dir = Path(store) / "knowledge"
        real_unlink = Path.unlink

        def keep_knowledge(path, *args, **kwargs):
            if path.parent == knowledge_dir:
                return None
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", keep_knowledge):
            code, data = self._k_delete(store, "crash-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        md_path = knowledge_dir / "crash-knowledge.md"
        self.assertTrue(md_path.is_file())

        code, _report = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(md_path.exists())
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_slug='crash-knowledge'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_exported_delete_writes_tombstone_and_unsealed_undo(self):
        store = make_store()
        saved = self._save_doc(store, "alpha-knowledge")
        first_pkg = self.tmp_root / "alpha-pkg"
        code, _ = self._export(store, first_pkg, "bagit")
        self.assertEqual(code, 0)

        code, data = self._k_delete(store, "alpha-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["tombstones_written"], ["alpha-knowledge"])
        ledger = self._ledger(store)
        entry = ledger[saved["k_uid"]]
        self.assertEqual(entry["kind"], "knowledge")
        self.assertEqual(entry["max_rev_seq"], 1)
        self.assertEqual(entry["last_rev_oid"], saved["head_rev_oid"])
        self.assertIn(saved["head_rev_oid"], entry["covered_oids"])

        # undo is allowed because the tombstone itself has not been sealed yet
        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        self.assertTrue(
            (Path(store) / "knowledge" / "alpha-knowledge.md").is_file()
        )
        ledger = self._ledger(store)
        self.assertNotIn(saved["k_uid"], ledger)

    def test_bagit_sealed_tombstone_blocks_undo_exit7(self):
        store = make_store()
        self._save_doc(store, "alpha-knowledge")
        first_pkg = self.tmp_root / "seal-first"
        code, _ = self._export(store, first_pkg, "bagit")
        self.assertEqual(code, 0)
        code, data = self._k_delete(store, "alpha-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        # re-export: the tombstone string is now sealed into .topicdock-published.json
        second_pkg = self.tmp_root / "seal-second"
        code, _ = self._export(store, second_pkg, "bagit")
        self.assertEqual(code, 0)

        for flags in ([], ["--force"]):
            code, blocked = run_cli_json(
                ["undo", *flags, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 7, blocked)
            self.assertEqual(blocked["status"], "INVALID_INPUT")
            self.assertIn("UNDO_BLOCKED", json.dumps(blocked, ensure_ascii=False))

    def test_more_than_thirty_edits_old_import_blocked_and_recover(self):
        store = make_store()
        saved = self._save_doc(store, "deep-knowledge")
        old_pkg = self.tmp_root / "deep-old"
        code, _ = self._export(store, old_pkg, "bagit")  # seals rev1
        self.assertEqual(code, 0)

        md_path = Path(store) / "knowledge" / "deep-knowledge.md"
        conn = topicdock.get_or_create_db(topicdock.StoreContext(Path(store)))
        try:
            doc = topicdock.parse_knowledge_md(md_path.read_text(encoding="utf-8"))
            for index in range(31):
                doc = copy.deepcopy(doc)
                doc.summary = f"第 {index + 1} 次深改摘要"
                doc.rev_seq = int(doc.rev_seq) + 1
                doc.parent_oids = [doc.head_rev_oid]
                doc.ancestor_oids = (doc.ancestor_oids + [doc.head_rev_oid])[-16:]
                doc.head_rev_oid = topicdock.compute_krev_oid(doc)
                text = topicdock.render_knowledge_md(doc)
                topicdock.atomic_write_text(md_path, text)
                stat = md_path.stat()
                topicdock.upsert_knowledge_doc(
                    conn, doc, topicdock.sha256_text(text),
                    stat.st_mtime_ns, stat.st_size,
                )
                conn.commit()
        finally:
            conn.close()

        current_pkg = self.tmp_root / "deep-current"
        code, _ = self._export(store, current_pkg, "bagit")  # seals rev32
        self.assertEqual(code, 0)
        code, data = self._k_delete(store, "deep-knowledge", "--yes")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["tombstones_written"], ["deep-knowledge"])
        entry = self._ledger(store)[saved["k_uid"]]
        self.assertEqual(entry["max_rev_seq"], 32)
        # rev1 head is no longer inside the 16-deep covered set -> low-gen branch
        self.assertNotIn(saved["head_rev_oid"], entry["covered_oids"])

        code, data = self._import(store, old_pkg)
        self.assertEqual(code, 0, data)
        self.assertIn("deep-knowledge", data["blocked_by_tombstone"])
        quarantined = list(
            (Path(store) / "knowledge").glob(
                f"deep-knowledge-{saved['k_uid'][:8]}*.md.corrupt"
            )
        )
        self.assertTrue(quarantined)

        recover = _k_save_payload(
            slug="deep-knowledge", uid=saved["k_uid"],
            recover_uid=saved["k_uid"], summary="复活摘要",
        )
        code, revived = _run_k_save(store, recover, self.tmp_root)
        self.assertEqual(code, 0, revived)
        self.assertEqual(revived["rev_seq"], 33)
        self.assertFalse(
            list((Path(store) / "knowledge").glob("deep-knowledge-*.md.corrupt"))
        )
        ledger, is_corrupt = topicdock.read_tombstones_ledger(
            topicdock.StoreContext(Path(store))
        )
        self.assertFalse(is_corrupt)
        self.assertNotIn(saved["k_uid"], ledger)

    def test_tombstone_ledger_corrupt_write_side_fail_closed(self):
        store = make_store()
        build_rich_store(store)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self._save_doc(store, "corrupt-a")
        self._save_doc(store, "corrupt-b")
        pkg = self.tmp_root / "corrupt-pkg"
        code, _ = self._export(store, pkg, "bagit")
        self.assertEqual(code, 0)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.write_text("{broken", encoding="utf-8")

        code, data = self._k_delete(store, "corrupt-a", "--yes")
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

        code, data = run_cli_json(
            ["delete", "alpha", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

        code, data = self._k_merge(store, "corrupt-a", "corrupt-b")
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

        code, data = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

        code, data = self._import(store, pkg)
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")

        # normal heal freezes an unregistered file (no mis-adoption while corrupt)
        loose = _doc_with_identity("f" * 32, "loose-corrupt")
        loose_path = _write_knowledge_doc(store, loose)
        code, _ = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertTrue(loose_path.is_file())
        conn = _connect(store)
        try:
            frozen = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (loose.k_uid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(frozen, 0)

        # cold rebuild adopts the surviving legal docs and reports invalid
        code, report = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, report)
        statuses = [
            check["status"] for check in report["checks"]
            if check["name"] == "tombstones_ledger"
        ]
        self.assertEqual(statuses, ["invalid"])
        conn = _connect(store)
        try:
            count = conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 3)

    def test_k_merge_absorbs_and_marks_exported_src(self):
        store = make_store()
        src = self._save_doc(store, "merge-src")
        dst = self._save_doc(store, "merge-dst")
        pkg = self.tmp_root / "merge-pkg"
        code, _ = self._export(store, pkg, "bagit")
        self.assertEqual(code, 0)

        code, data = self._k_merge(store, "merge-src", "merge-dst")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["src"], "merge-src")
        self.assertEqual(data["dst"], "merge-dst")
        self.assertEqual(data["rev_seq"], 2)
        self.assertIn(src["k_uid"], data["absorbed_uids"])
        self.assertIn("merge-src", data["tombstones_written"])

        self.assertFalse(
            (Path(store) / "knowledge" / "merge-src.md").exists()
        )
        dst_doc = topicdock.parse_knowledge_md(
            (Path(store) / "knowledge" / "merge-dst.md").read_text(encoding="utf-8")
        )
        self.assertEqual(dst_doc.rev_seq, 2)
        self.assertIn(src["k_uid"], dst_doc.absorbed_uids)
        entry = self._ledger(store)[src["k_uid"]]
        self.assertEqual(entry["merged_into_uid"], dst["k_uid"])

        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        self.assertTrue(
            (Path(store) / "knowledge" / "merge-src.md").is_file()
        )
        restored = topicdock.parse_knowledge_md(
            (Path(store) / "knowledge" / "merge-dst.md").read_text(encoding="utf-8")
        )
        self.assertEqual(restored.rev_seq, 1)

    def test_topic_delete_writes_tombstone_when_exported(self):
        store = make_store()
        build_rich_store(store)
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        pkg = self.tmp_root / "topic-pkg"
        code, _ = self._export(store, pkg, "bagit")
        self.assertEqual(code, 0)

        code, data = run_cli_json(
            ["delete", "alpha", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["deleted"], ["alpha"])
        ledger = self._ledger(store)
        self.assertIn("alpha", ledger)
        entry = ledger["alpha"]
        self.assertEqual(entry["kind"], "topic")
        self.assertEqual(entry["max_rev_seq"], 0)
        self.assertTrue(entry["covered_oids"])
        self.assertFalse((Path(store) / "topics" / "alpha.md").exists())

        # the tombstone is not sealed yet, so undo can restore the topic
        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        self.assertTrue((Path(store) / "topics" / "alpha.md").is_file())
        self.assertNotIn("alpha", self._ledger(store))


# ---------- M6 review r1：单元级合流/墓碑语义（M6-01/02/03/04、N5 并集与 ancestry 上限） ----------


def _m_oid(tag: str) -> str:
    return "v1:" + hashlib.sha256(str(tag).encode("utf-8")).hexdigest()


def _m_section(sec_id, *, title="sec", role="mental_model", insight="insight",
               body="body", examples=None):
    return topicdock.KnowledgeSection(
        sec_id=sec_id, title=title, role=role, insight=insight, body=body,
        examples=list(examples or []),
    )


def _m_doc(*, rev_seq, sections, sec_last_rev, ancestor_oids, head_rev_oid,
           updated_at="2026-01-01T00:00:00Z", title="doc-title", aliases=None,
           relations=None, origin_topics=None, absorbed_uids=None,
           k_uid=K_UID, k_slug="merge-knowledge"):
    return topicdock.KnowledgeDoc(
        k_uid=k_uid, k_slug=k_slug, rev_seq=rev_seq, title=title,
        domain="search-ir", aliases=list(aliases or ["BM25"]),
        summary="合并测试摘要", valid_for="合并测试边界",
        head_rev_oid=head_rev_oid,
        parent_oids=list(ancestor_oids[-1:]) if ancestor_oids else [],
        ancestor_oids=list(ancestor_oids),
        absorbed_uids=list(absorbed_uids or []),
        sec_last_rev={key: dict(value) for key, value in sec_last_rev.items()},
        updated_at=updated_at, last_actor="tester", last_model="m",
        relations=list(relations or []), origin_topics=list(origin_topics or []),
        sections=sections,
    )


class TestM6ReviewMergeSemantics(TopicDockTestCase):
    """M6-01/02/03/04 与 N5 并集/ancestry 上限的纯逻辑回归。"""

    def test_m6_01_delete_vs_unmodified_adopts_deletion(self):
        base = _m_oid("base")
        loc = _m_doc(
            rev_seq=2, sections=[_m_section("S2")],
            sec_last_rev={"S2": {"rev_oid": base, "rev_seq": 1}},
            ancestor_oids=[base], head_rev_oid=_m_oid("loc"),
        )
        inc = _m_doc(
            rev_seq=1, sections=[_m_section("S1"), _m_section("S2")],
            sec_last_rev={
                "S1": {"rev_oid": base, "rev_seq": 1},
                "S2": {"rev_oid": base, "rev_seq": 1},
            },
            ancestor_oids=[], head_rev_oid=base,
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        ids = [section.sec_id for section in merged.sections]
        self.assertNotIn("S1", ids)
        self.assertIn("S2", ids)

    def test_m6_01_delete_vs_edit_keeps_section_with_review_note(self):
        base = _m_oid("base")
        loc = _m_doc(
            rev_seq=2, sections=[_m_section("S2")],
            sec_last_rev={"S2": {"rev_oid": base, "rev_seq": 1}},
            ancestor_oids=[base], head_rev_oid=_m_oid("loc"),
        )
        edit = _m_oid("edit")
        inc = _m_doc(
            rev_seq=2,
            sections=[_m_section("S1", body="edited-body"), _m_section("S2")],
            sec_last_rev={
                "S1": {"rev_oid": edit, "rev_seq": 2},
                "S2": {"rev_oid": base, "rev_seq": 1},
            },
            ancestor_oids=[base], head_rev_oid=edit,
            updated_at="2026-01-02T00:00:00Z",
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        s1 = next(section for section in merged.sections if section.sec_id == "S1")
        self.assertIn("--- [并发修订待合流] ---", s1.body)
        self.assertIn("edited-body", s1.body)

    def test_m6_01_single_side_addition_kept_without_conflict_note(self):
        base = _m_oid("base")
        loc = _m_doc(
            rev_seq=2,
            sections=[_m_section("S1"), _m_section("S2"), _m_section("S3", body="added")],
            sec_last_rev={
                "S1": {"rev_oid": base, "rev_seq": 1},
                "S2": {"rev_oid": base, "rev_seq": 1},
                "S3": {"rev_oid": _m_oid("loc"), "rev_seq": 2},
            },
            ancestor_oids=[base], head_rev_oid=_m_oid("loc"),
        )
        inc = _m_doc(
            rev_seq=1, sections=[_m_section("S1"), _m_section("S2")],
            sec_last_rev={
                "S1": {"rev_oid": base, "rev_seq": 1},
                "S2": {"rev_oid": base, "rev_seq": 1},
            },
            ancestor_oids=[], head_rev_oid=base,
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        s3 = next(section for section in merged.sections if section.sec_id == "S3")
        self.assertEqual(s3.body, "added")
        self.assertNotIn("--- [并发修订待合流] ---", s3.body)

    def test_m6_02_n5a_section_winner_uses_section_rev_key(self):
        base = _m_oid("base")
        loc = _m_doc(
            rev_seq=5, title="LOC-DOC", updated_at="2026-01-01T00:00:00Z",
            head_rev_oid=_m_oid("loc5"),
            sections=[
                _m_section("S1", title="LOC-SECTION", insight="loc-insight",
                           body="loc-body"),
                _m_section("S2"),
            ],
            sec_last_rev={
                "S1": {"rev_oid": _m_oid("locsec3"), "rev_seq": 3},
                "S2": {"rev_oid": base, "rev_seq": 1},
            },
            ancestor_oids=[base],
        )
        inc = _m_doc(
            rev_seq=4, title="INC-DOC", updated_at="2026-01-02T00:00:00Z",
            head_rev_oid=_m_oid("inc4"),
            sections=[
                _m_section("S1", title="INC-SECTION", insight="inc-insight",
                           body="inc-body"),
                _m_section("S2"),
            ],
            sec_last_rev={
                "S1": {"rev_oid": _m_oid("incsec4"), "rev_seq": 4},
                "S2": {"rev_oid": base, "rev_seq": 1},
            },
            ancestor_oids=[base],
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        s1 = next(section for section in merged.sections if section.sec_id == "S1")
        # section-level winner is inc (sec rev 4 > loc sec rev 3) even though the
        # document-level winner is loc (doc rev 5 > inc doc rev 4)
        self.assertEqual(s1.title, "INC-SECTION")
        self.assertEqual(s1.insight, "inc-insight")
        self.assertIn("inc-body", s1.body)
        self.assertIn("loc-body", s1.body)
        self.assertEqual(merged.title, "LOC-DOC")

    def test_m6_03_fold_marks_eighth_section_and_preserves_on_remerge(self):
        base = _m_oid("base")
        loc_sections = [
            _m_section(f"S{i}", title=f"S{i}-loc", body=f"body-{i}")
            for i in range(1, 9)
        ]
        loc_sections[2] = _m_section("S3", title="S3-loc", body="body-3-edited")
        loc = _m_doc(
            rev_seq=2, head_rev_oid=_m_oid("loc2"),
            updated_at="2026-01-02T00:00:00Z", sections=loc_sections,
            sec_last_rev={
                **{
                    f"S{i}": {"rev_oid": base, "rev_seq": 1}
                    for i in range(1, 9)
                },
                "S3": {"rev_oid": _m_oid("loc2"), "rev_seq": 2},
            },
            ancestor_oids=[base],
        )
        inc_sections = (
            [_m_section("S1"), _m_section("S2")]
            + [_m_section(f"S{i}") for i in range(4, 9)]
            + [
                _m_section(
                    "S9", title="S9-overflow", body="overflow-body",
                    examples=[{
                        "title": "ex-title", "scenario": "ex-scenario",
                        "takeaway": "ex-takeaway",
                    }],
                )
            ]
        )
        inc = _m_doc(
            rev_seq=2, head_rev_oid=_m_oid("inc2"),
            updated_at="2026-01-01T00:00:00Z", sections=inc_sections,
            sec_last_rev={
                **{
                    f"S{i}": {"rev_oid": base, "rev_seq": 1}
                    for i in range(1, 9) if i != 3
                },
                "S9": {"rev_oid": _m_oid("inc2"), "rev_seq": 2},
            },
            ancestor_oids=[base],
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        self.assertEqual(len(merged.sections), 8)
        s8 = next(section for section in merged.sections if section.sec_id == "S8")
        self.assertIn("S9-overflow", s8.body)
        self.assertIn("典型例证 (并入):", s8.body)
        self.assertEqual(s8.examples, [])
        # the fold must mark S8 as merged so ancestry cannot clobber it later
        self.assertEqual(
            merged.sec_last_rev["S8"]["rev_oid"], merged.head_rev_oid
        )
        self.assertEqual(merged.sec_last_rev["S8"]["rev_seq"], merged.rev_seq)

        third = _m_doc(
            rev_seq=2, head_rev_oid=_m_oid("third2"),
            updated_at="2026-01-03T00:00:00Z",
            sections=[
                _m_section(f"S{i}", title=f"S{i}-third")
                for i in range(1, 9)
            ],
            sec_last_rev={
                **{
                    f"S{i}": {"rev_oid": base, "rev_seq": 1}
                    for i in range(1, 9)
                },
                "S8": {"rev_oid": _m_oid("third2"), "rev_seq": 2},
            },
            ancestor_oids=[base],
        )
        merged2, _text2 = topicdock._merge_imported_doc(merged, third)
        s8_2 = next(
            section for section in merged2.sections if section.sec_id == "S8"
        )
        self.assertIn("S9-overflow", s8_2.body)

    def test_m6_04_tombstone_merge_is_commutative(self):
        base = {
            "kind": "knowledge", "slug": "t", "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 5, "last_rev_oid": _m_oid("a"),
            "covered_oids": ["x"], "absorbed_uids": ["u1"],
            "merged_into_uid": "",
        }
        newer = {
            "kind": "knowledge", "slug": "t", "deleted_at": "2026-01-02T00:00:00Z",
            "max_rev_seq": 5, "last_rev_oid": _m_oid("b"),
            "covered_oids": ["y"], "absorbed_uids": ["u2"],
            "merged_into_uid": "",
        }
        forward = topicdock._merge_tombstone_entry(base, newer)
        backward = topicdock._merge_tombstone_entry(newer, base)
        self.assertEqual(forward, backward)
        self.assertEqual(forward["deleted_at"], "2026-01-02T00:00:00Z")
        self.assertEqual(forward["last_rev_oid"], newer["last_rev_oid"])
        self.assertEqual(set(forward["covered_oids"]), {"x", "y"})
        self.assertEqual(set(forward["absorbed_uids"]), {"u1", "u2"})

        tie_a = dict(base, deleted_at="2026-01-03T00:00:00Z",
                     last_rev_oid=_m_oid("aaa"))
        tie_b = dict(base, deleted_at="2026-01-03T00:00:00Z",
                     last_rev_oid=_m_oid("zzz"))
        fwd = topicdock._merge_tombstone_entry(tie_a, tie_b)
        bwd = topicdock._merge_tombstone_entry(tie_b, tie_a)
        self.assertEqual(fwd, bwd)
        self.assertEqual(
            fwd["last_rev_oid"], max(_m_oid("aaa"), _m_oid("zzz"))
        )

    def test_m6_i_n5_union_and_ancestor_cap(self):
        rel_u1 = _k_uid_for("rel-u1")
        rel_u2 = _k_uid_for("rel-u2")
        origin_u1 = _k_uid_for("origin-u1")
        origin_u2 = _k_uid_for("origin-u2")
        loc = _m_doc(
            rev_seq=3, head_rev_oid=_m_oid("loc3"),
            sections=[_m_section("S1", body="loc")],
            sec_last_rev={"S1": {"rev_oid": _m_oid("s1loc"), "rev_seq": 3}},
            ancestor_oids=[_m_oid(f"la{i}") for i in range(20)],
            aliases=["A1", "A2"],
            relations=[{
                "type": "requires", "target_uid": rel_u1,
                "target_slug": "t1", "note": "n1",
            }],
            origin_topics=[{
                "topic_id": "t1", "topic_uid": origin_u1, "summary": "s1",
            }],
            absorbed_uids=["abs1"],
        )
        inc = _m_doc(
            rev_seq=3, head_rev_oid=_m_oid("inc3"),
            updated_at="2026-01-02T00:00:00Z",
            sections=[_m_section("S1", body="inc")],
            sec_last_rev={"S1": {"rev_oid": _m_oid("s1inc"), "rev_seq": 3}},
            ancestor_oids=[_m_oid(f"ia{i}") for i in range(20)],
            aliases=["A2", "A3"],
            relations=[{
                "type": "contrasts", "target_uid": rel_u2,
                "target_slug": "t2", "note": "n2",
            }],
            origin_topics=[{
                "topic_id": "t2", "topic_uid": origin_u2, "summary": "s2",
            }],
            absorbed_uids=["abs2"],
        )
        merged, _text = topicdock._merge_imported_doc(loc, inc)
        self.assertLessEqual(len(merged.ancestor_oids), 16)
        self.assertEqual(
            merged.ancestor_oids[:2],
            [loc.head_rev_oid, inc.head_rev_oid],
        )
        self.assertEqual(set(merged.aliases), {"A1", "A2", "A3"})
        self.assertEqual(
            {(rel["type"], rel["target_uid"]) for rel in merged.relations},
            {("requires", rel_u1), ("contrasts", rel_u2)},
        )
        self.assertEqual(
            {origin["topic_uid"] for origin in merged.origin_topics},
            {origin_u1, origin_u2},
        )
        self.assertEqual(set(merged.absorbed_uids), {"abs1", "abs2"})


# ---------- M6 review r1：导入/导出/隔离/崩溃一致性端到端（M6-05..M6-10、M4 债务） ----------


class TestM6ReviewIntegration(TopicDockTestCase):
    """M6-05..M6-10 端到端回归与 M4 同代 .corrupt 恢复债务。"""

    def _peer(self, name):
        path = self.tmp_root / f"m6-peer-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save(self, store, slug, **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out, fmt="bagit", *extra):
        return run_cli_json(
            ["export", "--out", str(out), "--format", fmt,
             "--store-dir", str(store), "--json", *extra]
        )

    def _import(self, store, src, *extra):
        return run_cli_json(
            ["import", "--from", str(src),
             "--store-dir", str(store), "--json", *extra]
        )

    def _k_delete(self, store, expr, *flags):
        return run_cli_json(
            ["k", "delete", expr, "--store-dir", str(store), "--json", *flags]
        )

    def _k_merge(self, store, src, dst):
        return run_cli_json(
            ["k", "merge", src, dst, "--store-dir", str(store), "--json"]
        )

    def _resign(self, base_dir, rel_path):
        base_dir = Path(base_dir)
        manifest = base_dir / "manifest-sha256.txt"
        digest = hashlib.sha256((base_dir / rel_path).read_bytes()).hexdigest()
        lines = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            _old_digest, path = line.split(None, 1)
            if path.strip() == rel_path:
                lines.append(f"{digest}  {rel_path}")
            else:
                lines.append(line)
        manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- M6-05：导入台账严格校验 ----

    def test_m6_05_import_ledger_rejects_non_dict_entry_and_bool_version(self):
        source = self._peer("ledger-src")
        self._save(source, "ledger-knowledge")
        out = self.tmp_root / "m6-05"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        ledger_path = out / "data" / "tombstones" / "index.json"

        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        data["tombstones"] = {"deadbeef" * 4: "not-a-dict"}
        ledger_path.write_text(json.dumps(data), encoding="utf-8")
        self._resign(out, "data/tombstones/index.json")
        target = self._peer("ledger-dst1")
        code, result = self._import(target, out)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

        data["tombstones"] = {}
        data["v"] = True
        ledger_path.write_text(json.dumps(data), encoding="utf-8")
        self._resign(out, "data/tombstones/index.json")
        target2 = self._peer("ledger-dst2")
        code, result = self._import(target2, out)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

    # ---- M6-06：manifest / BagIt ----

    def test_m6_06a_import_rejects_unlisted_payload(self):
        source = self._peer("extra-src")
        self._save(source, "listed-knowledge")
        out = self.tmp_root / "m6-06a"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        evil = _example_doc()
        evil.k_slug = "evil-knowledge"
        evil.k_uid = _k_uid_for("evil-knowledge")
        evil.head_rev_oid = topicdock.compute_krev_oid(evil)
        (out / "data" / "knowledge" / "evil-knowledge.md").write_text(
            topicdock.render_knowledge_md(evil), encoding="utf-8"
        )
        target = self._peer("extra-dst")
        code, result = self._import(target, out)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

    def test_m6_06b_manifest_accepts_single_space_and_tab(self):
        source = self._peer("ws-src")
        self._save(source, "ws-knowledge")
        out = self.tmp_root / "m6-06b"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        manifest = out / "manifest-sha256.txt"
        lines = [line for line in manifest.read_text().splitlines() if line.strip()]
        rebuilt = []
        for index, line in enumerate(lines):
            digest, path = line.split(None, 1)
            separator = " " if index % 2 == 0 else "\t"
            rebuilt.append(f"{digest}{separator}{path}")
        manifest.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")
        target = self._peer("ws-dst")
        code, result = self._import(target, out)
        self.assertEqual(code, 0, result)

    def test_m6_06c_bagging_date_is_date_only(self):
        source = self._peer("date-src")
        self._save(source, "date-knowledge")
        out = self.tmp_root / "m6-06c"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        info = (out / "bag-info.txt").read_text(encoding="utf-8")
        matched = re.search(r"^Bagging-Date: (\S+)$", info, re.MULTILINE)
        self.assertIsNotNone(matched)
        self.assertRegex(matched.group(1), r"^\d{4}-\d{2}-\d{2}$")

    def test_m6_06d_export_requires_empty_out_dir(self):
        source = self._peer("out-src")
        self._save(source, "out-knowledge")
        out = self.tmp_root / "m6-06d"
        out.mkdir()
        (out / "stale.txt").write_text("stale", encoding="utf-8")
        code, result = self._export(source, out)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

    def test_m6_06_tampered_payload_fails_manifest(self):
        source = self._peer("tamper-src")
        self._save(source, "tamper-knowledge")
        out = self.tmp_root / "m6-06-tamper"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        ledger_path = out / "data" / "tombstones" / "index.json"
        ledger_path.write_text("{tampered", encoding="utf-8")
        target = self._peer("tamper-dst")
        code, result = self._import(target, out)
        self.assertEqual(code, 7, result)

    # ---- M6-07：隔离安全与失败关闭 ----

    def test_m6_07_local_nonsamehead_quarantine_reported_blocked(self):
        source = self._peer("q-src")
        target = self._peer("q-dst")
        first = self._save(source, "quarantine-knowledge")
        first_pkg = self.tmp_root / "m6-07-first"
        code, _ = self._export(source, first_pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, first_pkg)
        self.assertEqual(code, 0)

        rev = _k_revision_payload(
            "quarantine-knowledge", first["k_uid"], first["head_rev_oid"],
            first["base_sha"], patch_meta={"summary": "rev2 摘要"},
        )
        code, second = _run_k_save(source, rev, self.tmp_root)
        self.assertEqual(code, 0, second)
        code, _ = self._export(source, self.tmp_root / "m6-07-seal")
        self.assertEqual(code, 0)
        code, _ = self._k_delete(source, "quarantine-knowledge", "--yes")
        self.assertEqual(code, 0)
        tomb_pkg = self.tmp_root / "m6-07-tomb"
        code, _ = self._export(source, tomb_pkg)
        self.assertEqual(code, 0)

        code, result = self._import(target, tomb_pkg)
        self.assertEqual(code, 0, result)
        self.assertIn("quarantine-knowledge", result["blocked_by_tombstone"])
        self.assertTrue(result["quarantined_locally"])
        self.assertTrue(
            list((target / "knowledge").glob("quarantine-knowledge-*.md.corrupt"))
        )

    def test_m6_07_quarantine_conflict_does_not_overwrite(self):
        source = self._peer("qc-src")
        target = self._peer("qc-dst")
        saved = self._save(source, "conflict-knowledge")
        first_pkg = self.tmp_root / "m6-07c-first"
        code, _ = self._export(source, first_pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, first_pkg)
        self.assertEqual(code, 0)

        # craft a package containing the same doc plus a synthetic tombstone that
        # covers it by generation (rev_seq <= max_rev_seq, non-same-head)
        tomb_pkg = self.tmp_root / "m6-07c-tomb"
        code, _ = self._export(source, tomb_pkg)
        self.assertEqual(code, 0)
        ledger_path = tomb_pkg / "data" / "tombstones" / "index.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        ledger["tombstones"][saved["k_uid"]] = {
            "kind": "knowledge", "slug": "conflict-knowledge",
            "deleted_at": "2026-01-01T00:00:00Z", "max_rev_seq": 5,
            "last_rev_oid": _m_oid("remote-head"),
            "covered_oids": [_m_oid("remote-head")], "absorbed_uids": [],
            "merged_into_uid": "",
        }
        ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
        self._resign(tomb_pkg, "data/tombstones/index.json")

        existing = (
            target / "knowledge"
            / f"conflict-knowledge-{saved['k_uid'][:8]}.md.corrupt"
        )
        existing.write_text("SENTINEL-LOCAL", encoding="utf-8")
        code, result = self._import(target, tomb_pkg)
        self.assertEqual(code, 0, result)
        self.assertIn("conflict-knowledge", result["blocked_by_tombstone"])
        quarantined = sorted(
            (target / "knowledge").glob("conflict-knowledge-*.md.corrupt")
        )
        self.assertGreaterEqual(len(quarantined), 3)
        contents = [path.read_text(encoding="utf-8") for path in quarantined]
        self.assertIn("SENTINEL-LOCAL", contents)  # old copy never overwritten
        self.assertEqual(len({path.name for path in quarantined}), len(quarantined))

    def test_m6_07_unlink_and_rename_failures_are_fail_closed(self):
        source = self._peer("qf-src")
        target = self._peer("qf-dst")
        saved = self._save(source, "failclosed-knowledge")
        first_pkg = self.tmp_root / "m6-07f-first"
        code, _ = self._export(source, first_pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, first_pkg)
        self.assertEqual(code, 0)

        # same-head local deletion: unlink failure must fail closed
        tomb_pkg = self.tmp_root / "m6-07f-tomb"
        code, _ = self._export(source, tomb_pkg)
        self.assertEqual(code, 0)
        (source / "knowledge" / "failclosed-knowledge.md").unlink()
        # inject a same-head tombstone so propagation takes the unlink branch
        ledger_path = tomb_pkg / "data" / "tombstones" / "index.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        ledger["tombstones"][saved["k_uid"]] = {
            "kind": "knowledge", "slug": "failclosed-knowledge",
            "deleted_at": "2026-01-01T00:00:00Z", "max_rev_seq": 1,
            "last_rev_oid": saved["head_rev_oid"],
            "covered_oids": [saved["head_rev_oid"]], "absorbed_uids": [],
            "merged_into_uid": "",
        }
        ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
        self._resign(tomb_pkg, "data/tombstones/index.json")

        md_path = target / "knowledge" / "failclosed-knowledge.md"
        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if Path(path) == md_path:
                raise OSError("injected unlink failure")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", failing_unlink):
            code, result = self._import(target, tomb_pkg)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(md_path.is_file())

    # ---- M6-08：uid 优先的撞名消歧 ----

    def test_m6_08_uid_takes_priority_over_slug_collision(self):
        target = self._peer("collide-dst")
        uid_beta = _k_uid_for("beta-collision")
        uid_alpha = _k_uid_for("alpha-collision")
        self._save(target, "beta-collision", uid=uid_beta, title="beta local")
        self._save(target, "alpha-collision", uid=uid_alpha, title="alpha local")

        source = self._peer("collide-src")
        self._save(
            source, "beta-collision", uid=uid_alpha, title="alpha incoming"
        )
        pkg = self.tmp_root / "m6-08"
        code, _ = self._export(source, pkg)
        self.assertEqual(code, 0)
        code, result = self._import(target, pkg)
        self.assertEqual(code, 0, result)

        conn = _connect(target)
        try:
            alpha_rows = conn.execute(
                "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (uid_alpha,)
            ).fetchall()
            beta_rows = conn.execute(
                "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (uid_beta,)
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(alpha_rows), 1)
        self.assertEqual(alpha_rows[0]["k_slug"], "alpha-collision")
        self.assertEqual(len(beta_rows), 1)
        self.assertEqual(beta_rows[0]["k_slug"], "beta-collision")
        self.assertEqual(
            list(
                (target / "knowledge").glob(
                    f"beta-collision-{uid_alpha[:6]}*.md"
                )
            ),
            [],
        )

    # ---- M6-09：空 undo 栈 + 损坏台账 ----

    def test_m6_09_empty_undo_stack_with_corrupt_ledger_is_invalid(self):
        store = self._peer("undo-empty")
        ledger_path = store / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text("{broken", encoding="utf-8")
        code, result = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

    # ---- M6-10：删除台账落盘与 commit 崩溃窗口 ----

    def test_m6_10_journal_before_commit_rolls_back_safely(self):
        store = self._peer("crash-before")
        self._save(store, "crash-knowledge")
        code, _ = self._export(store, self.tmp_root / "m6-10a-pkg")
        self.assertEqual(code, 0)
        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected")
        ):
            code, _ = self._k_delete(store, "crash-knowledge", "--yes")
        self.assertNotEqual(code, 0)
        journal = store / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(journal.exists())
        self.assertFalse((store / "tombstones" / "index.json").exists())
        self.assertTrue((store / "knowledge" / "crash-knowledge.md").is_file())
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_slug='crash-knowledge'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)

    def test_m6_10_journal_after_commit_completes_on_next_command(self):
        store = self._peer("crash-after")
        self._save(store, "crash2-knowledge")
        code, _ = self._export(store, self.tmp_root / "m6-10b-pkg")
        self.assertEqual(code, 0)
        with mock.patch.object(
            topicdock, "complete_tombstone_pending",
            side_effect=OSError("injected"),
        ):
            code, _ = self._k_delete(store, "crash2-knowledge", "--yes")
        self.assertNotEqual(code, 0)
        journal = store / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())
        self.assertTrue((store / "knowledge" / "crash2-knowledge.md").is_file())
        self.assertFalse((store / "tombstones" / "index.json").exists())

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(journal.exists())
        self.assertTrue((store / "tombstones" / "index.json").is_file())
        self.assertFalse((store / "knowledge" / "crash2-knowledge.md").exists())

    # ---- M4 债务：rev>=2 无墓碑 .corrupt 同代恢复后导出并 fast-forward ----

    def test_m4_debt_same_generation_corrupt_recover_then_fast_forward(self):
        source = self._peer("debt-src")
        target = self._peer("debt-dst")
        first = self._save(source, "debt-knowledge")
        first_pkg = self.tmp_root / "m4-debt-1"
        code, _ = self._export(source, first_pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, first_pkg)
        self.assertEqual(code, 0)

        rev = _k_revision_payload(
            "debt-knowledge", first["k_uid"], first["head_rev_oid"],
            first["base_sha"], patch_meta={"summary": "rev2 摘要"},
        )
        code, second = _run_k_save(source, rev, self.tmp_root)
        self.assertEqual(code, 0, second)
        self.assertEqual(second["rev_seq"], 2)

        md_path = source / "knowledge" / "debt-knowledge.md"
        corrupt = (
            source / "knowledge"
            / f"debt-knowledge-{first['k_uid'][:8]}.md.corrupt"
        )
        os.replace(md_path, corrupt)
        ctx = topicdock.StoreContext(Path(source))
        conn = topicdock.get_or_create_db(ctx)
        try:
            plan = topicdock.plan_k_cascade(conn, ctx, [first["k_uid"]])
            topicdock.apply_k_cascade(conn, plan)
            conn.commit()
        finally:
            conn.close()

        recover = _k_save_payload(
            slug="debt-knowledge", uid=first["k_uid"],
            recover_uid=first["k_uid"], summary="同代恢复摘要",
        )
        code, revived = _run_k_save(source, recover, self.tmp_root)
        self.assertEqual(code, 0, revived)
        self.assertEqual(revived["rev_seq"], 2)

        second_pkg = self.tmp_root / "m4-debt-2"
        code, _ = self._export(source, second_pkg)
        self.assertEqual(code, 0)
        code, result = self._import(target, second_pkg)
        self.assertEqual(code, 0, result)
        self.assertIn("debt-knowledge", result["fast_forwarded"])
        doc = topicdock.parse_knowledge_md(
            (target / "knowledge" / "debt-knowledge.md").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.rev_seq, 2)

    # ---- i：既有断言补强 ----

    def test_m6_i_delete_preview_reports_real_references(self):
        store = make_store()
        payload = _join_topic_payload(
            knowledge_mutations=[_k_save_payload(slug="ref-knowledge")]
        )
        code, data = run_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, data)
        target_uid = data["knowledge"][0]["k_uid"]
        code, other = _run_k_save(
            store,
            _k_save_payload(
                slug="other-knowledge",
                relations=[{
                    "type": "requires", "target_uid": target_uid,
                    "target_slug": "ref-knowledge", "note": "依赖",
                }],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 0, other)
        code, preview = self._k_delete(
            store, "ref-knowledge", "--yes", "--dry-run"
        )
        self.assertEqual(code, 0, preview)
        item = preview["items"][0]
        self.assertTrue(item["referenced_by_topics"])
        self.assertTrue(item["referenced_by_knowledge"])

    def test_m6_i_merge_carries_existing_absorbed_uids(self):
        store = self._peer("merge-abs")
        absorbed = self._save(store, "absorb-x")
        middle = self._save(store, "absorb-src")
        final = self._save(store, "absorb-dst")
        code, data = self._k_merge(store, "absorb-x", "absorb-src")
        self.assertEqual(code, 0, data)
        code, data = self._k_merge(store, "absorb-src", "absorb-dst")
        self.assertEqual(code, 0, data)
        self.assertIn(middle["k_uid"], data["absorbed_uids"])
        self.assertIn(absorbed["k_uid"], data["absorbed_uids"])
        self.assertIn(final["k_uid"], {data["dst_k_uid"]})

    def test_m6_07_rename_failure_is_fail_closed(self):
        source = self._peer("qr-src")
        target = self._peer("qr-dst")
        first = self._save(source, "rename-knowledge")
        first_pkg = self.tmp_root / "m6-07r-first"
        code, _ = self._export(source, first_pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, first_pkg)
        self.assertEqual(code, 0)

        rev = _k_revision_payload(
            "rename-knowledge", first["k_uid"], first["head_rev_oid"],
            first["base_sha"], patch_meta={"summary": "rev2 摘要"},
        )
        code, _ = _run_k_save(source, rev, self.tmp_root)
        self.assertEqual(code, 0)
        code, _ = self._export(source, self.tmp_root / "m6-07r-seal")
        self.assertEqual(code, 0)
        code, _ = self._k_delete(source, "rename-knowledge", "--yes")
        self.assertEqual(code, 0)
        tomb_pkg = self.tmp_root / "m6-07r-tomb"
        code, _ = self._export(source, tomb_pkg)
        self.assertEqual(code, 0)

        md_path = target / "knowledge" / "rename-knowledge.md"
        real_rename = Path.rename

        def failing_rename(path, *args, **kwargs):
            if Path(path) == md_path:
                raise OSError("injected rename failure")
            return real_rename(path, *args, **kwargs)

        with mock.patch.object(Path, "rename", failing_rename):
            code, result = self._import(target, tomb_pkg)
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(md_path.is_file())

    def test_m6_08_unit_uid_priority_under_adversarial_row_order(self):
        """强制 OR 查询先返回 slug 行：UID 优先修复前会误走撞名分支。"""
        store = make_store()
        uid_beta = _k_uid_for("beta-collision")
        uid_alpha = _k_uid_for("alpha-collision")
        self._save(store, "beta-collision", uid=uid_beta, title="beta local")
        self._save(store, "alpha-collision", uid=uid_alpha, title="alpha local")

        incoming = _example_doc()
        incoming.k_uid = uid_alpha
        incoming.k_slug = "beta-collision"
        incoming.rev_seq = 5
        incoming.title = "alpha incoming"
        incoming.head_rev_oid = topicdock.compute_krev_oid(incoming)

        class _FakeCursor:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        class _SlugFirstConn:
            def __init__(self, real):
                self.real = real

            def __getattr__(self, name):
                return getattr(self.real, name)

            def execute(self, sql, params=()):
                normalized = " ".join(str(sql).split())
                if "k_uid=? OR k_slug=?" in normalized:
                    _uid, slug = params
                    row = self.real.execute(
                        "SELECT * FROM knowledge_docs WHERE k_slug=?", (slug,)
                    ).fetchone()
                    if row is not None:
                        return _FakeCursor(row)
                return self.real.execute(sql, params)

        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            topicdock._import_knowledge_step(
                ctx, _SlugFirstConn(conn), [incoming], {}, []
            )
            conn.commit()
            rows = conn.execute(
                "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (uid_alpha,)
            ).fetchall()
            beta_rows = conn.execute(
                "SELECT k_slug FROM knowledge_docs WHERE k_uid=?", (uid_beta,)
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["k_slug"], "alpha-collision")
        self.assertEqual([row["k_slug"] for row in beta_rows], ["beta-collision"])


# ---------- M6 r2：journal/replay、墓碑 rank、payload 对账与 import 传播边界 ----------


class TestM6R2Fixes(TopicDockTestCase):
    """R1-01～R1-06 与补充断言。"""

    def _peer(self, name):
        path = self.tmp_root / f"r2-peer-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save(self, store, slug, **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out, fmt="bagit", *extra):
        return run_cli_json(
            ["export", "--out", str(out), "--format", fmt,
             "--store-dir", str(store), "--json", *extra]
        )

    def _import(self, store, src, *extra):
        return run_cli_json(
            ["import", "--from", str(src),
             "--store-dir", str(store), "--json", *extra]
        )

    def _resign(self, base_dir, rel_path):
        base_dir = Path(base_dir)
        manifest = base_dir / "manifest-sha256.txt"
        digest = hashlib.sha256((base_dir / rel_path).read_bytes()).hexdigest()
        lines = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            _old, path = line.split(None, 1)
            if path.strip() == rel_path:
                lines.append(f"{digest}  {rel_path}")
            else:
                lines.append(line)
        manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _craft_tombstone_package(self, source, out, entries):
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        ledger_path = Path(out) / "data" / "tombstones" / "index.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        for uid, entry in entries.items():
            ledger["tombstones"][uid] = entry
        ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
        self._resign(out, "data/tombstones/index.json")

    # ---- R1-01：k_merge 提交前 journal 回滚 ----

    def test_r1_01_merge_journal_rolls_back_dst_before_commit(self):
        store = make_store()
        self._save(store, "merge-src")
        self._save(store, "merge-dst")
        code, _ = self._export(store, self.tmp_root / "r1-01-pkg")
        self.assertEqual(code, 0)
        dst_md = Path(store) / "knowledge" / "merge-dst.md"
        before = dst_md.read_text(encoding="utf-8")

        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected")
        ):
            code, _ = run_cli_json(
                ["k", "merge", "merge-src", "merge-dst",
                 "--store-dir", str(store), "--json"]
            )
        self.assertNotEqual(code, 0)
        journal = Path(store) / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(journal.exists())
        self.assertEqual(dst_md.read_text(encoding="utf-8"), before)
        self.assertTrue((Path(store) / "knowledge" / "merge-src.md").is_file())
        self.assertFalse((Path(store) / "tombstones" / "index.json").exists())

        code, data = run_cli_json(
            ["k", "merge", "merge-src", "merge-dst",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)

    # ---- R1-02：replay 在命令锁内执行 ----

    def test_r1_02_committed_delete_journal_replayed_inside_command_lock(self):
        store = make_store()
        saved = self._save(store, "race-knowledge")
        code, _ = self._export(store, self.tmp_root / "r1-02-pkg")
        self.assertEqual(code, 0)
        with mock.patch.object(
            topicdock, "complete_tombstone_pending",
            side_effect=OSError("injected"),
        ):
            code, _ = run_cli_json(
                ["k", "delete", "race-knowledge", "--yes",
                 "--store-dir", str(store), "--json"]
            )
        self.assertNotEqual(code, 0)
        journal = Path(store) / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())
        self.assertFalse((Path(store) / "tombstones" / "index.json").exists())

        out = self.tmp_root / "r1-02-export"
        # 统一恢复在命令锁内消费日志（无命令入口预重放旁路）
        code, data = self._export(store, out)
        self.assertEqual(code, 0, data)
        self.assertFalse(journal.exists())
        ledger = json.loads(
            (Path(out) / "data" / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn(saved["k_uid"], ledger["tombstones"])

    # ---- R1-03：journal 损坏 / 版本非法 / deferred 失败 ----

    def test_r1_03_corrupt_or_invalid_version_journal_fails_closed(self):
        store = make_store()
        self._save(store, "journal-knowledge")
        journal = Path(store) / ".topicdock-tombstone-pending.json"
        journal.write_text("{broken", encoding="utf-8")
        # 卡住态 P4：读命令存活，写命令失败关闭
        code, result = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertTrue(journal.is_file())
        code, result = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(journal.is_file())

        journal.write_text(json.dumps({"v": 2, "op": "k_delete"}), encoding="utf-8")
        code, result = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertTrue(journal.is_file())
        code, result = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertTrue(journal.is_file())

    def test_r1_03_deferred_unlink_failure_keeps_journal_for_retry(self):
        store = make_store()
        self._save(store, "defer-knowledge")
        code, _ = self._export(store, self.tmp_root / "r1-03-pkg")
        self.assertEqual(code, 0)
        with mock.patch.object(
            topicdock, "complete_tombstone_pending",
            side_effect=OSError("injected"),
        ):
            code, _ = run_cli_json(
                ["k", "delete", "defer-knowledge", "--yes",
                 "--store-dir", str(store), "--json"]
            )
        self.assertNotEqual(code, 0)
        journal = Path(store) / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())
        md_path = Path(store) / "knowledge" / "defer-knowledge.md"
        self.assertTrue(md_path.is_file())

        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if Path(path) == md_path:
                raise OSError("injected unlink failure")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", failing_unlink):
            code, result = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        # 读命令存活；收敛失败保留日志与用户稿（不静默删）
        self.assertEqual(code, 0, result)
        self.assertTrue(journal.is_file())
        self.assertTrue(md_path.is_file())
        with mock.patch.object(Path, "unlink", failing_unlink):
            code, result = run_cli_json(
                ["undo", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 7, result)
        self.assertTrue(journal.is_file())

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(journal.exists())
        self.assertFalse(md_path.exists())

    # ---- R1-04：墓碑 rank 全序（slug/kind） ----

    def test_r1_04_tombstone_rank_total_order_includes_slug_kind(self):
        base = {
            "kind": "knowledge", "slug": "aaa", "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 5, "last_rev_oid": _m_oid("x"),
            "covered_oids": ["a"], "absorbed_uids": [], "merged_into_uid": "",
        }
        other = dict(base, slug="zzz", kind="topic")
        forward = topicdock._merge_tombstone_entry(base, other)
        backward = topicdock._merge_tombstone_entry(other, base)
        self.assertEqual(forward, backward)
        self.assertEqual(forward["slug"], "zzz")
        self.assertEqual(forward["kind"], "topic")

    # ---- R1-05：未列 payload 全量对账 ----

    def test_r1_05_bagit_rejects_unlisted_files_anywhere_in_data(self):
        source = self._peer("bag-any")
        self._save(source, "bag-knowledge")
        out = self.tmp_root / "r1-05a"
        code, _ = self._export(source, out)
        self.assertEqual(code, 0)
        (Path(out) / "data" / "README").write_text("readme", encoding="utf-8")
        target = self._peer("bag-any-dst")
        code, result = self._import(target, out)
        self.assertEqual(code, 7, result)

        out2 = self.tmp_root / "r1-05b"
        code, _ = self._export(source, out2)
        self.assertEqual(code, 0)
        other_dir = Path(out2) / "data" / "other"
        other_dir.mkdir()
        (other_dir / "x.bin").write_bytes(b"x")
        target2 = self._peer("bag-any-dst2")
        code, result = self._import(target2, out2)
        self.assertEqual(code, 7, result)

    def test_r1_05_graph_rejects_unlisted_root_file(self):
        source = self._peer("graph-any")
        self._save(source, "graph-knowledge")
        out = self.tmp_root / "r1-05g"
        code, data = self._export(source, out, "graph")
        self.assertEqual(code, 0, data)
        other_dir = Path(out) / "other"
        other_dir.mkdir()
        (other_dir / "x.bin").write_bytes(b"x")
        target = self._peer("graph-any-dst")
        code, result = self._import(target, out)
        self.assertEqual(code, 7, result)

    # ---- R1-06：import 传播失败可重放收敛 ----

    def test_r1_06_import_propagation_second_failure_converges(self):
        source = self._peer("prop-src")
        target = self._peer("prop-dst")
        self._save(source, "prop-a")
        self._save(source, "prop-b")
        pkg = self.tmp_root / "r1-06"
        code, _ = self._export(source, pkg)
        self.assertEqual(code, 0)
        code, _ = self._import(target, pkg)
        self.assertEqual(code, 0)

        ledger = json.loads(
            (Path(pkg) / "data" / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )
        for uid in (_k_uid_for("prop-a"), _k_uid_for("prop-b")):
            ledger["tombstones"][uid] = {
                "kind": "knowledge", "slug": "prop-a" if uid == _k_uid_for("prop-a") else "prop-b",
                "deleted_at": "2026-01-01T00:00:00Z", "max_rev_seq": 5,
                "last_rev_oid": _m_oid("remote-" + uid[:4]),
                "covered_oids": [_m_oid("remote-" + uid[:4])],
                "absorbed_uids": [], "merged_into_uid": "",
            }
        (Path(pkg) / "data" / "tombstones" / "index.json").write_text(
            json.dumps(ledger), encoding="utf-8"
        )
        self._resign(pkg, "data/tombstones/index.json")

        b_md = Path(target) / "knowledge" / "prop-b.md"
        real_rename = Path.rename

        def failing_rename(path, *args, **kwargs):
            if Path(path) == b_md:
                raise OSError("injected rename failure")
            return real_rename(path, *args, **kwargs)

        with mock.patch.object(Path, "rename", failing_rename):
            code, result = self._import(target, pkg)
        self.assertEqual(code, 7, result)
        journal = Path(target) / ".topicdock-tombstone-pending.json"
        self.assertTrue(journal.is_file())

        code, _ = run_cli_json(["k", "list", "--store-dir", str(target), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(journal.exists())
        conn = _connect(target)
        try:
            live = conn.execute(
                "SELECT k_slug FROM knowledge_docs ORDER BY k_slug"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual([row["k_slug"] for row in live], [])
        self.assertTrue(
            list((Path(target) / "knowledge").glob("prop-*-*.md.corrupt"))
        )

        code, result = self._import(target, pkg)
        self.assertEqual(code, 0, result)

    # ---- 补强：k_merge 非对称 rev_seq max+1 与 ancestor 保序 ----

    def test_r1_extra_merge_revseq_and_ancestor_order(self):
        store = make_store()
        src = self._save(store, "asym-src")
        dst = self._save(store, "asym-dst")
        rev = _k_revision_payload(
            "asym-src", src["k_uid"], src["head_rev_oid"], src["base_sha"],
            patch_meta={"summary": "src rev2"},
        )
        code, second = _run_k_save(store, rev, self.tmp_root)
        self.assertEqual(code, 0, second)
        rev2 = _k_revision_payload(
            "asym-src", second["k_uid"], second["head_rev_oid"], second["base_sha"],
            patch_meta={"summary": "src rev3"},
        )
        code, third = _run_k_save(store, rev2, self.tmp_root)
        self.assertEqual(code, 0, third)
        self.assertEqual(third["rev_seq"], 3)

        code, data = run_cli_json(
            ["k", "merge", "asym-src", "asym-dst",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["rev_seq"], 4)
        doc = topicdock.parse_knowledge_md(
            (Path(store) / "knowledge" / "asym-dst.md").read_text(encoding="utf-8")
        )
        self.assertEqual(doc.rev_seq, 4)
        self.assertEqual(
            doc.parent_oids, [dst["head_rev_oid"], third["head_rev_oid"]]
        )
        self.assertEqual(
            doc.ancestor_oids[:2],
            [dst["head_rev_oid"], third["head_rev_oid"]],
        )


# ---------- M6-r3（D7a）：封板台账损坏期保守写墓碑 ----------


class TestM6D7aConservativeTombstones(TopicDockTestCase):
    """D7a：`.topicdock-published.json` 损坏时删除/合并保守写墓碑（两条收窄边界）。"""

    def _peer(self, name):
        path = self.tmp_root / f"d7a-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save_k(self, store, slug):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out):
        return run_cli_json(
            ["export", "--out", str(out), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )

    def _corrupt_published(self, store):
        (Path(store) / ".topicdock-published.json").write_text(
            "{broken", encoding="utf-8"
        )

    def _ledger(self, store):
        path = Path(store) / "tombstones" / "index.json"
        if not path.is_file():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))["tombstones"]

    def test_k_delete_preview_and_execute_conservative(self):
        store = self._peer("kdel")
        saved = self._save_k(store, "d7a-knowledge")
        self._corrupt_published(store)

        code, preview = run_cli_json(
            ["k", "delete", "d7a-knowledge", "--yes", "--dry-run",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        self.assertTrue(preview["items"][0]["exported"])

        code, result = run_cli_json(
            ["k", "delete", "d7a-knowledge", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(result["tombstones_written"], ["d7a-knowledge"])
        ledger = self._ledger(store)
        self.assertIn(saved["k_uid"], ledger)
        self.assertEqual(ledger[saved["k_uid"]]["kind"], "knowledge")
        self.assertFalse(
            (Path(store) / ".topicdock-tombstone-pending.json").exists()
        )

        code, blocked = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7)
        self.assertEqual(blocked["status"], "INVALID_INPUT")
        self.assertIn("UNDO_BLOCKED", json.dumps(blocked, ensure_ascii=False))

    def test_topic_delete_conservative_writes_tombstone(self):
        store = self._peer("tdel")
        code, data = run_save(
            store, _join_topic_payload("d7a-topic"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        self._corrupt_published(store)
        code, result = run_cli_json(
            ["delete", "d7a-topic", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        ledger = self._ledger(store)
        self.assertIn("d7a-topic", ledger)
        self.assertEqual(ledger["d7a-topic"]["kind"], "topic")
        self.assertTrue(ledger["d7a-topic"]["covered_oids"])
        code, blocked = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7)
        self.assertIn("UNDO_BLOCKED", json.dumps(blocked, ensure_ascii=False))

    def test_k_merge_conservative_writes_src_tombstone(self):
        store = self._peer("kmerge")
        src = self._save_k(store, "d7a-src")
        dst = self._save_k(store, "d7a-dst")
        self._corrupt_published(store)
        code, result = run_cli_json(
            ["k", "merge", "d7a-src", "d7a-dst",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertTrue(result["src_exported"])
        ledger = self._ledger(store)
        self.assertIn(src["k_uid"], ledger)
        self.assertEqual(ledger[src["k_uid"]]["merged_into_uid"], dst["k_uid"])

    def test_ledger_corrupt_still_fails_closed(self):
        store = self._peer("ledger")
        self._save_k(store, "d7a-corrupt")
        self._corrupt_published(store)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text("{broken", encoding="utf-8")
        code, result = run_cli_json(
            ["k", "delete", "d7a-corrupt", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        out = self.tmp_root / "d7a-graph-corrupt"
        run_cli_json(
            ["export", "--out", str(out), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )
        code, result = run_cli_json(
            ["export", "--out", str(out), "--format", "graph",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")

    def test_zero_tombstone_boundary_only_widens_during_corruption(self):
        clean = self._peer("boundary-clean")
        self._save_k(clean, "d7a-bound")
        code, result = run_cli_json(
            ["k", "delete", "d7a-bound", "--yes",
             "--store-dir", str(clean), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(result["tombstones_written"], [])
        self.assertFalse((Path(clean) / "tombstones" / "index.json").exists())

    def test_unreachable_topic_chain_still_skips_tombstone(self):
        import argparse

        store = self._peer("unreach")
        code, data = run_save(
            store, _join_topic_payload("d7a-unreach"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            row = conn.execute(
                "SELECT head_hop FROM topics WHERE topic_id='d7a-unreach'"
            ).fetchone()
            hop_path = store / "hops" / topicdock.hop_file_name(row["head_hop"])
            hop_path.unlink()
            self._corrupt_published(store)
            args = argparse.Namespace(
                expr="d7a-unreach", yes=True, dry_run=False
            )
            result = topicdock._delete_payload(ctx, conn, args)
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(result["deleted"], ["d7a-unreach"])
        self.assertFalse((Path(store) / "tombstones" / "index.json").exists())
        self.assertFalse(
            (Path(store) / ".topicdock-tombstone-pending.json").exists()
        )
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_tombstones"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)


# ---------- M6-r3（D6）：QS-K6b 崩溃恢复矩阵与 doctor --pending ----------


def _m6_pending_path(store) -> Path:
    return Path(store) / ".topicdock-tombstone-pending.json"


def _m6_lenient_snapshot(root, exclude=(".topicdock.lock",)):
    """快照 store 持久文件（排除 SQLite 只读探测可能创建的 -wal/-shm 旁路）。"""
    out = {}
    root = Path(root)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel in exclude or not path.is_file():
            continue
        if path.name in ("topicdock.db-wal", "topicdock.db-shm"):
            continue
        out[rel] = (path.read_bytes(), path.stat().st_mtime_ns)
    return out


class TestM6CrashRecovery(TopicDockTestCase):
    """QS-K6b：4 类 op 崩溃点 + 缺/坏 DB + 第三方改稿 + 畸形 schema + 三态脱困。"""

    def _peer(self, name):
        path = self.tmp_root / f"k6b-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save_k(self, store, slug):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out):
        code, data = run_cli_json(
            ["export", "--out", str(out), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        return data

    def _k_entry(self, store, slug):
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug=?", (slug,)
            ).fetchone()
            return topicdock._k_delete_doc(ctx, row)
        finally:
            conn.close()

    def _knowledge_entry(self, store, slug, **overrides):
        doc = self._k_entry(store, slug)
        entry = {
            "kind": "knowledge",
            "slug": slug,
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": int(doc.rev_seq),
            "last_rev_oid": str(doc.head_rev_oid),
            "covered_oids": topicdock._covered_oids_for_doc(doc),
            "absorbed_uids": [],
            "merged_into_uid": "",
        }
        entry.update(overrides)
        return entry

    def _write_journal(self, store, payload):
        _m6_pending_path(store).write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _topic_entry(self, store, topic_id):
        ctx = topicdock.StoreContext(Path(store))
        conn = topicdock.get_or_create_db(ctx)
        try:
            row = conn.execute(
                "SELECT head_hop FROM topics WHERE topic_id=?", (topic_id,)
            ).fetchone()
        finally:
            conn.close()
        reachable = topicdock._reachable_hops(ctx, row["head_hop"])
        covered = []
        for loaded in (reachable or {}).values():
            covered.append(topicdock.compute_hop_oid(loaded.hop))
        return {
            "kind": "topic",
            "slug": topic_id,
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 0,
            "last_rev_oid": covered[0] if covered else "",
            "covered_oids": list(dict.fromkeys(covered)),
            "absorbed_uids": [],
            "merged_into_uid": "",
        }

    def _k_delete_journal(self, store, slugs, *, op="k_delete"):
        ledger = {}
        ids = []
        deferred = []
        for slug in slugs:
            doc = self._k_entry(store, slug)
            entry = self._knowledge_entry(store, slug)
            ledger[str(doc.k_uid)] = entry
            ids.append(str(doc.k_uid))
            md_path = Path(store) / "knowledge" / f"{slug}.md"
            deferred.append(
                {
                    "path": f"knowledge/{slug}.md",
                    "expected_sha": topicdock.file_sha256(md_path),
                }
            )
        target_sha = topicdock.sha256_text(
            topicdock.serialize_tombstones_ledger(ledger)
        )
        payload = {
            "v": 2,
            "op": op,
            "ledger": ledger,
            "expected_ledger_sha": topicdock.file_sha256(
                Path(store) / "tombstones" / "index.json"
            ),
            "target_ledger_sha": target_sha,
            "deferred": deferred,
        }
        if op == "k_delete":
            payload["deleted_uids"] = ids
        else:
            payload["deleted_uids"] = ids
        return payload, ids

    # ---- 未提交删除：保留实体（0 用户稿丢失） ----

    def test_uncommitted_k_delete_keeps_entity_and_clears_journal(self):
        store = self._peer("uncommitted")
        self._save_k(store, "keep-knowledge")
        export = Path(store) / "tombstones" / "index.json"
        export.parent.mkdir(parents=True, exist_ok=True)
        payload, _ids = self._k_delete_journal(store, ["keep-knowledge"])
        self._write_journal(store, payload)

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(_m6_pending_path(store).exists())
        self.assertTrue((Path(store) / "knowledge" / "keep-knowledge.md").is_file())
        self.assertFalse(export.exists())
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_slug='keep-knowledge'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)

    # ---- 缺 DB：确定性向前收敛补写墓碑 ----

    def test_missing_db_forwards_and_writes_tombstone(self):
        store = self._peer("missing-db")
        self._save_k(store, "nodb-knowledge")
        self._export(store, self.tmp_root / "k6b-nodb-pkg")
        payload, ids = self._k_delete_journal(store, ["nodb-knowledge"])
        self._write_journal(store, payload)
        for suffix in ("", "-wal", "-shm"):
            path = Path(store) / f"topicdock.db{suffix}"
            if path.exists():
                path.unlink()

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(_m6_pending_path(store).exists())
        ledger = json.loads(
            (Path(store) / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )["tombstones"]
        self.assertIn(ids[0], ledger)
        self.assertFalse(
            (Path(store) / "knowledge" / "nodb-knowledge.md").exists()
        )

    # ---- 坏 DB（quick_check 非 ok）：磁盘兜底 ----

    def test_corrupt_db_forwards_and_writes_tombstone(self):
        store = self._peer("bad-db")
        self._save_k(store, "baddb-knowledge")
        self._export(store, self.tmp_root / "k6b-baddb-pkg")
        payload, ids = self._k_delete_journal(store, ["baddb-knowledge"])
        self._write_journal(store, payload)
        for suffix in ("", "-wal", "-shm"):
            path = Path(store) / f"topicdock.db{suffix}"
            if path.exists():
                path.unlink()
        (Path(store) / "topicdock.db").write_bytes(b"not a sqlite database")

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(_m6_pending_path(store).exists())
        ledger = json.loads(
            (Path(store) / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )["tombstones"]
        self.assertIn(ids[0], ledger)
        self.assertFalse(
            (Path(store) / "knowledge" / "baddb-knowledge.md").exists()
        )

    # ---- 混合态：转卡住并冻结写入 ----

    def test_mixed_count_state_becomes_stuck_and_freezes_writes(self):
        store = self._peer("mixed")
        first = self._save_k(store, "mixed-a")
        second = self._save_k(store, "mixed-b")
        self._export(store, self.tmp_root / "k6b-mixed-pkg")
        payload, ids = self._k_delete_journal(store, ["mixed-a", "mixed-b"])
        self._write_journal(store, payload)
        # 让其中一行已删、另一行仍在 → 0 < COUNT < len → 混合态
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM knowledge_docs WHERE k_uid=?", (ids[1],))
            conn.commit()
        finally:
            conn.close()

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(_m6_pending_path(store).exists())
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertEqual(status["db_state"], "mixed")
        self.assertTrue(status["schema_ok"])

        for argv in (
            ["k", "save", "--json-file", str(self._payload_file({})), "--store-dir", str(store)],
            ["undo", "--store-dir", str(store)],
        ):
            code, result = run_cli_json([*argv, "--json"])
            self.assertEqual(code, 7, result)
            self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(_m6_pending_path(store).exists())

        # abort 无 --yes：只读预览 exit 0，不改盘
        preview_state = _m6_pending_path(store).read_bytes()
        code, preview = run_cli_json(
            ["doctor", "--pending", "abort",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        self.assertFalse(preview["applied"])
        self.assertTrue(_m6_pending_path(store).exists())
        self.assertEqual(_m6_pending_path(store).read_bytes(), preview_state)

        # abort --yes 归档并常规自愈（不直接删毁）
        code, aborted = run_cli_json(
            ["doctor", "--pending", "abort", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, aborted)
        self.assertTrue(aborted["applied"])
        self.assertFalse(_m6_pending_path(store).exists())
        self.assertTrue(
            _m6_pending_path(store).with_name(
                _m6_pending_path(store).name + ".corrupt"
            ).is_file()
        )

    def _payload_file(self, payload):
        path = self.tmp_root / "payload.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    # ---- k_merge 混合态：dst 已前进但 src 仍在 → 卡住 ----

    def test_topic_delete_mixed_state_becomes_stuck(self):
        store = self._peer("topic-mixed")
        code, first = run_save(store, _join_topic_payload("mix-t1"), self.tmp_root)
        self.assertEqual(code, 0, first)
        code, second = run_save(store, _join_topic_payload("mix-t2"), self.tmp_root)
        self.assertEqual(code, 0, second)
        ledger = {
            "mix-t1": self._topic_entry(store, "mix-t1"),
            "mix-t2": self._topic_entry(store, "mix-t2"),
        }
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "delete",
                "topic_ids": ["mix-t1", "mix-t2"],
                "ledger": ledger,
                "expected_ledger_sha": "MISSING",
                "target_ledger_sha": topicdock.sha256_text(
                    topicdock.serialize_tombstones_ledger(ledger)
                ),
                "deferred": [],
            },
        )
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM topics WHERE topic_id='mix-t1'")
            conn.commit()
        finally:
            conn.close()
        code, _ = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(_m6_pending_path(store).exists())
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertEqual(status["db_state"], "mixed")
        code, result = run_cli_json(
            ["delete", "mix-t1", "--yes", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)

    def test_k_merge_mixed_state_becomes_stuck(self):
        store = self._peer("merge-mixed")
        src = self._save_k(store, "km-src")
        dst = self._save_k(store, "km-dst")
        self._export(store, self.tmp_root / "k6b-km-mixed")
        dst_md = Path(store) / "knowledge" / "km-dst.md"
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "k_merge",
                "dst_k_uid": dst["k_uid"],
                "dst_slug": "km-dst",
                "new_rev_oid": dst["head_rev_oid"],
                "old_dst_md_path": "knowledge/km-dst.md",
                "old_dst_md": dst_md.read_text(encoding="utf-8"),
                "old_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_krev_path": "k_revs/krev-0000000000000000.md",
                "created_krev": False,
                "new_krev_sha": "0" * 64,
                "deleted_uids": [src["k_uid"]],
                "ledger": {},
                "deferred": [],
            },
        )
        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(_m6_pending_path(store).exists())
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertEqual(status["db_state"], "mixed")
        code, result = run_cli_json(
            ["k", "save", "--json-file", str(self._payload_file({})),
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)

    # ---- k_merge 未提交 + 第三方改稿：先隔离再还原 ----

    def test_k_merge_third_party_rewrite_isolated_and_restored(self):
        store = self._peer("merge-third")
        self._save_k(store, "third-src")
        dst = self._save_k(store, "third-dst")
        self._export(store, self.tmp_root / "k6b-third")
        dst_md = Path(store) / "knowledge" / "third-dst.md"
        original = dst_md.read_text(encoding="utf-8")
        src_md = Path(store) / "knowledge" / "third-src.md"
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "k_merge",
                "dst_k_uid": dst["k_uid"],
                "dst_slug": "third-dst",
                "new_rev_oid": _m_oid("never-committed"),
                "old_dst_md_path": "knowledge/third-dst.md",
                "old_dst_md": original,
                "old_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_dst_md_sha": topicdock.sha256_text("merged new body"),
                "new_krev_path": "k_revs/krev-1111111111111111.md",
                "created_krev": False,
                "new_krev_sha": "1" * 64,
                "deleted_uids": [self._k_entry(store, "third-src").k_uid],
                "ledger": {},
                "deferred": [
                    {
                        "path": "knowledge/third-src.md",
                        "expected_sha": topicdock.file_sha256(src_md),
                    }
                ],
            },
        )
        dst_md.write_text("third party fresh draft", encoding="utf-8")

        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(_m6_pending_path(store).exists())
        self.assertEqual(dst_md.read_text(encoding="utf-8"), original)
        self.assertTrue(src_md.is_file())
        corrupt = list((Path(store) / "knowledge").glob("third-dst-*.md.corrupt"))
        self.assertTrue(corrupt)
        self.assertIn("third party fresh draft", corrupt[0].read_text(encoding="utf-8"))

    # ---- 主题失配：自动收敛卡住，forward 隔离后收敛 ----

    def test_forward_quarantines_mismatched_topic(self):
        store = self._peer("forward-topic")
        code, data = run_save(
            store, _join_topic_payload("fwd-topic"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        entry = self._topic_entry(store, "fwd-topic")
        target_sha = topicdock.sha256_text(
            topicdock.serialize_tombstones_ledger({"fwd-topic": entry})
        )
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "delete",
                "topic_ids": ["fwd-topic"],
                "ledger": {"fwd-topic": entry},
                "expected_ledger_sha": "MISSING",
                "target_ledger_sha": target_sha,
                "deferred": [
                    {"path": "topics/fwd-topic.md", "expected_sha": "a" * 64}
                ],
            },
        )
        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(_m6_pending_path(store).exists())
        code, preview = run_cli_json(
            ["doctor", "--pending", "forward", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        self.assertFalse(_m6_pending_path(store).exists())
        self.assertTrue(
            list((Path(store) / "topics").glob("fwd-topic-*.md.corrupt"))
        )
        ledger = json.loads(
            (Path(store) / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )["tombstones"]
        self.assertIn("fwd-topic", ledger)

    # ---- forward 三重前置各自失败 exit 7 且不改盘 ----

    def test_forward_preconditions_fail_closed(self):
        store = self._peer("forward-pre")
        self._save_k(store, "pre-knowledge")
        # ① 不可解析
        self._write_journal_bytes(store, b"{broken")
        import gc as _gc
        _gc.collect()  # 收敛历史命令泄漏连接（GC 关闭时的 WAL checkpoint 会改 db mtime）
        before = _m6_lenient_snapshot(store)
        with mock.patch.object(
            topicdock, "ensure_store_healthy",
            side_effect=AssertionError("ensure called during forward"),
        ):
            code, result = run_cli_json(
                ["doctor", "--pending", "forward", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 7, result)
        self.assertIn("abort", json.dumps(result, ensure_ascii=False))
        self.assertEqual(_m6_lenient_snapshot(store), before)

        # ② 台账损坏
        payload, _ids = self._k_delete_journal(store, ["pre-knowledge"])
        self._write_journal(store, payload)
        ledger_path = Path(store) / "tombstones" / "index.json"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text("{broken", encoding="utf-8")
        code, result = run_cli_json(
            ["doctor", "--pending", "forward", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertTrue(_m6_pending_path(store).exists())

        # ③ k_merge 未落地
        clean = self._peer("forward-km")
        self._save_k(clean, "pre-src")
        dst = self._save_k(clean, "pre-dst")
        dst_md = Path(clean) / "knowledge" / "pre-dst.md"
        self._write_journal(
            clean,
            {
                "v": 2,
                "op": "k_merge",
                "dst_k_uid": dst["k_uid"],
                "dst_slug": "pre-dst",
                "new_rev_oid": _m_oid("unlanded"),
                "old_dst_md_path": "knowledge/pre-dst.md",
                "old_dst_md": dst_md.read_text(encoding="utf-8"),
                "old_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_dst_md_sha": topicdock.sha256_text("unlanded body"),
                "new_krev_path": "k_revs/krev-2222222222222222.md",
                "created_krev": False,
                "new_krev_sha": "2" * 64,
                "deleted_uids": [self._k_entry(clean, "pre-src").k_uid],
                "ledger": {},
                "deferred": [],
            },
        )
        dst_before = dst_md.read_bytes()
        journal_before = _m6_pending_path(clean).read_bytes()
        code, result = run_cli_json(
            ["doctor", "--pending", "forward", "--store-dir", str(clean), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertEqual(_m6_pending_path(clean).read_bytes(), journal_before)
        self.assertEqual(dst_md.read_bytes(), dst_before)
        self.assertFalse((Path(clean) / "tombstones" / "index.json").exists())

    # ---- k_merge 未提交 + dst 缺失（隔离后还原前崩溃窗）：原子还原旧稿 ----

    def test_k_merge_missing_dst_restores_old_md(self):
        store = self._peer("merge-gap")
        self._save_k(store, "gap-src")
        dst = self._save_k(store, "gap-dst")
        self._export(store, self.tmp_root / "k6b-gap")
        dst_md = Path(store) / "knowledge" / "gap-dst.md"
        original = dst_md.read_text(encoding="utf-8")
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "k_merge",
                "dst_k_uid": dst["k_uid"],
                "dst_slug": "gap-dst",
                "new_rev_oid": _m_oid("gap-uncommitted"),
                "old_dst_md_path": "knowledge/gap-dst.md",
                "old_dst_md": original,
                "old_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_dst_md_sha": topicdock.sha256_text("gap new body"),
                "new_krev_path": "k_revs/krev-3333333333333333.md",
                "created_krev": False,
                "new_krev_sha": "3" * 64,
                "deleted_uids": [self._k_entry(store, "gap-src").k_uid],
                "ledger": {},
                "deferred": [],
            },
        )
        dst_md.unlink()  # 模拟隔离后、还原前崩溃
        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        self.assertFalse(_m6_pending_path(store).exists())
        self.assertEqual(dst_md.read_text(encoding="utf-8"), original)

    # ---- 严格 v:2 schema：拒 bool/float/未知键/越界路径 ----

    def test_pending_schema_rejects_bool_float_unknown_and_escape(self):
        store = self._peer("schema")
        ctx = topicdock.StoreContext(Path(store))
        entry = {
            "kind": "knowledge",
            "slug": "schema-knowledge",
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 1,
            "last_rev_oid": "v1:" + "a" * 64,
            "covered_oids": ["v1:" + "a" * 64],
            "absorbed_uids": [],
            "merged_into_uid": "",
        }
        base = {
            "v": 2,
            "op": "k_delete",
            "deleted_uids": ["uid-1"],
            "ledger": {"uid-1": entry},
            "expected_ledger_sha": "MISSING",
            "target_ledger_sha": "b" * 64,
            "deferred": [
                {"path": "knowledge/schema-knowledge.md", "expected_sha": "c" * 64}
            ],
        }
        topicdock._validate_tombstone_pending(ctx, base)  # 合法基线

        bool_version = dict(base, v=True)
        float_seq = dict(base, ledger={"uid-1": dict(entry, max_rev_seq=1.0)})
        unknown_key = dict(base, extra=1)
        escape_path = dict(
            base,
            deferred=[
                {"path": "../escape.md", "expected_sha": "c" * 64}
            ],
        )
        absolute_path = dict(
            base,
            deferred=[{"path": "/etc/passwd", "expected_sha": "c" * 64}],
        )
        for bad in (bool_version, float_seq, unknown_key, escape_path, absolute_path):
            with self.assertRaises(topicdock._PendingSchemaError):
                topicdock._validate_tombstone_pending(ctx, bad)

        with self.assertRaises(topicdock.InvalidInput):
            topicdock.write_tombstone_pending(ctx, unknown_key)
        self.assertFalse(_m6_pending_path(store).exists())

    def _write_journal_bytes(self, store, data: bytes):
        _m6_pending_path(store).write_bytes(data)

    # ---- doctor --pending 参数互斥与 --yes 守卫 ----

    def test_doctor_pending_argument_guards(self):
        store = self._peer("guards")
        self._save_k(store, "guard-knowledge")
        cases = [
            ["doctor", "--rebuild", "--pending", "status"],
            ["doctor", "--yes"],
            ["doctor", "--pending", "status", "--yes"],
            ["doctor", "--pending", "forward"],
            ["doctor", "--pending", "abort"],
        ]
        for argv in cases:
            code, result = run_cli_json(
                [*argv, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 7, (argv, result))
            self.assertEqual(result["status"], "INVALID_INPUT")

    # ---- 卡住态 status 零写盘（字节 + mtime 快照） ----

    def test_pending_status_is_zero_write(self):
        store = self._peer("status-zero")
        self._save_k(store, "zero-knowledge")
        self._write_journal_bytes(store, b'{"v": 2, "op": "k_delete"}')
        # 先跑一次读命令建立 lock 文件并确认卡住态
        run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        import gc as _gc
        _gc.collect()  # 先收敛泄漏连接，确保快照基线稳定
        before = _m6_lenient_snapshot(store)
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertFalse(status["schema_ok"])
        self.assertEqual(_m6_lenient_snapshot(store), before)

    def test_pending_status_absent_is_exit_zero(self):
        store = self._peer("status-absent")
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertFalse(status["exists"])

    # ---- 健康库：journal 只 is_file 一次；doctor 输出不含 tombstone_pending ----

    def test_healthy_store_checks_journal_once_and_doctor_clean(self):
        store = self._peer("healthy")
        self._save_k(store, "healthy-knowledge")
        original = Path.is_file
        calls = {"n": 0}

        def counting(path):
            if Path(path).name == ".topicdock-tombstone-pending.json":
                calls["n"] += 1
            return original(path)

        with mock.patch.object(Path, "is_file", counting):
            code, _ = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(calls["n"], 1)

        code, doctor = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        names = {check["name"] for check in doctor["checks"]}
        self.assertNotIn("tombstone_pending", names)
        self.assertEqual(doctor["status"], "OK")

        # 健康库读命令 0 写盘 + doctor 真实输出逐字节稳定（DB 主体/旁路由 GOLDEN 覆盖）
        import gc as _gc

        _gc.collect()

        def _no_db(snapshot):
            return {
                key: value for key, value in snapshot.items()
                if not key.startswith("topicdock.db")
            }

        before = _no_db(_m6_lenient_snapshot(store))
        code, first_raw = run_cli(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        code, second_raw = run_cli(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(second_raw, first_raw)
        _gc.collect()
        self.assertEqual(_no_db(_m6_lenient_snapshot(store)), before)

    # ---- 台账一致 0 写入 / 差异以台账回填（U-3） ----

    def test_sync_table_zero_write_then_backfills(self):
        store = self._peer("sync")
        saved = self._save_k(store, "sync-knowledge")
        self._export(store, self.tmp_root / "k6b-sync-pkg")
        code, _ = run_cli_json(
            ["k", "delete", "sync-knowledge", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)

        original = topicdock.upsert_tombstone_row
        calls = {"n": 0}

        def counting(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        with mock.patch.object(topicdock, "upsert_tombstone_row", counting):
            code, _ = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(calls["n"], 0)

        conn = _connect(store)
        try:
            conn.execute("DELETE FROM knowledge_tombstones")
            conn.commit()
        finally:
            conn.close()
        code, _ = run_cli_json(["k", "list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0)
        conn = _connect(store)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM knowledge_tombstones WHERE uid=?",
                (saved["k_uid"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    # ---- doctor --rebuild 先收敛；卡住态保护集防复活防误删 ----

    def test_doctor_rebuild_converges_committed_journal_first(self):
        store = self._peer("rebuild-converge")
        saved = self._save_k(store, "rb-knowledge")
        self._export(store, self.tmp_root / "k6b-rb")
        payload, ids = self._k_delete_journal(store, ["rb-knowledge"])
        self._write_journal(store, payload)
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM knowledge_docs WHERE k_uid=?", (ids[0],))
            conn.commit()
        finally:
            conn.close()

        code, data = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertFalse(_m6_pending_path(store).exists())
        names = {check["name"] for check in data["checks"]}
        self.assertIn("tombstone_pending", names)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_slug='rb-knowledge'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 0)
        self.assertFalse(
            (Path(store) / "knowledge" / "rb-knowledge.md").exists()
        )
        self.assertIn(saved["k_uid"], json.loads(
            (Path(store) / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )["tombstones"])

    def test_stuck_rebuild_protects_suppressed_topic_then_abort_restores(self):
        store = self._peer("rebuild-protect")
        code, data = run_save(
            store, _join_topic_payload("rb-topic"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        entry = self._topic_entry(store, "rb-topic")
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "delete",
                "topic_ids": ["rb-topic"],
                "ledger": {"rb-topic": entry},
                "expected_ledger_sha": "MISSING",
                "target_ledger_sha": topicdock.sha256_text(
                    topicdock.serialize_tombstones_ledger({"rb-topic": entry})
                ),
                "deferred": [
                    {"path": "topics/rb-topic.md", "expected_sha": "b" * 64}
                ],
            },
        )
        code, data = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(_m6_pending_path(store).exists())
        topic_md = Path(store) / "topics" / "rb-topic.md"
        self.assertTrue(topic_md.is_file())
        hops = list((Path(store) / "hops").glob("hop-*.md"))
        self.assertTrue(hops)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM topics WHERE topic_id='rb-topic'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 0)

        code, aborted = run_cli_json(
            ["doctor", "--pending", "abort", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, aborted)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM topics WHERE topic_id='rb-topic'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)

    # ---- 卡住态步骤②定向冻结：journal 声明路径的 md 逐字节冻结 ----

    def test_stuck_journal_freezes_declared_knowledge_md(self):
        store = self._peer("freeze-k")
        self._save_k(store, "fz-k-alive")
        self._save_k(store, "fz-k-gone")
        journal, ids = self._k_delete_journal(store, ["fz-k-alive", "fz-k-gone"])
        self._write_journal(store, journal)
        # 混合态：核心表 COUNT == 1/2 → 合法日志仍卡住，不被自动收敛
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM knowledge_docs WHERE k_uid=?", (ids[1],))
            conn.commit()
        finally:
            conn.close()
        alive_md = Path(store) / "knowledge" / "fz-k-alive.md"
        alive_md.write_text("第三方篡改知识正文", encoding="utf-8")
        tampered = alive_md.read_bytes()

        code, data = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(_m6_pending_path(store).is_file())
        # 未被 krev 还原、未被重写、未被隔离为 .corrupt
        self.assertEqual(alive_md.read_bytes(), tampered)
        self.assertEqual(
            list((Path(store) / "knowledge").glob("fz-k-alive-*.md.corrupt")),
            [],
        )
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?", (ids[0],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)
        # 守卫：库确处卡住态（写族仍冻结）
        code, result = run_cli_json(
            ["k", "save", "--json-file", str(self._payload_file({})),
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)

    def test_stuck_journal_freezes_declared_topic_md(self):
        store = self._peer("freeze-t")
        for topic_id in ("fz-t-alive", "fz-t-gone"):
            code, data = run_save(
                store, _join_topic_payload(topic_id), self.tmp_root
            )
            self.assertEqual(code, 0, data)
        ledger = {
            topic_id: self._topic_entry(store, topic_id)
            for topic_id in ("fz-t-alive", "fz-t-gone")
        }
        self._write_journal(
            store,
            {
                "v": 2,
                "op": "delete",
                "topic_ids": ["fz-t-alive", "fz-t-gone"],
                "ledger": ledger,
                "expected_ledger_sha": "MISSING",
                "target_ledger_sha": topicdock.sha256_text(
                    topicdock.serialize_tombstones_ledger(ledger)
                ),
                "deferred": [
                    {
                        "path": f"topics/{topic_id}.md",
                        "expected_sha": topicdock.file_sha256(
                            Path(store) / "topics" / f"{topic_id}.md"
                        ),
                    }
                    for topic_id in ("fz-t-alive", "fz-t-gone")
                ],
            },
        )
        # 混合态：核心表 COUNT == 1/2 → 合法日志仍卡住
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM topics WHERE topic_id='fz-t-gone'")
            conn.commit()
        finally:
            conn.close()
        alive_md = Path(store) / "topics" / "fz-t-alive.md"
        alive_md.write_text("第三方篡改主题正文", encoding="utf-8")
        tampered = alive_md.read_bytes()
        hops_before = {
            path.name: path.read_bytes()
            for path in (Path(store) / "hops").glob("hop-*.md")
        }

        code, data = run_cli_json(["list", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, data)
        self.assertTrue(_m6_pending_path(store).is_file())
        # 未被重放覆写、未被级联删除
        self.assertEqual(alive_md.read_bytes(), tampered)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM topics WHERE topic_id='fz-t-alive'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)
        # hop 链逐字节无损
        self.assertEqual(
            {
                path.name: path.read_bytes()
                for path in (Path(store) / "hops").glob("hop-*.md")
            },
            hops_before,
        )
        # 守卫：库确处卡住态（写族仍冻结）
        code, result = run_cli_json(
            ["delete", "fz-t-alive", "--yes",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)

    # ---- 卡住态九命令写族 exit 7（含 --dry-run） ----

    def test_stuck_state_write_family_all_exit_7(self):
        store = self._peer("write-family")
        self._save_k(store, "wf-knowledge")
        self._write_journal_bytes(store, b"{broken")
        payload = self._payload_file({})
        out = self.tmp_root / "wf-export"
        pkg = self.tmp_root / "k6b-wf-pkg"
        import gc as _gc

        _gc.collect()
        before = {
            key: value
            for key, value in _m6_lenient_snapshot(store).items()
            if not key.startswith("topicdock.db")
        }
        argv_list = [
            ["save", "--json-file", str(payload)],
            ["k", "save", "--json-file", str(payload)],
            ["merge", "a", "b"],
            ["delete", "1", "--dry-run"],
            ["k", "delete", "1", "--dry-run"],
            ["k", "merge", "a", "b"],
            ["export", "--out", str(out)],
            ["import", "--from", str(pkg)],
            ["undo"],
        ]
        for argv in argv_list:
            code, result = run_cli_json(
                [*argv, "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 7, (argv, result))
            self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(_m6_pending_path(store).exists())
        self.assertTrue(
            (Path(store) / "knowledge" / "wf-knowledge.md").is_file()
        )
        _gc.collect()
        after = {
            key: value
            for key, value in _m6_lenient_snapshot(store).items()
            if not key.startswith("topicdock.db")
        }
        self.assertEqual(after, before)


# ---------- M6-r4：A-strict 非法日志矩阵、WAL 只读探针与隔离失败失败关闭 ----------


class TestM6R4AStrictAndIsolation(TopicDockTestCase):
    """R3-01/02/03/04 与 design §2.2 QS-K6b / §5.1 r4 矩阵。"""

    def _peer(self, name):
        path = self.tmp_root / f"r4-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save_k(self, store, slug):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _export(self, store, out):
        code, data = run_cli_json(
            ["export", "--out", str(out), "--format", "bagit",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        return data

    def _journal(self, store):
        return Path(store) / ".topicdock-tombstone-pending.json"

    def _write(self, store, payload):
        self._journal(store).write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _write_bytes(self, store, data: bytes):
        self._journal(store).write_bytes(data)

    def _row(self, store, slug):
        conn = _connect(store)
        try:
            return conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug=?", (slug,)
            ).fetchone()
        finally:
            conn.close()

    def _set_committed(self, store, uid):
        conn = _connect(store)
        try:
            conn.execute("DELETE FROM knowledge_docs WHERE k_uid=?", (uid,))
            conn.commit()
        finally:
            conn.close()

    def _knowledge_entry(self, store, saved):
        doc = topicdock.parse_knowledge_md(
            (Path(store) / "knowledge" / f"{saved['k_slug']}.md").read_text(
                encoding="utf-8"
            )
        )
        return {
            "kind": "knowledge",
            "slug": saved["k_slug"],
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": int(doc.rev_seq),
            "last_rev_oid": str(doc.head_rev_oid),
            "covered_oids": topicdock._covered_oids_for_doc(doc),
            "absorbed_uids": [],
            "merged_into_uid": "",
        }

    def _valid_k_delete_journal(self, store, saved, *, extra_deferred=()):
        entry = self._knowledge_entry(store, saved)
        ledger = {saved["k_uid"]: entry}
        md_path = Path(store) / "knowledge" / f"{saved['k_slug']}.md"
        deferred = [
            {
                "path": f"knowledge/{saved['k_slug']}.md",
                "expected_sha": topicdock.file_sha256(md_path),
            },
            *extra_deferred,
        ]
        return {
            "v": 2,
            "op": "k_delete",
            "deleted_uids": [saved["k_uid"]],
            "ledger": ledger,
            "expected_ledger_sha": topicdock.file_sha256(
                Path(store) / "tombstones" / "index.json"
            ),
            "target_ledger_sha": topicdock.sha256_text(
                topicdock.serialize_tombstones_ledger(ledger)
            ),
            "deferred": deferred,
        }

    def _schema_invalid_journal(self, store, saved):
        payload = self._valid_k_delete_journal(store, saved)
        payload.pop("target_ledger_sha")  # 缺必填键 → schema 非法
        return payload

    def _snapshot(self, store):
        import gc as _gc

        _gc.collect()
        return {
            key: value
            for key, value in _m6_lenient_snapshot(store).items()
            if not key.startswith("topicdock.db")
        }

    # ---- 非法日志 × {DB 完好, 仅 FTS 受损, DB 缺失, DB 核心损坏} × 命令矩阵 ----

    def test_invalid_log_command_matrix(self):
        original_fts = topicdock._FTS5_AVAILABLE
        try:
            for journal_kind in ("syntax", "schema"):
                for db_kind in ("healthy", "fts", "missing", "core"):
                    with self.subTest(journal=journal_kind, db=db_kind):
                        topicdock._FTS5_AVAILABLE = original_fts
                        store = self._peer(f"{journal_kind}-{db_kind}")
                        saved = self._save_k(store, "r4-matrix")
                        self._export(
                            store, self.tmp_root / f"r4-{journal_kind}-{db_kind}-pkg"
                        )
                        if journal_kind == "syntax":
                            self._write_bytes(store, b"{broken")
                        else:
                            self._write(
                                store, self._schema_invalid_journal(store, saved)
                            )
                        db_path = Path(store) / "topicdock.db"
                        if db_kind == "missing":
                            for suffix in ("", "-wal", "-shm"):
                                path = Path(store) / f"topicdock.db{suffix}"
                                if path.exists():
                                    path.unlink()
                        elif db_kind == "core":
                            for suffix in ("-wal", "-shm"):
                                path = Path(store) / f"topicdock.db{suffix}"
                                if path.exists():
                                    path.unlink()
                            db_path.write_bytes(b"not a sqlite database")
                        elif db_kind == "fts":
                            topicdock._FTS5_AVAILABLE = False

                        degraded = db_kind in ("missing", "core")
                        for argv, want in (
                            (["k", "list"], 7 if degraded else 0),
                            (["doctor"], 7 if degraded else 0),
                            (["doctor", "--rebuild"], 7),
                        ):
                            code, result = run_cli_json(
                                [*argv, "--store-dir", str(store), "--json"]
                            )
                            self.assertEqual(code, want, (argv, db_kind, result))
                            self.assertTrue(self._journal(store).is_file())

                        code, status = run_cli_json(
                            ["doctor", "--pending", "status",
                             "--store-dir", str(store), "--json"]
                        )
                        self.assertEqual(code, 0, status)
                        self.assertFalse(status["schema_ok"])
                        self.assertTrue(self._journal(store).is_file())
                        if journal_kind == "schema":
                            hints = status["observed_hints"]
                            self.assertEqual(hints["op"], "k_delete")
                            self.assertIn(saved["k_uid"], hints["deleted_uids"])
                            self.assertIn(saved["k_uid"], hints["ledger_uids"])
                        else:
                            self.assertNotIn("observed_hints", status)

                        code, aborted = run_cli_json(
                            ["doctor", "--pending", "abort", "--yes",
                             "--store-dir", str(store), "--json"]
                        )
                        self.assertEqual(code, 0, aborted)
                        self.assertTrue(aborted["applied"])
                        self.assertFalse(self._journal(store).exists())
                        archived = self._journal(store).with_name(
                            self._journal(store).name + ".corrupt"
                        )
                        self.assertTrue(archived.is_file())

                        code, _ = run_cli_json(
                            ["k", "list", "--store-dir", str(store), "--json"]
                        )
                        self.assertEqual(code, 0)
        finally:
            topicdock._FTS5_AVAILABLE = original_fts

    # ---- WAL 模式下 mode=ro 只读探针 ----

    def test_status_probe_reads_wal_in_read_only_mode(self):
        store = self._peer("wal")
        saved = self._save_k(store, "wal-knowledge")
        self._export(store, self.tmp_root / "r4-wal-pkg")
        payload = self._valid_k_delete_journal(store, saved)
        self._write(store, payload)
        db_path = Path(store) / "topicdock.db"
        writer = sqlite3.connect(str(db_path))
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(
                "DELETE FROM knowledge_docs WHERE k_uid=?", (saved["k_uid"],)
            )
            writer.commit()  # 行删除仅存在于 WAL，主库尚未 checkpoint
            self.assertTrue((Path(store) / "topicdock.db-wal").exists())
            code, status = run_cli_json(
                ["doctor", "--pending", "status",
                 "--store-dir", str(store), "--json"]
            )
            self.assertEqual(code, 0, status)
            self.assertTrue(status["schema_ok"])
            self.assertEqual(status["db_state"], "committed")
        finally:
            writer.close()

    # ---- 合法 v2 日志 status 探针零写盘 ----

    def test_status_on_valid_log_is_zero_write(self):
        store = self._peer("status-valid")
        saved = self._save_k(store, "valid-status")
        self._export(store, self.tmp_root / "r4-valid-pkg")
        payload = self._valid_k_delete_journal(store, saved)
        self._write(store, payload)
        self._set_committed(store, saved["k_uid"])
        before = _m6_lenient_snapshot(store)
        code, status = run_cli_json(
            ["doctor", "--pending", "status", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, status)
        self.assertTrue(status["schema_ok"])
        self.assertEqual(status["db_state"], "committed")
        self.assertEqual(_m6_lenient_snapshot(store), before)

    # ---- committed k_delete + schema 非法 + doctor --rebuild：exit 7 / 0 写 / 0 复活 ----

    def test_schema_invalid_committed_rebuild_fails_closed_without_revival(self):
        store = self._peer("astrict-rebuild")
        saved = self._save_k(store, "astrict-knowledge")
        self._export(store, self.tmp_root / "r4-astrict-pkg")
        self._write(store, self._schema_invalid_journal(store, saved))
        self._set_committed(store, saved["k_uid"])
        before = self._snapshot(store)
        code, result = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(self._snapshot(store), before)
        self.assertIsNone(self._row(store, "astrict-knowledge"))

    # ---- U-3：import 空传播计划更新台账后崩溃 → 台账回填 DB ----

    def test_import_ledger_sync_backfill_after_crash(self):
        source = self._peer("u3-src")
        target = self._peer("u3-dst")
        saved = self._save_k(source, "u3-knowledge")
        pkg = self.tmp_root / "r4-u3-pkg"
        self._export(source, pkg)
        ledger_path = Path(pkg) / "data" / "tombstones" / "index.json"
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        ledger["tombstones"][saved["k_uid"]] = self._knowledge_entry(source, saved)
        ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
        manifest = Path(pkg) / "manifest-sha256.txt"
        digest = hashlib.sha256(
            (Path(pkg) / "data/tombstones/index.json").read_bytes()
        ).hexdigest()
        lines = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            _old, rel = line.split(None, 1)
            lines.append(
                f"{digest}  data/tombstones/index.json"
                if rel.strip() == "data/tombstones/index.json"
                else line
            )
        manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with mock.patch.object(
            topicdock, "upsert_tombstone_row",
            side_effect=RuntimeError("injected"),
        ):
            code, result = run_cli_json(
                ["import", "--from", str(pkg),
                 "--store-dir", str(target), "--json"]
            )
        self.assertNotEqual(code, 0)
        # 空传播计划 → 无 journal；台账已落盘、DB 表未写
        self.assertFalse(self._journal(target).exists())
        written = json.loads(
            (Path(target) / "tombstones" / "index.json").read_text(
                encoding="utf-8"
            )
        )["tombstones"]
        self.assertIn(saved["k_uid"], written)
        conn = _connect(target)
        try:
            missing = conn.execute(
                "SELECT COUNT(*) FROM knowledge_tombstones WHERE uid=?",
                (saved["k_uid"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(missing, 0)

        code, _ = run_cli_json(["k", "list", "--store-dir", str(target), "--json"])
        self.assertEqual(code, 0)
        conn = _connect(target)
        try:
            backfilled = conn.execute(
                "SELECT COUNT(*) FROM knowledge_tombstones WHERE uid=?",
                (saved["k_uid"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(backfilled, 1)

    # ---- deferred krev 指纹失配：跳过并报告（不隔离不删除） ----

    def test_deferred_krev_mismatch_is_skipped(self):
        store = self._peer("krev")
        saved = self._save_k(store, "krev-knowledge")
        self._export(store, self.tmp_root / "r4-krev-pkg")
        krev_dir = Path(store) / "k_revs"
        krev_dir.mkdir(parents=True, exist_ok=True)
        krev = krev_dir / "krev-aaaaaaaaaaaaaaaa.md"
        krev.write_text("buffer-bytes", encoding="utf-8")
        payload = self._valid_k_delete_journal(
            store,
            saved,
            extra_deferred=[
                {
                    "path": "k_revs/krev-aaaaaaaaaaaaaaaa.md",
                    "expected_sha": "b" * 64,
                }
            ],
        )
        self._write(store, payload)
        self._set_committed(store, saved["k_uid"])
        ctx = topicdock.StoreContext(Path(store))
        outcome = topicdock._consume_tombstone_pending(ctx)
        self.assertEqual(outcome["status"], "converged", outcome)
        self.assertFalse(self._journal(store).exists())
        self.assertTrue(krev.is_file())
        self.assertEqual(krev.read_text(encoding="utf-8"), "buffer-bytes")
        self.assertFalse(
            (Path(store) / "knowledge" / "krev-knowledge.md").exists()
        )

    # ---- R3-01：隔离失败（rename OSError）三处均 fail-closed ----

    def _failing_rename_for(self, target_path):
        real_rename = Path.rename

        def failing(path, *args, **kwargs):
            if Path(path) == Path(target_path):
                raise OSError("injected rename failure")
            return real_rename(path, *args, **kwargs)

        return failing

    def test_merge_third_party_quarantine_failure_keeps_journal_and_draft(self):
        store = self._peer("iso-merge")
        src = self._save_k(store, "iso-src")
        dst = self._save_k(store, "iso-dst")
        self._export(store, self.tmp_root / "r4-iso-merge-pkg")
        dst_md = Path(store) / "knowledge" / "iso-dst.md"
        original = dst_md.read_text(encoding="utf-8")
        self._write(
            store,
            {
                "v": 2,
                "op": "k_merge",
                "dst_k_uid": dst["k_uid"],
                "dst_slug": "iso-dst",
                "new_rev_oid": _m_oid("iso-never"),
                "old_dst_md_path": "knowledge/iso-dst.md",
                "old_dst_md": original,
                "old_dst_md_sha": topicdock.file_sha256(dst_md),
                "new_dst_md_sha": topicdock.sha256_text("iso merged"),
                "new_krev_path": "k_revs/krev-bbbbbbbbbbbbbbbb.md",
                "created_krev": False,
                "new_krev_sha": "b" * 64,
                "deleted_uids": [src["k_uid"]],
                "ledger": {},
                "deferred": [],
            },
        )
        dst_md.write_text("iso third party draft", encoding="utf-8")
        with mock.patch.object(Path, "rename", self._failing_rename_for(dst_md)):
            code, result = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 0, result)
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(
            dst_md.read_text(encoding="utf-8"), "iso third party draft"
        )
        self.assertTrue((Path(store) / "knowledge" / "iso-src.md").is_file())

    def test_consume_deferred_quarantine_failure_keeps_journal_and_draft(self):
        store = self._peer("iso-deferred")
        saved = self._save_k(store, "iso-deferred")
        self._export(store, self.tmp_root / "r4-iso-deferred-pkg")
        md_path = Path(store) / "knowledge" / "iso-deferred.md"
        payload = self._valid_k_delete_journal(store, saved)
        self._write(store, payload)
        md_path.write_text("deferred third party draft", encoding="utf-8")
        self._set_committed(store, saved["k_uid"])
        with mock.patch.object(Path, "rename", self._failing_rename_for(md_path)):
            code, result = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 0, result)
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(
            md_path.read_text(encoding="utf-8"), "deferred third party draft"
        )

    def test_forward_quarantine_failure_keeps_journal_and_draft(self):
        store = self._peer("iso-forward")
        saved = self._save_k(store, "iso-forward")
        self._export(store, self.tmp_root / "r4-iso-forward-pkg")
        md_path = Path(store) / "knowledge" / "iso-forward.md"
        payload = self._valid_k_delete_journal(store, saved)
        self._write(store, payload)
        md_path.write_text("forward third party draft", encoding="utf-8")
        self._set_committed(store, saved["k_uid"])
        with mock.patch.object(Path, "rename", self._failing_rename_for(md_path)):
            code, result = run_cli_json(
                ["doctor", "--pending", "forward",
                 "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(
            md_path.read_text(encoding="utf-8"), "forward third party draft"
        )
        self.assertFalse((Path(store) / "tombstones" / "index.json").exists())

    # ---- R3-03：import 主题 md 命中而 hop 失配 → 二者原字节不变、转卡住 ----

    def test_import_topic_md_ok_but_hop_mismatch_keeps_both_untouched(self):
        store = self._peer("import-hop")
        code, data = run_save(
            store, _join_topic_payload("r4-import-topic"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        topic_md = Path(store) / "topics" / "r4-import-topic.md"
        hop = sorted((Path(store) / "hops").glob("hop-*.md"))[0]
        topic_bytes = topic_md.read_bytes()
        hop_bytes = hop.read_bytes()
        fake_uid = "d" * 32
        entry = {
            "kind": "knowledge",
            "slug": "whatever",
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 1,
            "last_rev_oid": "v1:" + "d" * 64,
            "covered_oids": ["v1:" + "d" * 64],
            "absorbed_uids": [],
            "merged_into_uid": "",
        }
        self._write(
            store,
            {
                "v": 2,
                "op": "import_propagate",
                "ledger": {fake_uid: entry},
                "expected_ledger_sha": "MISSING",
                "target_ledger_sha": topicdock.sha256_text(
                    topicdock.serialize_tombstones_ledger({fake_uid: entry})
                ),
                "plan": [
                    {
                        "kind": "topic",
                        "topic_id": "r4-import-topic",
                        "action": "delete_topic",
                        "md_path": "topics/r4-import-topic.md",
                        "expected_md_sha": topicdock.file_sha256(topic_md),
                        "dead_hops": [
                            {
                                "path": f"hops/{hop.name}",
                                "expected_sha": "e" * 64,
                            }
                        ],
                    }
                ],
            },
        )
        code, result = run_cli_json(
            ["k", "list", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, result)
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(topic_md.read_bytes(), topic_bytes)
        self.assertEqual(hop.read_bytes(), hop_bytes)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM topics WHERE topic_id='r4-import-topic'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 1)

    # ---- A2：abort 预览对非法日志明示后果；abort --yes 抛错附 archived ----

    def test_abort_preview_warns_for_invalid_log(self):
        store = self._peer("abort-warn")
        saved = self._save_k(store, "abort-warn")
        self._write(store, self._schema_invalid_journal(store, saved))
        code, preview = run_cli_json(
            ["doctor", "--pending", "abort",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        self.assertFalse(preview["applied"])
        warning = preview["warning"]
        self.assertIn("td doctor --pending status", warning)
        self.assertIn("observed_hints", warning)
        self.assertIn("重新纳管", warning)
        self.assertIn("td k delete", warning)
        self.assertIn(preview["observed_hints"]["op"], ("k_delete",))
        self.assertTrue(self._journal(store).is_file())

    def test_abort_yes_error_attaches_archived_name(self):
        store = self._peer("abort-err")
        saved = self._save_k(store, "abort-err")
        self._write(store, self._schema_invalid_journal(store, saved))
        with mock.patch.object(
            topicdock, "ensure_store_healthy",
            side_effect=topicdock.InvalidInput("injected ensure failure"),
        ):
            code, result = run_cli_json(
                ["doctor", "--pending", "abort", "--yes",
                 "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 7, result)
        self.assertEqual(result["status"], "INVALID_INPUT")
        self.assertIn("archived", result)
        self.assertTrue(result["archived"].endswith(".corrupt"))
        self.assertTrue(
            self._journal(store).with_name(result["archived"]).is_file()
        )
        self.assertFalse(self._journal(store).exists())

    def test_abort_yes_unsupported_schema_error_includes_archived(self):
        # 直接调用：异常类型仍为 UnsupportedSchemaVersion，详情含归档名
        store = self._peer("abort-schema")
        saved = self._save_k(store, "abort-schema")
        self._write(store, self._schema_invalid_journal(store, saved))
        ctx = topicdock.StoreContext(Path(store))
        archived = self._journal(store).with_name(
            self._journal(store).name + ".corrupt"
        )
        with mock.patch.object(
            topicdock, "ensure_store_healthy",
            side_effect=topicdock.UnsupportedSchemaVersion("db schema_version=2"),
        ):
            with self.assertRaises(topicdock.UnsupportedSchemaVersion) as caught:
                topicdock.doctor_pending_action(ctx, "abort", True)
        self.assertIn(archived.name, str(caught.exception))
        self.assertEqual(getattr(caught.exception, "archived", None), archived.name)
        self.assertTrue(archived.is_file())
        self.assertFalse(self._journal(store).exists())

        # CLI：exit 6 版本门禁语义不变，--json error 含归档名
        store2 = self._peer("abort-schema-cli")
        saved2 = self._save_k(store2, "abort-schema-cli")
        self._write(store2, self._schema_invalid_journal(store2, saved2))
        with mock.patch.object(
            topicdock, "ensure_store_healthy",
            side_effect=topicdock.UnsupportedSchemaVersion("db schema_version=2"),
        ):
            code, result = run_cli_json(
                ["doctor", "--pending", "abort", "--yes",
                 "--store-dir", str(store2), "--json"]
            )
        self.assertEqual(code, 6, result)
        self.assertEqual(result["status"], "UNSUPPORTED_SCHEMA_VERSION")
        self.assertIn(".topicdock-tombstone-pending.json.corrupt", result["error"])
        self.assertFalse(self._journal(store2).exists())


# ---------- M6-r4：A1 派生索引故障不误触冷重建 + R3-04 解析失败仍受保护 ----------


class TestM6R4A1AndProtectedPaths(TopicDockTestCase):
    def _peer(self, name):
        path = self.tmp_root / f"r4b-{name}"
        code, data = run_cli_json(
            ["init", "--scope", "local", "--path", str(path), "--json"]
        )
        self.assertEqual(code, 0, data)
        return path

    def _save_k(self, store, slug):
        code, data = _run_k_save(store, _k_save_payload(slug=slug), self.tmp_root)
        self.assertEqual(code, 0, data)
        return data

    def _journal(self, store):
        return Path(store) / ".topicdock-tombstone-pending.json"

    def _entry_for(self, store, saved):
        doc = topicdock.parse_knowledge_md(
            (Path(store) / "knowledge" / f"{saved['k_slug']}.md").read_text(
                encoding="utf-8"
            )
        )
        return {
            "kind": "knowledge",
            "slug": saved["k_slug"],
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": int(doc.rev_seq),
            "last_rev_oid": str(doc.head_rev_oid),
            "covered_oids": topicdock._covered_oids_for_doc(doc),
            "absorbed_uids": [],
            "merged_into_uid": "",
        }

    def test_index_database_error_does_not_trigger_rebuild_when_stuck(self):
        store = self._peer("a1")
        first = self._save_k(store, "a1-a")
        second = self._save_k(store, "a1-b")
        ledger = {
            first["k_uid"]: self._entry_for(store, first),
            second["k_uid"]: self._entry_for(store, second),
        }
        self._journal(store).write_text(
            json.dumps(
                {
                    "v": 2,
                    "op": "k_delete",
                    "deleted_uids": [first["k_uid"], second["k_uid"]],
                    "ledger": ledger,
                    "expected_ledger_sha": "MISSING",
                    "target_ledger_sha": topicdock.sha256_text(
                        topicdock.serialize_tombstones_ledger(ledger)
                    ),
                    "deferred": [],
                }
            ),
            encoding="utf-8",
        )
        conn = _connect(store)
        try:
            conn.execute(
                "DELETE FROM knowledge_docs WHERE k_uid=?", (second["k_uid"],)
            )
            conn.commit()
        finally:
            conn.close()

        def _no_rebuild(*args, **kwargs):
            raise AssertionError("rebuild must not run under A1")

        with mock.patch.object(
            topicdock, "ensure_match_index",
            side_effect=sqlite3.DatabaseError("injected index failure"),
        ), mock.patch.object(topicdock, "rebuild_db_from_markdown", _no_rebuild):
            code, result = run_cli_json(
                ["k", "list", "--store-dir", str(store), "--json"]
            )
        self.assertEqual(code, 0, result)
        self.assertTrue(self._journal(store).is_file())

    def test_suppressed_topic_with_corrupt_md_and_dead_hops_protected(self):
        store = self._peer("r304")
        code, data = run_save(
            store, _join_topic_payload("r304-topic"), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        topic_md = Path(store) / "topics" / "r304-topic.md"
        hop = sorted((Path(store) / "hops").glob("hop-*.md"))[0]
        hop_bytes = hop.read_bytes()
        ctx = topicdock.StoreContext(Path(store))
        reachable = topicdock._reachable_hops(ctx, "H001")
        covered = [
            topicdock.compute_hop_oid(loaded.hop)
            for loaded in (reachable or {}).values()
        ]
        entry = {
            "kind": "topic",
            "slug": "r304-topic",
            "deleted_at": "2026-01-01T00:00:00Z",
            "max_rev_seq": 0,
            "last_rev_oid": covered[0] if covered else "",
            "covered_oids": covered,
            "absorbed_uids": [],
            "merged_into_uid": "",
        }
        self._journal(store).write_text(
            json.dumps(
                {
                    "v": 2,
                    "op": "delete",
                    "topic_ids": ["r304-topic"],
                    "ledger": {"r304-topic": entry},
                    "expected_ledger_sha": "MISSING",
                    "target_ledger_sha": topicdock.sha256_text(
                        topicdock.serialize_tombstones_ledger(
                            {"r304-topic": entry}
                        )
                    ),
                    "deferred": [
                        {
                            "path": "topics/r304-topic.md",
                            "expected_sha": "f" * 64,
                        },
                        {
                            "path": f"hops/{hop.name}",
                            "expected_sha": topicdock.file_sha256(hop),
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        topic_md.write_text("corrupt third party topic", encoding="utf-8")
        code, data = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(self._journal(store).is_file())
        self.assertEqual(
            topic_md.read_text(encoding="utf-8"), "corrupt third party topic"
        )
        self.assertEqual(hop.read_bytes(), hop_bytes)
        conn = _connect(store)
        try:
            alive = conn.execute(
                "SELECT COUNT(*) FROM topics WHERE topic_id='r304-topic'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(alive, 0)


# ---------- M1：sec_id/role 引擎侧硬校验（原始值 fullmatch，fail-fast 零写盘） ----------

_MISSING = object()


class TestKnowledgeSecIdRoleHardValidation(TopicDockTestCase):
    """sec_id/role 不合规（空串/空白/非 ASCII/尾随换行/None）一律 INVALID_INPUT
    exit 7，且在任何落盘（含 allocate_hop_id）之前 fail-fast 零写盘。"""

    def _store_snapshot(self, store) -> dict:
        root = Path(store)
        files = {}
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.name.startswith("topicdock.db"):
                continue  # sqlite 可写 WAL/journal；语义等价另用 dump_tables
            if path.name == ".topicdock.lock":
                continue  # 锁文件为进程内空文件（_m6_lenient_snapshot 同约定）
            files[str(path.relative_to(root))] = path.read_bytes()
        return files

    def _assert_invalid_zero_write(self, store, before, code, data):
        self.assertEqual(code, 7)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertEqual(self._store_snapshot(store), before)

    def test_k_save_rejects_bad_roles_zero_write(self):
        role_cases = (
            ("missing", _MISSING),
            ("empty", ""),
            ("none", None),
            ("space", "mental model"),
            ("cjk", "心智模型"),
            ("trailing-newline", "mechanism\n"),
        )
        for label, role in role_cases:
            with self.subTest(role=label):
                store = make_store()
                before = self._store_snapshot(store)
                section = _k_section_payload()
                if role is _MISSING:
                    section.pop("role")
                else:
                    section["role"] = role
                payload = _k_save_payload(sections=[section])
                code, data = _run_k_save(store, payload, self.tmp_root)
                self._assert_invalid_zero_write(store, before, code, data)

    def test_k_save_rejects_bad_sec_ids_zero_write(self):
        sec_id_cases = (
            ("hyphen", "S-1"),
            ("space", "S 1"),
            ("none", None),
            ("trailing-newline", "S1\n"),
        )
        for label, sec_id in sec_id_cases:
            with self.subTest(sec_id=label):
                store = make_store()
                before = self._store_snapshot(store)
                payload = _k_save_payload(
                    sections=[_k_section_payload(sec_id=sec_id)]
                )
                code, data = _run_k_save(store, payload, self.tmp_root)
                self._assert_invalid_zero_write(store, before, code, data)

    def test_upsert_section_rejects_bad_roles_zero_write(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0, first)
        md_path = _knowledge_md_path(store, "joint-knowledge")
        md_before = md_path.read_bytes()
        role_cases = (
            ("missing", _MISSING),
            ("empty", ""),
            ("none", None),
            ("space", "mental model"),
            ("cjk", "心智模型"),
            ("trailing-newline", "mechanism\n"),
        )
        for label, role in role_cases:
            with self.subTest(role=label):
                before = self._store_snapshot(store)
                section = _k_section_payload(sec_id="S3")
                if role is _MISSING:
                    section.pop("role")
                else:
                    section["role"] = role
                revision = _k_revision_payload(
                    "joint-knowledge", first["k_uid"],
                    first["head_rev_oid"], first["base_sha"],
                    upsert_section=section,
                )
                code, data = _run_k_save(store, revision, self.tmp_root)
                self._assert_invalid_zero_write(store, before, code, data)
        self.assertEqual(md_path.read_bytes(), md_before)

    def test_upsert_section_rejects_bad_sec_ids_zero_write(self):
        store = make_store()
        code, first = _run_k_save(store, _k_save_payload(), self.tmp_root)
        self.assertEqual(code, 0, first)
        md_path = _knowledge_md_path(store, "joint-knowledge")
        md_before = md_path.read_bytes()
        sec_id_cases = (
            ("hyphen", "S-1"),
            ("space", "S 1"),
            ("none", None),
            ("trailing-newline", "S1\n"),
        )
        for label, sec_id in sec_id_cases:
            with self.subTest(sec_id=label):
                before = self._store_snapshot(store)
                revision = _k_revision_payload(
                    "joint-knowledge", first["k_uid"],
                    first["head_rev_oid"], first["base_sha"],
                    upsert_section=_k_section_payload(sec_id=sec_id),
                )
                code, data = _run_k_save(store, revision, self.tmp_root)
                self._assert_invalid_zero_write(store, before, code, data)
        self.assertEqual(md_path.read_bytes(), md_before)

    def test_joint_save_rejects_bad_knowledge_before_allocate(self):
        joint_cases = (
            ("bad-role", {"role": "mental model"}),
            ("bad-sec-id", {"sec_id": "S-1"}),
        )
        for label, override in joint_cases:
            with self.subTest(case=label):
                store = make_store()
                before = self._store_snapshot(store)
                section = _k_section_payload()
                section.update(override)
                payload = _join_topic_payload(
                    knowledge_mutations=[
                        _k_save_payload(sections=[section]),
                    ]
                )
                code, data = run_save(store, payload, self.tmp_root)
                self._assert_invalid_zero_write(store, before, code, data)
                # fail-fast 先于 allocate_hop_id：无任何 hop 分片落盘
                self.assertEqual(
                    list((Path(store) / "hops").glob("hop-*.md")), []
                )
                meta_path = Path(store) / ".topicdock-meta.json"
                meta_before = (
                    meta_path.read_bytes() if meta_path.is_file() else None
                )
                if meta_before is None:
                    self.assertFalse(meta_path.exists())
                self.assertEqual(
                    meta_path.read_bytes() if meta_path.is_file() else None,
                    meta_before,
                )

    # ---- 直调单元测试（L2 内核，防 str(None)→'None' 绕过回归） ----

    def test_validate_knowledge_doc_rejects_bad_sec_id(self):
        for bad in (None, 1, "", "S-1", "S 1", "S1\n", " sec"):
            with self.subTest(sec_id=bad):
                doc = _example_doc()
                doc.sections[0].sec_id = bad
                with self.assertRaises(topicdock.InvalidInput):
                    topicdock.validate_knowledge_doc(doc)

    def test_validate_knowledge_doc_rejects_bad_role(self):
        for bad in (None, 1, "", "mental model", "心智模型", "mechanism\n"):
            with self.subTest(role=bad):
                doc = _example_doc()
                doc.sections[0].role = bad
                with self.assertRaises(topicdock.InvalidInput):
                    topicdock.validate_knowledge_doc(doc)

    def test_section_from_payload_rejects_raw_sec_id(self):
        for bad in (None, 1, "", "S-1", "S 1", "S1\n", " sec"):
            with self.subTest(sec_id=bad):
                with self.assertRaises(topicdock.InvalidInput):
                    topicdock._knowledge_section_from_payload(
                        _k_section_payload(sec_id=bad)
                    )

    def test_section_from_payload_rejects_raw_role(self):
        for bad in (None, 1, "", "mental model", "心智模型", "mechanism\n"):
            with self.subTest(role=bad):
                with self.assertRaises(topicdock.InvalidInput):
                    topicdock._knowledge_section_from_payload(
                        _k_section_payload(role=bad)
                    )

    def test_section_from_payload_rejects_missing_role(self):
        payload = _k_section_payload()
        payload.pop("role")
        with self.assertRaises(topicdock.InvalidInput):
            topicdock._knowledge_section_from_payload(payload)


# ---------- M1：写路径关系护栏、merge 自环清理与 --amend 封板降级（C1 + C1a） ----------

_M1_DEAD_UID = "9" * 32


def _m1_relation(rel_type, target_uid, *, slug="", note=""):
    return {
        "type": rel_type,
        "target_slug": slug,
        "target_uid": target_uid,
        "note": note,
    }


def _m1_doc(slug, uid, *, relations=None, rev_seq=2):
    """直接落盘的存量文档（配合 `td doctor --rebuild` 模拟跨端导入/老文档）。"""
    doc = _example_doc()
    doc.k_uid = uid
    doc.k_slug = slug
    doc.rev_seq = rev_seq
    doc.absorbed_uids = []
    doc.relations = [dict(relation) for relation in (relations or [])]
    doc.head_rev_oid = topicdock.compute_krev_oid(doc)
    return doc


class TestM1WriteHygieneAndSealDegradation(TopicDockTestCase):
    """M1：写时关系护栏六查（C1）、merge 自环清理/链拒、--amend 封板降级（C1a）。"""

    def _create(self, store, slug, **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _current(self, store, slug):
        text = _knowledge_md_path(store, slug).read_text(encoding="utf-8")
        return topicdock.parse_knowledge_md(text), topicdock.sha256_text(text)

    def _revise(self, store, slug, *, relations=None, summary="M1 修订", amend=False):
        doc, sha = self._current(store, slug)
        patch = {"summary": summary}
        if relations is not None:
            patch["relations"] = list(relations)
        payload = _k_revision_payload(
            slug, doc.k_uid, doc.head_rev_oid, sha, amend=amend, patch_meta=patch
        )
        flags = ("--amend",) if amend else ()
        return _run_k_save(store, payload, self.tmp_root, *flags)

    def _seal(self, store, oids):
        (Path(store) / ".topicdock-published.json").write_text(
            json.dumps({"v": 1, "published_oids": sorted(oids)}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _merge(self, store, src, dst):
        return run_cli_json(
            ["k", "merge", src, dst, "--store-dir", str(store), "--json"]
        )

    # ---- 验收 1：L3 只读闭包辅助 ----

    def test_knowledge_target_uids_chain_cycle_and_baseline(self):
        store = make_store()
        live = self._create(store, "m1-closure-live")
        live_uid = live["k_uid"]
        conn = _connect(store)
        try:
            self.assertEqual(
                topicdock.knowledge_target_uids(conn, live_uid), [live_uid]
            )
            a, b = "a1" * 16, "b2" * 16
            conn.executemany(
                "INSERT OR REPLACE INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                [(a, b), (b, live_uid)],
            )
            conn.commit()
            targets = topicdock.knowledge_target_uids(conn, live_uid)
            self.assertEqual(targets[0], live_uid)
            self.assertEqual(set(targets), {live_uid, a, b})
            # 闭包链的中间节点自身不是存活目标
            self.assertEqual(topicdock.knowledge_target_uids(conn, a), [a])

            # 含环 knowledge_absorbed 图：环内成员均不存活 → 各自只返回自己
            d, e = "d4" * 16, "e5" * 16
            conn.executemany(
                "INSERT OR REPLACE INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                [(d, e), (e, d)],
            )
            conn.commit()
            self.assertEqual(topicdock.knowledge_target_uids(conn, d), [d])
            self.assertEqual(topicdock.knowledge_target_uids(conn, e), [e])
            self.assertEqual(
                set(topicdock.knowledge_target_uids(conn, live_uid)),
                {live_uid, a, b},
            )
        finally:
            conn.close()

    # ---- 验收 6 + Q2：merge 后闭包保留伴生、删除预览穿透闭包 ----

    def test_merge_preserves_absorbed_companion_and_delete_preview_sees_it(self):
        store = make_store()
        main = self._create(store, "m1-keep-main")
        src = self._create(store, "m1-keep-src")
        companion = self._create(
            store,
            "m1-keep-companion",
            relations=[
                _m1_relation(
                    "extends", src["k_uid"], slug="m1-keep-src", note="伴生"
                )
            ],
        )
        code, merged = self._merge(store, "m1-keep-src", "m1-keep-main")
        self.assertEqual(code, 0, merged)
        self.assertIn(src["k_uid"], merged["absorbed_uids"])

        conn = _connect(store)
        try:
            edge = conn.execute(
                "SELECT rel_type FROM knowledge_edges WHERE src_k_uid=?"
                " AND dst_k_uid=?",
                (companion["k_uid"], src["k_uid"]),
            ).fetchone()
            self.assertIsNotNone(edge)
            self.assertEqual(edge["rel_type"], "extends")
            targets = topicdock.knowledge_target_uids(conn, main["k_uid"])
            self.assertIn(main["k_uid"], targets)
            self.assertIn(src["k_uid"], targets)
        finally:
            conn.close()

        code, preview = run_cli_json(
            ["k", "delete", "1~2", "--dry-run",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, preview)
        main_item = next(
            entry for entry in preview["items"]
            if entry["k_slug"] == "m1-keep-main"
        )
        refs = main_item["referenced_by_knowledge"]
        self.assertEqual(
            [entry["k_slug"] for entry in refs], ["m1-keep-companion"]
        )

    # ---- 验收 5：`td k merge M C` 自环清理 ----

    def test_k_merge_clears_survivor_self_relations(self):
        store = make_store()
        src = self._create(store, "m1-loop-src")
        dst = self._create(
            store,
            "m1-loop-dst",
            relations=[
                _m1_relation(
                    "extends", src["k_uid"], slug="m1-loop-src", note="自指伴生"
                )
            ],
        )
        code, merged = self._merge(store, "m1-loop-src", "m1-loop-dst")
        self.assertEqual(code, 0, merged)
        doc, _sha = self._current(store, "m1-loop-dst")
        self.assertEqual(doc.relations, [])
        self.assertIn(src["k_uid"], doc.absorbed_uids)
        conn = _connect(store)
        try:
            rows = conn.execute(
                "SELECT dst_k_uid FROM knowledge_edges WHERE src_k_uid=?",
                (dst["k_uid"],),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [])

    # ---- 验收 5：merge 链拒（双向：转挂伴生触发拒绝 / 合法合并不误拒） ----

    def test_k_merge_rejects_two_hop_chain_and_allows_legal_merge(self):
        store = make_store()
        base = self._create(store, "m1-chain-base")
        dst = self._create(
            store,
            "m1-chain-dst",
            relations=[
                _m1_relation(
                    "extends", base["k_uid"], slug="m1-chain-base", note="伴生"
                )
            ],
        )
        src = self._create(store, "m1-chain-src")
        self._create(
            store,
            "m1-chain-companion",
            relations=[
                _m1_relation(
                    "extends", src["k_uid"], slug="m1-chain-src", note="转挂伴生"
                )
            ],
        )
        dst_md = _knowledge_md_path(store, "m1-chain-dst").read_text(
            encoding="utf-8"
        )
        code, rejected = self._merge(store, "m1-chain-src", "m1-chain-dst")
        self.assertEqual(code, 7, rejected)
        self.assertEqual(rejected["status"], "INVALID_INPUT")
        self.assertIn("extends", rejected["error"])
        self.assertEqual(
            _knowledge_md_path(store, "m1-chain-dst").read_text(encoding="utf-8"),
            dst_md,
        )
        self.assertTrue(_knowledge_md_path(store, "m1-chain-src").is_file())
        self.assertFalse(
            (Path(store) / ".topicdock-tombstone-pending.json").exists()
        )

        self._create(store, "m1-plain-src")
        code, merged = self._merge(store, "m1-plain-src", "m1-chain-dst")
        self.assertEqual(code, 0, merged)
        doc, _sha = self._current(store, "m1-chain-dst")
        self.assertEqual(
            [(item["type"], item["target_uid"]) for item in doc.relations],
            [("extends", base["k_uid"])],
        )

    # ---- 验收 2/3：diff-only（存量/孤儿文档不砖化，新键才查） ----

    def test_diff_only_passes_legacy_pairs_and_rejects_new_bad_ones(self):
        store = make_store()
        legacy_pairs = [
            _m1_relation(
                "depends_on", "6" * 32, slug="gone-doc", note="老类型关系"
            ),
            _m1_relation(
                "extends", _M1_DEAD_UID, slug="orphan-target", note="孤儿 extends"
            ),
        ]
        _write_knowledge_doc(store, _m1_doc("m1-legacy", "1a" * 16, relations=legacy_pairs))
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)

        code, data = self._revise(
            store,
            "m1-legacy",
            relations=[
                _m1_relation(
                    "depends_on", "6" * 32, slug="gone-doc", note="仅改 note 的老类型说明"
                ),
                _m1_relation(
                    "extends", _M1_DEAD_UID, slug="orphan-target", note="仅改 note 的孤儿说明"
                ),
            ],
            summary="存量文档仅改 note",
        )
        self.assertEqual(code, 0, data)
        doc, sha = self._current(store, "m1-legacy")
        self.assertEqual(doc.rev_seq, 3)
        self.assertEqual(
            [(item["type"], item["target_uid"], item["note"]) for item in doc.relations],
            [
                ("depends_on", "6" * 32, "仅改 note 的老类型说明"),
                ("extends", _M1_DEAD_UID, "仅改 note 的孤儿说明"),
            ],
        )

        frozen = _knowledge_md_path(store, "m1-legacy").read_text(encoding="utf-8")
        code, rejected = self._revise(
            store,
            "m1-legacy",
            relations=[
                _m1_relation("depends_on", "6" * 32, slug="gone-doc", note="老"),
                _m1_relation("extends", _M1_DEAD_UID, slug="orphan", note="老"),
                _m1_relation("depends_on", "7" * 32, slug="new-bad", note="新增非法类型"),
            ],
            summary="新增非法类型关系",
        )
        self.assertEqual(code, 7, rejected)
        self.assertEqual(rejected["status"], "INVALID_INPUT")
        self.assertEqual(
            _knowledge_md_path(store, "m1-legacy").read_text(encoding="utf-8"),
            frozen,
        )
        self.assertEqual(self._current(store, "m1-legacy")[1], sha)

    # ---- 验收 3：六查（类型白名单/自指/extends 数量/可解析） ----

    def test_added_relation_pairs_reject_type_self_loop_and_extends_overreach(self):
        store = make_store()
        target = self._create(store, "m1-guard-target")
        other = self._create(store, "m1-guard-other")
        cases = {
            "m1-guard-bad-type": [
                _m1_relation("depends_on", target["k_uid"], slug="m1-guard-target")
            ],
            "m1-guard-self": [
                _m1_relation(
                    "related", _k_uid_for("m1-guard-self"), slug="m1-guard-self"
                )
            ],
            "m1-guard-two-extends": [
                _m1_relation("extends", target["k_uid"], slug="m1-guard-target"),
                _m1_relation("extends", other["k_uid"], slug="m1-guard-other"),
            ],
            "m1-guard-dangling": [
                _m1_relation("extends", _M1_DEAD_UID, slug="gone")
            ],
        }
        for slug, relations in cases.items():
            with self.subTest(slug=slug):
                code, data = _run_k_save(
                    store,
                    _k_save_payload(slug=slug, relations=relations),
                    self.tmp_root,
                )
                self.assertEqual(code, 7, data)
                self.assertEqual(data["status"], "INVALID_INPUT")
                self.assertFalse(_knowledge_md_path(store, slug).exists())

    def test_extends_target_chain_and_incoming_companion_guards(self):
        store = make_store()
        anchor = self._create(store, "m1-link-anchor")
        companion = self._create(
            store,
            "m1-link-companion",
            relations=[
                _m1_relation("extends", anchor["k_uid"], slug="m1-link-anchor")
            ],
        )
        leaf = self._create(store, "m1-link-leaf")

        # (5) extends 目标自身已持有外出 extends → 拒绝 2 跳链
        code, data = _run_k_save(
            store,
            _k_save_payload(
                slug="m1-link-grandchild",
                relations=[
                    _m1_relation(
                        "extends", companion["k_uid"], slug="m1-link-companion"
                    )
                ],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertFalse(_knowledge_md_path(store, "m1-link-grandchild").exists())

        # (6) 被存文档已有入向 extends 伴生 → 拒绝新增外出 extends
        before = _knowledge_md_path(store, "m1-link-anchor").read_text(
            encoding="utf-8"
        )
        code, data = self._revise(
            store,
            "m1-link-anchor",
            relations=[_m1_relation("extends", leaf["k_uid"], slug="m1-link-leaf")],
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertEqual(
            _knowledge_md_path(store, "m1-link-anchor").read_text(encoding="utf-8"),
            before,
        )

    # ---- 验收 3：乱序批内联建（两种顺序）+ 批内环拒绝 ----

    def test_batch_extends_create_is_order_independent(self):
        store = make_store()
        for suffix, order in (("ab", "cm"), ("ba", "mc")):
            c_slug = f"m1-batch-{suffix}-c"
            m_slug = f"m1-batch-{suffix}-m"
            c_payload = _k_save_payload(
                slug=c_slug,
                relations=[
                    _m1_relation(
                        "extends", _k_uid_for(m_slug), slug=m_slug, note="批内伴生"
                    )
                ],
            )
            m_payload = _k_save_payload(slug=m_slug)
            entries = (
                [c_payload, m_payload] if order == "cm" else [m_payload, c_payload]
            )
            code, data = run_save(
                store,
                _join_topic_payload(
                    topic_id=f"m1-batch-{suffix}", knowledge_mutations=entries
                ),
                self.tmp_root,
            )
            self.assertEqual(code, 0, data)
            self.assertEqual(len(data["knowledge"]), 2)
            conn = _connect(store)
            try:
                edge = conn.execute(
                    "SELECT 1 FROM knowledge_edges WHERE src_k_uid=?"
                    " AND dst_k_uid=? AND rel_type='extends'",
                    (_k_uid_for(c_slug), _k_uid_for(m_slug)),
                ).fetchone()
                reverse = conn.execute(
                    "SELECT 1 FROM knowledge_edges WHERE src_k_uid=?",
                    (_k_uid_for(m_slug),),
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(edge)
            self.assertIsNone(reverse)

    def test_batch_extends_cycle_rejected(self):
        store = make_store()
        a_slug, b_slug = "m1-cyc-a", "m1-cyc-b"
        a_payload = _k_save_payload(
            slug=a_slug,
            relations=[
                _m1_relation("extends", _k_uid_for(b_slug), slug=b_slug)
            ],
        )
        b_payload = _k_save_payload(
            slug=b_slug,
            relations=[
                _m1_relation("extends", _k_uid_for(a_slug), slug=a_slug)
            ],
        )
        code, data = run_save(
            store,
            _join_topic_payload(
                topic_id="m1-cyc", knowledge_mutations=[a_payload, b_payload]
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 7, data)
        self.assertEqual(data["status"], "INVALID_INPUT")
        self.assertFalse(_knowledge_md_path(store, a_slug).exists())
        self.assertFalse(_knowledge_md_path(store, b_slug).exists())

    # ---- 验收 4：封板 `k save --amend` 降级 + undo 还原 ----

    def test_sealed_k_save_amend_degrades_to_new_revision(self):
        store = make_store()
        first = self._create(store, "m1-seal-doc")
        self._seal(store, [first["head_rev_oid"]])
        code, data = self._revise(
            store, "m1-seal-doc", summary="封板后的降级 amend", amend=True
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["rev_seq"], 2)
        self.assertFalse(data["amend"])
        self.assertTrue(data["degraded"])
        self.assertFalse(
            (Path(store) / ".topicdock-amend-pending.json").exists()
        )
        doc, _sha = self._current(store, "m1-seal-doc")
        self.assertEqual(doc.rev_seq, 2)
        self.assertEqual(doc.summary, "封板后的降级 amend")
        self.assertEqual(doc.parent_oids, [first["head_rev_oid"]])

        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT op_type FROM undo_stack ORDER BY undo_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["op_type"], "k_save")

        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        restored, _sha = self._current(store, "m1-seal-doc")
        self.assertEqual(restored.head_rev_oid, first["head_rev_oid"])
        self.assertEqual(restored.rev_seq, 1)

    # ---- 验收 4：未封板 amend 契约零变化（回归） ----

    def test_unsealed_amend_response_contract_unchanged(self):
        store = make_store()
        first = self._create(store, "m1-live-doc")
        code, data = self._revise(
            store, "m1-live-doc", summary="未封板原地 amend", amend=True
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(
            set(data),
            {
                "status", "k_uid", "k_slug", "rev_seq", "head_rev_oid",
                "base_sha", "amend", "echo",
            },
        )
        self.assertTrue(data["amend"])
        self.assertEqual(data["rev_seq"], 1)
        self.assertNotEqual(data["head_rev_oid"], first["head_rev_oid"])
        doc, _sha = self._current(store, "m1-live-doc")
        self.assertEqual(doc.rev_seq, 1)
        self.assertEqual(doc.parent_oids, [])
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT op_type FROM undo_stack ORDER BY undo_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["op_type"], "k_amend")

    # ---- 验收 4：联合路径（Topic `td save --amend`）同享降级 ----

    def _joint_sealed_setup(self, store):
        code, first = run_save(
            store,
            _join_topic_payload(knowledge_mutations=[_k_save_payload()]),
            self.tmp_root,
        )
        self.assertEqual(code, 0, first)
        entry = first["knowledge"][0]
        self._seal(store, [entry["rev_oid"]])
        md_sha = topicdock.sha256_text(
            _knowledge_md_path(store, entry["k_slug"]).read_text(encoding="utf-8")
        )
        amend_payload = _join_topic_payload(
            topic_id="joint-topic",
            base_hop=first["head_hop"],
            base_sha=first["base_sha"],
            mutations=[],
            summary="联合封板降级 amend",
            knowledge_mutations=[
                _k_revision_payload(
                    entry["k_slug"], entry["k_uid"], entry["rev_oid"], md_sha,
                    amend=True, patch_meta={"summary": "封板知识条目降级"},
                )
            ],
        )
        return first, entry, amend_payload

    def test_joint_save_amend_degrades_sealed_knowledge_entry(self):
        store = make_store()
        first, entry, amend_payload = self._joint_sealed_setup(store)
        code, data = run_save(store, amend_payload, self.tmp_root, "--amend")
        self.assertEqual(code, 0, data)
        written = data["knowledge"][0]
        self.assertEqual(written["rev_seq"], 2)
        doc, _sha = self._current(store, entry["k_slug"])
        self.assertEqual(doc.rev_seq, 2)
        self.assertEqual(doc.summary, "封板知识条目降级")
        self.assertEqual(doc.parent_oids, [entry["rev_oid"]])

        code, undone = run_cli_json(
            ["undo", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, undone)
        restored, _sha = self._current(store, entry["k_slug"])
        self.assertEqual(restored.rev_seq, 1)
        self.assertEqual(restored.head_rev_oid, entry["rev_oid"])
        topic_md = topicdock.parse_topic_md(
            (Path(store) / "topics" / "joint-topic.md").read_text(encoding="utf-8")
        )
        self.assertEqual(topic_md.latest.summary, "联合蒸馏首轮")

    def test_joint_amend_journal_records_degraded_knowledge_entry(self):
        store = make_store()
        _first, entry, amend_payload = self._joint_sealed_setup(store)
        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected crash")
        ):
            code, _data = run_save(store, amend_payload, self.tmp_root, "--amend")
        self.assertEqual(code, 1)
        pending_path = Path(store) / ".topicdock-amend-pending.json"
        self.assertTrue(pending_path.is_file())
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        k_entry = pending["k_entries"][0]
        self.assertEqual(k_entry["k_slug"], entry["k_slug"])
        self.assertEqual(k_entry["old_rev_oid"], entry["rev_oid"])
        disk, _sha = self._current(store, entry["k_slug"])
        self.assertEqual(disk.rev_seq, 2)
        self.assertEqual(k_entry["new_rev_oid"], disk.head_rev_oid)
        self.assertNotEqual(k_entry["new_rev_oid"], entry["rev_oid"])
        self.assertEqual(
            k_entry["expected_md_sha"],
            topicdock.sha256_text(
                _knowledge_md_path(store, entry["k_slug"]).read_text(
                    encoding="utf-8"
                )
            ),
        )

        code, _report = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(pending_path.exists())
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT rev_seq, head_rev_oid FROM knowledge_docs WHERE k_uid=?",
                (entry["k_uid"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["rev_seq"], 2)
        self.assertEqual(row["head_rev_oid"], disk.head_rev_oid)

    # ---- 修复轮 R1：非白名单/不可回读的关系类型必须在写盘前失败 ----

    def test_unrenderable_relation_types_fail_before_any_write(self):
        store = make_store()
        self._create(store, "m1-bad-base")
        knowledge_dir = Path(store) / "knowledge"
        krevs_dir = Path(store) / "k_revs"
        before_knowledge = sorted(path.name for path in knowledge_dir.iterdir())
        before_krevs = sorted(path.name for path in krevs_dir.iterdir())
        conn = _connect(store)
        try:
            before_counts = tuple(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("knowledge_docs", "knowledge_edges", "knowledge_fts")
            )
        finally:
            conn.close()
        target_uid = _k_uid_for("m1-bad-target")
        cases = {
            "m1-bad-upper": "Depends",
            "m1-bad-hyphen": "depends-on",
            "m1-bad-space": "extends ",
        }
        for slug, rel_type in cases.items():
            with self.subTest(rel_type=rel_type):
                code, data = _run_k_save(
                    store,
                    _k_save_payload(
                        slug=slug,
                        relations=[
                            _m1_relation(
                                rel_type, target_uid, slug="m1-bad-target"
                            )
                        ],
                    ),
                    self.tmp_root,
                )
                self.assertEqual(data["status"], "INVALID_INPUT", data)
                self.assertEqual(code, 7, data)
                self.assertFalse(_knowledge_md_path(store, slug).exists())

        # 零写入：知识目录 / krev 分片 / DB 派生行 / 无 .corrupt 产物
        self.assertEqual(
            sorted(path.name for path in knowledge_dir.iterdir()), before_knowledge
        )
        self.assertEqual(
            sorted(path.name for path in krevs_dir.iterdir()), before_krevs
        )
        self.assertEqual(list(Path(store).rglob("*.corrupt")), [])
        conn = _connect(store)
        try:
            after_counts = tuple(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("knowledge_docs", "knowledge_edges", "knowledge_fts")
            )
        finally:
            conn.close()
        self.assertEqual(after_counts, before_counts)

        # 白名单内的同类目标关系仍可正常落盘（护栏不过宽）
        code, ok = _run_k_save(
            store,
            _k_save_payload(
                slug="m1-bad-ok",
                relations=[
                    _m1_relation("related", target_uid, slug="m1-bad-target")
                ],
            ),
            self.tmp_root,
        )
        self.assertEqual(code, 0, ok)

    # ---- 修复轮 R2：新建文档 / recover_uid 的 amend 保持请求语义（零变化） ----

    def test_new_doc_save_amend_keeps_requested_semantics(self):
        store = make_store()
        code, data = _run_k_save(
            store, _k_save_payload(slug="m1-new-amend"), self.tmp_root, "--amend"
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(data["amend"])
        self.assertNotIn("degraded", data)
        self.assertEqual(data["rev_seq"], 1)
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT op_type FROM undo_stack ORDER BY undo_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["op_type"], "k_amend")

        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)
        self.assertFalse(_knowledge_md_path(store, "m1-new-amend").exists())
        conn = _connect(store)
        try:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM knowledge_docs WHERE k_uid=?",
                (_k_uid_for("m1-new-amend"),),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(remaining, 0)

    def test_new_doc_save_amend_opens_journal_window(self):
        store = make_store()
        with mock.patch.object(
            topicdock, "push_undo", side_effect=RuntimeError("injected crash")
        ):
            code, _data = _run_k_save(
                store,
                _k_save_payload(slug="m1-new-amend-crash"),
                self.tmp_root,
                "--amend",
            )
        self.assertEqual(code, 1)
        pending_path = Path(store) / ".topicdock-amend-pending.json"
        self.assertTrue(pending_path.is_file())
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(pending["hop_id"], "")
        self.assertEqual(pending["expected_sha"], "")
        self.assertEqual(
            pending["k_entries"][0]["k_slug"], "m1-new-amend-crash"
        )
        self.assertEqual(pending["k_entries"][0]["old_rev_oid"], "")

        code, _report = run_cli_json(
            ["doctor", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)
        self.assertFalse(pending_path.exists())

    def test_recover_uid_save_amend_keeps_requested_semantics(self):
        store = make_store()
        uid = "5e" * 16
        _write_tombstone(store, uid, "m1-revived", 2, "v1:" + "ab" * 32)
        payload = _k_save_payload(slug="m1-revived", uid=uid)
        payload["recover_uid"] = uid
        code, data = _run_k_save(store, payload, self.tmp_root, "--amend")
        self.assertEqual(code, 0, data)
        self.assertTrue(data["amend"])
        self.assertNotIn("degraded", data)
        self.assertEqual(data["rev_seq"], 3)
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT op_type FROM undo_stack ORDER BY undo_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["op_type"], "k_amend")

        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)
        self.assertFalse(_knowledge_md_path(store, "m1-revived").exists())
        ledger = json.loads(
            (Path(store) / "tombstones" / "index.json").read_text(encoding="utf-8")
        )
        self.assertIn(uid, ledger["tombstones"])

    # ---- 修复轮补测：封板台账损坏时既有文档 amend fail-closed 降级 ----

    def test_corrupt_publish_ledger_degrades_existing_doc_amend(self):
        store = make_store()
        first = self._create(store, "m1-corrupt-seal")
        ledger_path = Path(store) / ".topicdock-published.json"
        ledger_path.write_text("{not-json", encoding="utf-8")

        code, data = self._revise(
            store, "m1-corrupt-seal", summary="台账损坏期降级 amend", amend=True
        )
        self.assertEqual(code, 0, data)
        self.assertTrue(data["degraded"])
        self.assertFalse(data["amend"])
        self.assertEqual(data["rev_seq"], 2)
        doc, _sha = self._current(store, "m1-corrupt-seal")
        self.assertEqual(doc.rev_seq, 2)
        self.assertEqual(doc.parent_oids, [first["head_rev_oid"]])
        conn = _connect(store)
        try:
            row = conn.execute(
                "SELECT op_type FROM undo_stack ORDER BY undo_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["op_type"], "k_save")

        # 台账损坏期 undo 失败关闭（§6.2）；修复台账后同一栈项可还原
        code, blocked = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 7)
        self.assertIn("UNDO_BLOCKED", blocked["error"])
        ledger_path.write_text(
            json.dumps({"v": 1, "published_oids": []}), encoding="utf-8"
        )
        code, undone = run_cli_json(["undo", "--store-dir", str(store), "--json"])
        self.assertEqual(code, 0, undone)
        restored, _sha = self._current(store, "m1-corrupt-seal")
        self.assertEqual(restored.rev_seq, 1)
        self.assertEqual(restored.head_rev_oid, first["head_rev_oid"])


# ---------- M3：读路径 1 跳 extends 伴生聚合 / 4 态熔断 / 锁外安全导出（C3+C4+C5） ----------

_READER_SENTINEL = (
    "<!-- topicdock-reader-export: read-only human copy; "
    "do not ingest into td k save -->"
)


class TestM3ReadExtensionsAndReaderExport(TopicDockTestCase):
    """M3：C3 聚合熔断、C4 单调用安全导出、C5 match 伴生标记。"""

    # ---------- 夹具 ----------

    def _create(self, store, slug, **overrides):
        code, data = _run_k_save(
            store, _k_save_payload(slug=slug, **overrides), self.tmp_root
        )
        self.assertEqual(code, 0, data)
        return data

    def _extend(self, store, slug, main_slug, *, note="伴生扩展", **overrides):
        relations = [{
            "type": "extends",
            "target_slug": main_slug,
            "target_uid": _k_uid_for(main_slug),
            "note": note,
        }]
        return self._create(store, slug, relations=relations, **overrides)

    def _view_json(self, store, *argv):
        return run_cli_json(
            ["k", "view", *argv, "--store-dir", str(store), "--json"]
        )

    def _redirect_tmpdir(self, tag="tmp"):
        import tempfile

        real_tmp = Path(tempfile.gettempdir())
        real_reader = real_tmp / "topicdock-reader"
        before = (
            sorted(path.name for path in real_reader.iterdir())
            if real_reader.exists() else None
        )
        redirect = self.tmp_root / f"redirect-{tag}"
        redirect.mkdir()
        original = os.environ.get("TMPDIR")
        os.environ["TMPDIR"] = str(redirect)

        def restore():
            if original is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = original
            if before is None:
                self.assertFalse(
                    real_reader.exists(),
                    "阅读导出泄漏到真实系统临时根",
                )
            else:
                self.assertEqual(
                    sorted(path.name for path in real_reader.iterdir()), before
                )

        self.addCleanup(restore)
        return redirect

    def _reader_path(self, redirect, store, slug):
        hash8 = hashlib.sha256(
            os.path.realpath(str(store)).encode("utf-8")
        ).hexdigest()[:8]
        return redirect / "topicdock-reader" / f"{hash8}-{slug}.md"

    def _measured_extension_total(self, store, main_slug, comp_slug):
        """主文档 + 单个 ok 伴生的引擎侧连贯文本字符总量。"""
        ctx = topicdock.StoreContext(Path(store))
        conn = _connect(store)
        try:
            main_row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug=?", (main_slug,)
            ).fetchone()
            comp_row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug=?", (comp_slug,)
            ).fetchone()
            return (
                topicdock._knowledge_rendered_chars(
                    topicdock._knowledge_mount_payload(ctx, conn, main_row)
                )
                + topicdock._knowledge_rendered_chars(
                    topicdock._knowledge_mount_payload(ctx, conn, comp_row)
                )
            )
        finally:
            conn.close()

    def _revise_main_body(self, store, slug, body):
        text = _knowledge_md_path(store, slug).read_text(encoding="utf-8")
        doc = topicdock.parse_knowledge_md(text)
        payload = _k_revision_payload(
            slug, doc.k_uid, doc.head_rev_oid, topicdock.sha256_text(text),
            upsert_section=_k_section_payload(sec_id="S1", body=body),
        )
        code, data = _run_k_save(store, payload, self.tmp_root)
        self.assertEqual(code, 0, data)
        return data

    # ---------- C3 聚合 + 4 态 ----------

    def test_extensions_none_state_and_default_payload_untouched(self):
        store = make_store()
        self._create(store, "m3-none")

        code, data = self._view_json(store, "m3-none", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions"], [])
        self.assertEqual(data["extensions_mode"], "none")
        self.assertEqual(data["warnings"], [])
        self.assertNotIn("extension_docs", data)
        self.assertNotIn("exported_reader_path", data)

        base_keys = {
            "status", "k_uid", "k_slug", "rev_seq", "title", "domain",
            "aliases", "summary", "valid_for", "head_rev_oid", "base_sha",
            "updated_at", "text", "relations", "active_topics",
        }
        code, plain = self._view_json(store, "m3-none")
        self.assertEqual(code, 0, plain)
        self.assertEqual(set(plain), base_keys)
        self.assertNotIn("extensions_mode", plain)
        self.assertNotIn("warnings", plain)

    def test_extensions_degraded_on_corrupt_companion_under_pending_stuck(self):
        store = make_store()
        self._create(store, "m3-deg-main")
        self._extend(store, "m3-deg-comp", "m3-deg-main")
        # 卡住的 pending 日志：写入冻结但读命令照常运行（§8）
        (Path(store) / ".topicdock-tombstone-pending.json").write_text(
            "{not-json", encoding="utf-8"
        )
        companion_md = _knowledge_md_path(store, "m3-deg-comp")
        os.chmod(companion_md, 0o000)

        code, data = self._view_json(store, "m3-deg-main", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions_mode"], "degraded")
        self.assertEqual(len(data["extensions"]), 1)
        entry = data["extensions"][0]
        self.assertEqual(entry["k_slug"], "m3-deg-comp")
        self.assertEqual(entry["status"], "corrupt")
        self.assertEqual(entry["rendered_chars"], 0)
        self.assertTrue(data["warnings"])
        self.assertNotIn("extension_docs", data)

    def test_extensions_inline_with_two_companions(self):
        store = make_store()
        self._create(store, "m3-in-main")
        with mock.patch.object(
            topicdock, "_utc_now", lambda: "2026-12-04T08:00:01Z"
        ):
            self._extend(store, "m3-in-z", "m3-in-main", title="伴生 Z 标题")
        with mock.patch.object(
            topicdock, "_utc_now", lambda: "2026-12-04T08:00:02Z"
        ):
            self._extend(store, "m3-in-a", "m3-in-main", title="伴生 A 标题")

        code, data = self._view_json(store, "m3-in-main", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions_mode"], "inline")
        # 原始返回序按 (updated_at ASC, k_slug ASC)：先 z 后 a，而非 slug 排序。
        self.assertEqual(
            [entry["k_slug"] for entry in data["extensions"]],
            ["m3-in-z", "m3-in-a"],
        )
        self.assertEqual(
            [doc["k_slug"] for doc in data["extension_docs"]],
            ["m3-in-z", "m3-in-a"],
        )
        for entry in data["extensions"]:
            self.assertEqual(entry["status"], "ok")
            self.assertGreater(entry["rendered_chars"], 0)
            self.assertIn("section_count", entry)
            self.assertIn("note", entry)
        self.assertEqual(len(data["extension_docs"]), 2)
        for doc in data["extension_docs"]:
            self.assertNotIn("_sections", doc)
            self.assertTrue(doc["text"])

    def test_extensions_dedup_same_src_multiple_incoming_edges(self):
        store = make_store()
        self._create(store, "m3-dd-main")
        self._extend(store, "m3-dd-comp", "m3-dd-main")
        absorbed = "ab" * 16
        conn = _connect(store)
        try:
            # 跨端导入图：同一 src 经吸收谱系上的另一入向目标再挂一条 extends 边。
            conn.execute(
                "INSERT OR REPLACE INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (absorbed, _k_uid_for("m3-dd-main")),
            )
            conn.execute(
                "INSERT OR REPLACE INTO knowledge_edges(src_k_uid, dst_k_uid,"
                " dst_slug, rel_type, note) VALUES(?,?,?,?,?)",
                (
                    _k_uid_for("m3-dd-comp"),
                    absorbed,
                    "m3-dd-alias",
                    "extends",
                    "第二条入向边",
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug='m3-dd-main'"
            ).fetchone()
            entries, docs, warnings = topicdock._knowledge_extensions(
                topicdock.StoreContext(Path(store)), conn, row
            )
        finally:
            conn.close()
        self.assertEqual([entry["k_slug"] for entry in entries], ["m3-dd-comp"])
        self.assertEqual(len(docs), 1)
        self.assertEqual(warnings, [])

    def test_extensions_fused_when_more_than_two_companions(self):
        store = make_store()
        self._create(store, "m3-fused-main")
        for name in ("a", "b", "c"):
            self._extend(store, f"m3-fused-{name}", "m3-fused-main")

        code, data = self._view_json(store, "m3-fused-main", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions_mode"], "fused")
        self.assertEqual(len(data["extensions"]), 3)
        self.assertNotIn("extension_docs", data)

    def test_fuse_respects_explicit_max_chars_threshold(self):
        store = make_store()
        self._create(
            store, "m3-th-main",
            sections=[_k_section_payload(sec_id="S1", body="长" * 4000)],
        )
        self._extend(store, "m3-th-comp", "m3-th-main")

        code, fused = self._view_json(
            store, "m3-th-main", "--with-extensions", "--max-chars", "1000"
        )
        self.assertEqual(code, 0, fused)
        self.assertEqual(fused["extensions_mode"], "fused")

        code, inline = self._view_json(
            store, "m3-th-main", "--with-extensions", "--max-chars", "100000"
        )
        self.assertEqual(code, 0, inline)
        self.assertEqual(inline["extensions_mode"], "inline")

    def test_fuse_equality_boundary_and_effective_default_12000(self):
        store = make_store()
        self._create(
            store, "m3-eq-main",
            sections=[_k_section_payload(sec_id="S1", body="边" * 1600)],
        )
        self._extend(store, "m3-eq-comp", "m3-eq-main")

        ctx = topicdock.StoreContext(Path(store))
        conn = _connect(store)
        try:
            main_row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug='m3-eq-main'"
            ).fetchone()
            comp_row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug='m3-eq-comp'"
            ).fetchone()
            total = (
                topicdock._knowledge_rendered_chars(
                    topicdock._knowledge_mount_payload(ctx, conn, main_row)
                )
                + topicdock._knowledge_rendered_chars(
                    topicdock._knowledge_mount_payload(ctx, conn, comp_row)
                )
            )
        finally:
            conn.close()
        self.assertGreater(total, 1000)
        self.assertLess(total, 12000)

        # 恰等上限 → inline；上限 - 1 → fused（确定性边界）。
        code, equal = self._view_json(
            store, "m3-eq-main", "--with-extensions", "--max-chars", str(total)
        )
        self.assertEqual(code, 0, equal)
        self.assertEqual(equal["extensions_mode"], "inline")
        code, over = self._view_json(
            store, "m3-eq-main", "--with-extensions", "--max-chars", str(total - 1)
        )
        self.assertEqual(code, 0, over)
        self.assertEqual(over["extensions_mode"], "fused")

        # 不传 --max-chars：有效默认 12000，总量明显小于上限 → inline。
        code, defaulted = self._view_json(
            store, "m3-eq-main", "--with-extensions"
        )
        self.assertEqual(code, 0, defaulted)
        self.assertEqual(defaulted["extensions_mode"], "inline")

    def test_effective_default_12000_exact_boundary(self):
        store = make_store()
        self._create(
            store, "m3-def-main",
            sections=[_k_section_payload(sec_id="S1", body="校" * 1000)],
        )
        self._extend(store, "m3-def-comp", "m3-def-main")

        initial = self._measured_extension_total(
            store, "m3-def-main", "m3-def-comp"
        )
        self.assertLess(initial, 12000)
        # 校准正文长度，使主+伴生连贯文本恰为 12000 字符。
        self._revise_main_body(store, "m3-def-main", "校" * (1000 + 12000 - initial))
        self.assertEqual(
            self._measured_extension_total(store, "m3-def-main", "m3-def-comp"),
            12000,
        )
        code, equal = self._view_json(
            store, "m3-def-main", "--with-extensions"
        )
        self.assertEqual(code, 0, equal)
        self.assertEqual(equal["extensions_mode"], "inline")

        # 再 +1 字符 → 12001，超过有效默认 12000 → fused。
        self._revise_main_body(
            store, "m3-def-main", "校" * (1000 + 12000 - initial + 1)
        )
        self.assertEqual(
            self._measured_extension_total(store, "m3-def-main", "m3-def-comp"),
            12001,
        )
        code, over = self._view_json(
            store, "m3-def-main", "--with-extensions"
        )
        self.assertEqual(code, 0, over)
        self.assertEqual(over["extensions_mode"], "fused")

    def test_knowledge_extensions_missing_and_corrupt_fail_soft(self):
        store = make_store()
        self._create(store, "m3-x-main")
        self._extend(store, "m3-x-missing", "m3-x-main")
        self._extend(store, "m3-x-corrupt", "m3-x-main")
        ctx = topicdock.StoreContext(Path(store))
        conn = _connect(store)
        try:
            _knowledge_md_path(store, "m3-x-missing").unlink()
            _knowledge_md_path(store, "m3-x-corrupt").write_text(
                "@@@ 不可解析的伴生文档", encoding="utf-8"
            )
            row = conn.execute(
                "SELECT * FROM knowledge_docs WHERE k_slug='m3-x-main'"
            ).fetchone()
            entries, docs, warnings = topicdock._knowledge_extensions(
                ctx, conn, row
            )
        finally:
            conn.close()
        by_slug = {entry["k_slug"]: entry for entry in entries}
        self.assertEqual(by_slug["m3-x-missing"]["status"], "missing")
        self.assertEqual(by_slug["m3-x-missing"]["rendered_chars"], 0)
        self.assertEqual(by_slug["m3-x-corrupt"]["status"], "corrupt")
        self.assertEqual(by_slug["m3-x-corrupt"]["rendered_chars"], 0)
        self.assertEqual(docs, [])
        self.assertTrue(any("m3-x-missing" in warning for warning in warnings))
        self.assertTrue(any("m3-x-corrupt" in warning for warning in warnings))

    def test_imported_two_hop_and_cycle_graph_read_tolerated(self):
        store = make_store()
        docs = {
            "m3-hop-a": ["m3-hop-b"],
            "m3-hop-b": ["m3-hop-c"],
            "m3-hop-c": [],
            "m3-cyc-a": ["m3-cyc-b"],
            "m3-cyc-b": ["m3-cyc-a"],
            "m3-self": ["m3-self"],
        }
        for slug, targets in docs.items():
            relations = [
                {
                    "type": "extends",
                    "target_slug": target,
                    "target_uid": _k_uid_for(target),
                    "note": "跨端导入图",
                }
                for target in targets
            ]
            _write_knowledge_doc(
                store, _m1_doc(slug, _k_uid_for(slug), relations=relations)
            )
        code, _ = run_cli_json(
            ["doctor", "--rebuild", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0)

        # 读侧永不递归超过 1 跳：读 C 只看到直接伴生 B，不含 A。
        code, data = self._view_json(store, "m3-hop-c", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual([e["k_slug"] for e in data["extensions"]], ["m3-hop-b"])
        # 成环：A/B 互为直接伴生，不无限递归。
        code, data = self._view_json(store, "m3-cyc-a", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual([e["k_slug"] for e in data["extensions"]], ["m3-cyc-b"])
        # 自边忽略：文档不作为自己的伴生。
        code, data = self._view_json(store, "m3-self", "--with-extensions")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions"], [])
        self.assertEqual(data["extensions_mode"], "none")

    # ---------- C4 导出 ----------

    def test_export_reader_auto_only_exports_on_fused_and_is_safe(self):
        redirect = self._redirect_tmpdir("auto")
        store = make_store()
        self._create(store, "m3-auto-main")
        self._extend(store, "m3-auto-one", "m3-auto-main")

        code, inline = self._view_json(
            store, "m3-auto-main", "--with-extensions", "--export-reader-auto"
        )
        self.assertEqual(code, 0, inline)
        self.assertEqual(inline["extensions_mode"], "inline")
        self.assertNotIn("exported_reader_path", inline)
        self.assertFalse((redirect / "topicdock-reader").exists())

        self._extend(store, "m3-auto-two", "m3-auto-main", title="伴生二")
        self._extend(store, "m3-auto-three", "m3-auto-main", title="伴生三")
        code, fused = self._view_json(
            store, "m3-auto-main", "--with-extensions", "--export-reader-auto"
        )
        self.assertEqual(code, 0, fused)
        self.assertEqual(fused["extensions_mode"], "fused")
        exported = Path(fused["exported_reader_path"])
        expected = self._reader_path(redirect, store, "m3-auto-main")
        self.assertEqual(os.path.realpath(str(exported)), os.path.realpath(str(expected)))
        self.assertTrue(exported.is_file())
        reader_dir = exported.parent
        self.assertEqual(reader_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(exported.stat().st_mode & 0o777, 0o600)
        text = exported.read_text(encoding="utf-8")
        self.assertTrue(text.splitlines()[0] == _READER_SENTINEL)
        self.assertNotIn("↪ ", text)
        self.assertIn("m3-auto-main 教程标题", text)
        self.assertIn("伴生二", text)
        self.assertIn("伴生三", text)

    def test_export_reader_always_exports_single_doc_and_with_extensions(self):
        redirect = self._redirect_tmpdir("always")
        store = make_store()
        self._create(store, "m3-always-main")

        code, plain = self._view_json(store, "m3-always-main", "--export-reader")
        self.assertEqual(code, 0, plain)
        self.assertIn("exported_reader_path", plain)
        self.assertEqual(plain["extensions"], []) if "extensions" in plain else None
        self.assertNotIn("extensions_mode", plain)
        plain_path = Path(plain["exported_reader_path"])
        self.assertTrue(plain_path.is_file())
        self.assertEqual(plain_path.stat().st_mode & 0o777, 0o600)
        self.assertIn("m3-always-main 教程标题", plain_path.read_text(encoding="utf-8"))

        self._extend(store, "m3-always-comp", "m3-always-main")
        for flag in ("--export-reader", "--export-reader-auto"):
            code, data = self._view_json(
                store, "m3-always-main", "--with-extensions", flag
            )
            self.assertEqual(code, 0, data)
            self.assertEqual(data["extensions_mode"], "inline")
            # --export-reader 恒导出；--export-reader-auto 在 inline 不导出
            if flag == "--export-reader":
                self.assertIn("exported_reader_path", data)
                content = Path(data["exported_reader_path"]).read_text(
                    encoding="utf-8"
                )
                self.assertTrue(Path(data["exported_reader_path"]).is_file())
                # inline 态 reader 全文只出现一次伴生正文（不重复拼接）
                self.assertEqual(content.count("m3-always-comp 教程标题"), 1)
                self.assertNotIn("伴生扩展:", content)
            else:
                self.assertNotIn("exported_reader_path", data)

    def test_export_reader_single_doc_human_prints_path(self):
        redirect = self._redirect_tmpdir("human-single")
        store = make_store()
        self._create(store, "m3-hs-main")

        code, out = run_cli(
            ["k", "view", "m3-hs-main", "--export-reader",
             "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, out)
        expected = self._reader_path(redirect, store, "m3-hs-main")
        self.assertTrue(expected.is_file())
        path_lines = [
            line for line in out.splitlines()
            if line.startswith("临时阅读文档: ")
        ]
        self.assertEqual(len(path_lines), 1)
        self.assertEqual(path_lines[0], f"临时阅读文档: {expected}")
        self.assertFalse(path_lines[0].startswith("↪ "))

    def test_export_reader_auto_omits_key_on_none_and_degraded(self):
        redirect = self._redirect_tmpdir("auto-skip")
        store = make_store()
        self._create(store, "m3-skip-none")
        code, data = self._view_json(
            store, "m3-skip-none", "--with-extensions", "--export-reader-auto"
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions_mode"], "none")
        self.assertNotIn("exported_reader_path", data)
        self.assertFalse((redirect / "topicdock-reader").exists())

        self._create(store, "m3-skip-deg")
        self._extend(store, "m3-skip-comp", "m3-skip-deg")
        (Path(store) / ".topicdock-tombstone-pending.json").write_text(
            "{bad", encoding="utf-8"
        )
        os.chmod(_knowledge_md_path(store, "m3-skip-comp"), 0o000)
        code, data = self._view_json(
            store, "m3-skip-deg", "--with-extensions", "--export-reader-auto"
        )
        self.assertEqual(code, 0, data)
        self.assertEqual(data["extensions_mode"], "degraded")
        self.assertNotIn("exported_reader_path", data)
        self.assertFalse((redirect / "topicdock-reader").exists())

    def test_export_reader_selector_after_flag_parses(self):
        redirect = self._redirect_tmpdir("order")
        store = make_store()
        self._create(store, "m3-ord-a")
        self._create(store, "m3-ord-b")

        code, data = run_cli_json(
            ["k", "view", "--export-reader", "2",
             "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        self.assertIn("exported_reader_path", data)
        self.assertEqual(data["k_slug"], "m3-ord-b")
        expected = self._reader_path(redirect, store, "m3-ord-b")
        self.assertTrue(expected.is_file())

    def test_reader_export_dir_symlink_fails_soft(self):
        redirect = self._redirect_tmpdir("symlink")
        outside = self.tmp_root / "outside-reader"
        outside.mkdir()
        (redirect / "topicdock-reader").symlink_to(
            outside, target_is_directory=True
        )
        store = make_store()
        self._create(store, "m3-sym")

        code, data = self._view_json(store, "m3-sym", "--export-reader")
        self.assertEqual(code, 0, data)
        self.assertIsNone(data.get("exported_reader_path"))
        self.assertTrue(data.get("warnings"))
        self.assertEqual(list(outside.iterdir()), [])

    def test_reader_export_foreign_owner_and_wrong_mode_fail_soft(self):
        redirect = self._redirect_tmpdir("owner")
        reader_dir = redirect / "topicdock-reader"
        reader_dir.mkdir(mode=0o700)
        store = make_store()
        self._create(store, "m3-owner")

        real_euid = os.geteuid()
        with mock.patch.object(topicdock.os, "geteuid", lambda: real_euid + 1):
            code, data = self._view_json(store, "m3-owner", "--export-reader")
        self.assertEqual(code, 0, data)
        self.assertIsNone(data.get("exported_reader_path"))
        self.assertTrue(data.get("warnings"))
        self.assertEqual(list(reader_dir.iterdir()), [])

        os.chmod(reader_dir, 0o755)
        code, data = self._view_json(store, "m3-owner", "--export-reader")
        self.assertEqual(code, 0, data)
        self.assertIsNone(data.get("exported_reader_path"))
        self.assertTrue(data.get("warnings"))
        self.assertEqual(list(reader_dir.iterdir()), [])

    def test_reader_path_human_line_is_fold_exempt(self):
        redirect = self._redirect_tmpdir("human")
        store = make_store()
        self._create(store, "m3-human-main")
        for name in ("a", "b", "c"):
            self._extend(store, f"m3-human-{name}", "m3-human-main")

        code, out = run_cli(
            ["k", "view", "m3-human-main", "--with-extensions",
             "--export-reader-auto", "--store-dir", str(store)]
        )
        self.assertEqual(code, 0, out)
        path_lines = [
            line for line in out.splitlines()
            if line.startswith("临时阅读文档: ")
        ]
        self.assertEqual(len(path_lines), 1)
        self.assertFalse(path_lines[0].startswith("↪ "))

        long_line = "临时阅读文档: " + "a" * 2000
        folded = topicdock._fold_lines([long_line, "b" * 2000])
        self.assertEqual(folded[0], long_line)
        self.assertTrue(any(line.startswith("↪ ") for line in folded[1:]))

    def test_k_view_flag_combination_guards_exit_7(self):
        self._redirect_tmpdir("guard")
        store = make_store()
        self._create(store, "m3-guard")
        cases = (
            ("m3-guard", "--with-extensions", "--outline"),
            ("1.2", "--with-extensions"),
            ("m3-guard", "--with-extensions", "--section", "S1"),
            ("m3-guard", "--max-chars", "12000"),
            ("m3-guard", "--with-extensions", "--max-chars", "999"),
            ("m3-guard", "--export-reader-auto"),
            ("m3-guard", "--export-reader", "--outline"),
            ("m3-guard", "--with-extensions", "--export-reader-auto", "--outline"),
        )
        for argv in cases:
            code, _data = self._view_json(store, *argv)
            self.assertEqual(code, 7, argv)

    # ---------- C5 match 伴生标记 ----------

    def test_match_card_extends_slug_marker(self):
        store = make_store()
        self._create(store, "m3-m-main", title="主文档 BM25 主题",
                     summary="BM25 检索主文档")
        self._extend(store, "m3-m-comp", "m3-m-main",
                     title="伴生 BM25 深潜", summary="BM25 伴生扩展")
        self._create(store, "m3-m-solo", title="独文档 BM25",
                     summary="BM25 独立文档")

        code, data = run_cli_json(
            ["k", "match", "--query", "BM25", "--store-dir", str(store), "--json"]
        )
        self.assertEqual(code, 0, data)
        cards = {card["k_slug"]: card for card in data["knowledge"]}
        self.assertEqual(cards["m3-m-comp"]["extends_slug"], "m3-m-main")
        self.assertNotIn("extends_slug", cards["m3-m-main"])
        self.assertNotIn("extends_slug", cards["m3-m-solo"])

    def test_match_extends_slug_resolves_absorbed_target_and_ignores_self(self):
        store = make_store()
        self._create(store, "m3-res-main")
        self._create(store, "m3-res-target")
        self._extend(store, "m3-res-comp", "m3-res-target")
        conn = _connect(store)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO knowledge_absorbed(absorbed_uid, target_k_uid)"
                " VALUES(?,?)",
                (_k_uid_for("m3-res-target"), _k_uid_for("m3-res-main")),
            )
            conn.execute(
                "INSERT OR REPLACE INTO knowledge_edges(src_k_uid, dst_k_uid,"
                " dst_slug, rel_type, note) VALUES(?,?,?,?,?)",
                (
                    _k_uid_for("m3-res-comp"),
                    _k_uid_for("m3-res-comp"),
                    "m3-res-comp",
                    "extends",
                    "跨端导入自边",
                ),
            )
            conn.commit()
            self.assertEqual(
                topicdock._knowledge_extends_slug(conn, _k_uid_for("m3-res-comp")),
                "m3-res-main",
            )
        finally:
            conn.close()

    def test_match_card_extends_slug_kept_within_1450_budget(self):
        emoji = "\U0001F600"
        outline = [
            {
                "sec_id": f"S{number}",
                "title": emoji * 36,
                "role": "mental_model",
                "insight": emoji * 80,
            }
            for number in range(1, 9)
        ]
        row = {
            "k_uid": "a" * 32,
            "k_slug": "slug-" + "x" * 58,
            "title": emoji * 60,
            "domain": "domain",
            "aliases_json": json.dumps(
                [chr(0x1F600 + offset) * 20 for offset in range(6)],
                ensure_ascii=False,
            ),
            "summary": emoji * 120,
            "valid_for": emoji * 120,
            "outline_json": json.dumps(outline, ensure_ascii=False),
            "head_rev_oid": "v1:" + "f" * 64,
            "tier": "all",
            "matched_terms": 2,
            "score": 97,
        }
        card = topicdock._project_knowledge_match_card(
            row, extends_slug="target-" + "y" * 200
        )
        size = len(json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8"))
        self.assertLessEqual(size, 1450)
        self.assertIn("extends_slug", card)
        # 单参调用行为不变：不携带伴生键
        solo = topicdock._project_knowledge_match_card(row)
        self.assertNotIn("extends_slug", solo)
