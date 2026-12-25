"""KnowledgeDock M7 迁移/再平衡/doctor --fix-rebind 测试（隔离 HOME/cwd/env）。

覆盖：AC3（18 篇旧版文档全量迁移、书籍派生、覆盖核对、跳过元数据报告、
源目录 0 写入；0 边 → 0 书；异常 slug/domain 规范化 + 映射日志；父 store
存活 pending 日志拒迁矩阵 + --ignore-pending；覆盖核对注入未覆盖单元整单
拒绝且 0 knowledgedock 写入；多父 DAG 伴生归属字典序最小 Hub；显式 --book 与互斥）、
R1–R4 再平衡规划谓词（>=3 同类 → book 建议、重叠 → merge 建议、R3 split
计划形态）、doctor --fix-rebind（唯一 k_uid 重绑 + target_slug 更新、歧义
不搬、外部漂移 STALE_BASE exit 4、undo 还原）。

所有旧版 fixture 在隔离临时目录合成，绝不接触真实 `~/.topicdock/`；每个
测试收尾断言真实 HOME 顶层条目无变更且未新建 .knowledgedock / .agents。
"""

from __future__ import annotations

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

CAPTURE_ID_1 = "20261221-101500-ab12"


# ---- fixture builders ----


def uid(n: int) -> str:
    """确定性 32 位十六进制 id（匹配旧版 relation/origin 正则）。"""
    return f"{n:032x}"


def make_legacy_sections(prefix: str, count: int = 1, examples: bool = True) -> list:
    sections = []
    for idx in range(1, count + 1):
        ex = []
        if examples:
            ex = [{
                "title": f"{prefix} 例证{idx}",
                "scenario": f"{prefix} 场景{idx}",
                "takeaway": f"{prefix} 结论{idx}",
            }]
        sections.append({
            "sec_id": f"S{idx}",
            "role": "mechanism",
            "title": f"{prefix} 小节{idx}",
            "insight": f"{prefix} 洞察{idx}",
            "body": (
                f"{prefix} 正文{idx} 第一行。\n"
                "\n"
                f"- {prefix} 要点{idx}\n"
                f"# {prefix} 尾注{idx}\n"
                f"\\ {prefix} 反斜杠{idx}"
            ),
            "examples": ex,
        })
    return sections


def make_legacy_doc_text(
    *,
    k_uid,
    k_slug,
    title="文档标题",
    domain="general",
    aliases=(),
    summary="一句话摘要",
    valid_for="适用边界",
    absorbed_uids=(),
    updated_at="2026-12-01T00:00:00Z",
    sections=None,
    relations=(),
    origin_topics=(),
    rev_seq=1,
    frontmatter_extra=(),
):
    """按旧版 KnowledgeCodec render_knowledge_md 格式合成 `knowledge/<k>.md`。"""
    if sections is None:
        sections = make_legacy_sections("核心")
    oid = "v1:" + hashlib.sha256(f"{k_uid}:{k_slug}".encode("utf-8")).hexdigest()
    lines = [
        "---",
        "schema_version: 1",
        f"k_uid: {json.dumps(k_uid, ensure_ascii=False)}",
        f"k_slug: {k_slug}",
        f"rev_seq: {rev_seq}",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"domain: {domain}",
        "aliases: " + json.dumps(list(aliases), ensure_ascii=False),
        f"valid_for: {json.dumps(valid_for, ensure_ascii=False)}",
        f"head_rev_oid: {json.dumps(oid, ensure_ascii=False)}",
        "parent_oids: []",
        "ancestor_oids: []",
        "absorbed_uids: " + json.dumps(list(absorbed_uids), ensure_ascii=False),
        "sec_last_rev: " + json.dumps(
            {
                sec["sec_id"]: {"rev_oid": oid, "rev_seq": rev_seq}
                for sec in sections
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        f"updated_at: {updated_at}",
        "last_actor: opencode/tech-lead",
        'last_model: "test-model"',
    ]
    lines.extend(frontmatter_extra)
    lines.extend([
        "---",
        "",
        "## 1. 知识脉络总纲 (Pedagogical Spine)",
        f"- 核心定论 (Summary): {summary}",
        "- 章节脉络 (Chapters):",
    ])
    for sec in sections:
        lines.append(
            f"  - [{sec['sec_id']}] {sec['title']} ({sec['role']}) — {sec['insight']}"
        )
    lines.extend(["", "## 2. 专题教程正文 (Tutorial Chapters)"])
    for sec in sections:
        lines.append("")
        lines.append(
            f"### [{sec['sec_id']}] (role={sec['role']}) {sec['title']}"
        )
        lines.append(f"- 核心洞察: {sec['insight']}")
        body_lines = str(sec.get("body", "")).split("\n")
        lines.append(f"- 正文: {body_lines[0]}")
        for cont in body_lines[1:]:
            if cont.startswith(("#", "-", "\\")):
                cont = "\\" + cont
            lines.append(f"  {cont}")
        for idx, example in enumerate(sec.get("examples") or [], 1):
            lines.append(f"- 典型例证 {idx}: {example['title']}")
            lines.append(f"  - 场景: {example['scenario']}")
            lines.append(f"  - 结论: {example['takeaway']}")
    lines.extend([
        "",
        "## 3. 知识关系与溯源锚点 (Relations & Frozen Provenance)",
        "",
        "### 关联知识边 (Semantic Relations)",
    ])
    for rel in relations:
        line = f"- [{rel['type']}] {rel['target_slug']} ({rel['target_uid']})"
        if rel.get("note"):
            line += f" — {rel['note']}"
        lines.append(line)
    lines.extend(["", "### 冻结来源锚点 (Frozen Origin Topics)"])
    for origin in origin_topics:
        line = f"- {origin['topic_id']} ({origin['topic_uid']})"
        if origin.get("summary"):
            line += f" — {origin['summary']}"
        lines.append(line)
    lines.append("")
    return "\n".join(lines)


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
    lines.extend([
        f"category: {category}",
        f"summary: {summary}",
        f"valid_for: {valid_for}",
        f"status: {status}",
        f"updated_at: {updated_at}",
    ])
    if legacy:
        lines.append(
            "legacy_slugs: [" + ", ".join(f'"{s}"' for s in legacy) + "]"
        )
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


class KdMigrateTestCase(unittest.TestCase):
    """隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self.tmp_root = Path(
            tempfile.mkdtemp(prefix="knowledgedock-kd-mig-")
        ).resolve()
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

    # ---- 运行与观測辅助 ----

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

    def make_store(self, name="store"):
        root = self.workspace_dir / name / kd.KD_STORE_DIRNAME
        store, _created = kd.initialize_store(root)
        return store

    def build_legacy(
        self, name, doc_texts, *, k_revs=(), tombstones=None
    ):
        """在临时目录合成旧版父 store（knowledge/ + k_revs/ + tombstones/）。"""
        root = self.tmp_root / name
        knowledge = root / "knowledge"
        knowledge.mkdir(parents=True, exist_ok=True)
        for filename, text in doc_texts.items():
            (knowledge / filename).write_text(text, encoding="utf-8")
        for krev_name in k_revs:
            krev_dir = root / "k_revs"
            krev_dir.mkdir(parents=True, exist_ok=True)
            (krev_dir / krev_name).write_text(
                f"<!-- topicdock-krev: {{}} -->\n\n# Knowledge Revision\n",
                encoding="utf-8",
            )
        if tombstones is not None:
            tomb_dir = root / "tombstones"
            tomb_dir.mkdir(parents=True, exist_ok=True)
            (tomb_dir / "index.json").write_text(
                json.dumps(
                    {"v": 1, "tombstones": tombstones},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        return root, knowledge

    def snapshot_dir(self, path: Path) -> dict:
        state = {}
        root = Path(path)
        if not root.is_dir():
            return state
        for file_path in sorted(root.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(root).as_posix()
                state[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()
        return state

    def store_tree(self, store):
        """knowledgedock store 工作区文件 + undo 条目快照（排除派生 DB / 锁 / .dirty）。"""
        state = {}
        for path in sorted(store.root.rglob("*")):
            rel = path.relative_to(store.root).as_posix()
            if rel.startswith(kd.KD_STATE_DIRNAME + "/") and not (
                rel.startswith(kd.KD_STATE_DIRNAME + "/undo/")
                and rel.endswith(".json")
            ):
                continue
            if path.is_file():
                state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        return state

    def run_migrate(self, store, knowledge_dir, *extra, expected_code=0):
        return self.run_json(
            [
                "migrate-topicdock",
                "--from",
                str(knowledge_dir),
                "--store-dir",
                str(store.root),
                *extra,
                "--json",
            ],
            expected_code=expected_code,
        )

    def write_doc(self, store, slug, **kwargs):
        path = store.docs_dir / f"{slug}.md"
        path.write_text(make_doc_text(**kwargs), encoding="utf-8")
        return path

    def write_book(self, store, book_id, **kwargs):
        path = store.books_dir / f"{book_id}.md"
        path.write_text(make_book_text(book_id=book_id, **kwargs), encoding="utf-8")
        return path

    def write_capture(self, store, slug, capture_id=CAPTURE_ID_1, **kwargs):
        slug_dir = store.captures_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        path = slug_dir / f"{capture_id}.md"
        kwargs.setdefault("target_slug", slug)
        path.write_text(make_capture_text(**kwargs), encoding="utf-8")
        return path


# ---- AC3：全量迁移 / 0 边 / 异常规范 / pending 矩阵 / oracle ----


class TestMigrateTopicdock(KdMigrateTestCase):
    def _fixture_18_docs(self):
        hub1_uid = uid(1)
        hub2_uid = uid(2)
        docs = {}
        hubs = [
            dict(
                k_slug="agent-memory",
                k_uid=hub1_uid,
                title="Agent 记忆主篇",
                domain="llm-engineering",
                aliases=["记忆", "memory"],
                summary="主篇总纲：记忆分层与整合。",
                valid_for="长期记忆系统",
                absorbed_uids=[uid(801), uid(802)],
                updated_at="2026-12-01T00:00:00Z",
                origin_topics=[{
                    "topic_id": "topic-1",
                    "topic_uid": uid(901),
                    "summary": "记忆维度来源摘要",
                }],
                sections=make_legacy_sections("记忆主篇", 2),
                relations=[],
            ),
            dict(
                k_slug="retrieval-engine",
                k_uid=hub2_uid,
                title="检索引擎主篇",
                domain="retrieval",
                aliases=["检索", "retrieval"],
                summary="主篇总纲：检索分层与打分。",
                valid_for="SQLite FTS5 环境",
                updated_at="2026-12-01T00:00:00Z",
                origin_topics=[{
                    "topic_id": "topic-2",
                    "topic_uid": uid(902),
                    "summary": "检索维度来源摘要",
                }],
                sections=make_legacy_sections("检索主篇", 2),
                relations=[],
            ),
        ]
        for spec in hubs:
            docs[spec["k_slug"] + ".md"] = make_legacy_doc_text(**spec)
        companion_specs = [
            (
                "memory-granularity", hub1_uid, "agent-memory",
                "llm-engineering", "2026-12-04T00:00:00Z",
            ),
            (
                "memory-synaptic", hub1_uid, "agent-memory",
                "llm-engineering", "2026-12-02T00:00:00Z",
            ),
            (
                "memory-consolidation", hub1_uid, "agent-memory",
                "llm-engineering", "2026-12-03T00:00:00Z",
            ),
            (
                "memory-decay", hub1_uid, "agent-memory",
                "llm-engineering", "2026-12-02T00:00:00Z",
            ),
            (
                "bm25-ranking", hub2_uid, "retrieval-engine",
                "retrieval", "2026-12-05T00:00:00Z",
            ),
            (
                "fts5-indexing", hub2_uid, "retrieval-engine",
                "retrieval", "2026-12-04T00:00:00Z",
            ),
            (
                "query-expansion", hub2_uid, "retrieval-engine",
                "retrieval", "2026-12-03T00:00:00Z",
            ),
            (
                "hybrid-recall", hub2_uid, "retrieval-engine",
                "retrieval", "2026-12-02T00:00:00Z",
            ),
        ]
        for index, (slug, hub_uid, hub_slug, domain, updated) in enumerate(
            companion_specs, 1
        ):
            relations = [{
                "type": "extends",
                "target_slug": hub_slug,
                "target_uid": hub_uid,
                "note": f"{slug} 深入拆解主篇",
            }]
            if slug == "memory-granularity":
                relations.append({
                    "type": "related",
                    "target_slug": "retrieval-engine",
                    "target_uid": hub2_uid,
                    "note": "与检索引擎主篇横向关联",
                })
            docs[slug + ".md"] = make_legacy_doc_text(
                k_uid=uid(10 + index),
                k_slug=slug,
                title=f"{slug} 专题",
                domain=domain,
                aliases=[f"{slug}-alias"],
                summary=f"{slug} 摘要。",
                valid_for=f"{slug} 适用边界",
                updated_at=updated,
                sections=make_legacy_sections(slug, 1),
                relations=relations,
            )
        standalone_slugs = [
            ("standalone-one", "architecture-principles", []),
            ("standalone-two", "architecture-principles", []),
            ("standalone-three", "architecture-principles", []),
            ("standalone-four", "python", []),
            ("standalone-five", "python", []),
            ("standalone-six", "python", [
                {
                    "type": "related",
                    "target_slug": "agent-memory",
                    "target_uid": hub1_uid,
                    "note": "与记忆主篇的横向关系",
                },
            ]),
            ("standalone-seven", "python", [
                {
                    "type": "requires",
                    "target_slug": "retrieval-engine",
                    "target_uid": hub2_uid,
                    "note": "依赖检索引擎主篇",
                },
            ]),
            ("standalone-eight", "misc", []),
        ]
        for offset, (slug, domain, relations) in enumerate(standalone_slugs):
            docs[slug + ".md"] = make_legacy_doc_text(
                k_uid=uid(100 + offset),
                k_slug=slug,
                title=f"{slug} 标题",
                domain=domain,
                aliases=[f"{slug}-tag"],
                summary=f"{slug} 摘要。",
                valid_for=f"{slug} 适用边界",
                updated_at=f"2026-11-{10 + offset:02d}T00:00:00Z",
                sections=make_legacy_sections(slug, 1),
                relations=relations,
            )
        return docs, hub1_uid, hub2_uid

    def test_full_18_doc_fixture_books_oracle_skipped_source_untouched(self):
        docs, _hub1_uid, _hub2_uid = self._fixture_18_docs()
        self.assertEqual(len(docs), 18)
        legacy_root, knowledge_dir = self.build_legacy(
            "legacy-full",
            docs,
            k_revs=["krev-0123456789abcdef.md"],
            tombstones={
                uid(701): {
                    "kind": "knowledge",
                    "slug": "old-deleted",
                    "deleted_at": "2026-12-01T00:00:00Z",
                    "max_rev_seq": 1,
                    "last_rev_oid": "v1:" + "a" * 64,
                    "covered_oids": [],
                    "absorbed_uids": [],
                    "merged_into_uid": "",
                },
                uid(702): {
                    "kind": "topic",
                    "slug": "old-topic",
                    "deleted_at": "2026-12-01T00:00:00Z",
                    "max_rev_seq": 1,
                    "last_rev_oid": "v1:" + "b" * 64,
                    "covered_oids": [],
                    "absorbed_uids": [],
                    "merged_into_uid": "",
                },
            },
        )
        before_source = self.snapshot_dir(legacy_root)
        store = self.make_store("full")
        payload = self.run_migrate(
            store,
            knowledge_dir,
            "--books-from-extends",
            "--mark-raw",
            "memory-decay,standalone-one",
        )
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["docs_created"], 18)
        self.assertEqual(payload["books_created"], 2)
        self.assertEqual(payload["source_writes"], 0)
        self.assertTrue(payload["oracle"]["passed"])
        self.assertEqual(payload["oracle"]["docs_checked"], 18)
        self.assertEqual(payload["oracle"]["uncovered"], [])
        self.assertEqual(payload["oracle"]["structural_failures"], [])
        self.assertGreater(payload["oracle"]["units_checked"], 18)

        # 源目录（含父 store 的 k_revs/tombstones）0 写入
        self.assertEqual(self.snapshot_dir(legacy_root), before_source)

        # 18 篇全部为合法原生 knowledgedock 文档
        scanned, invalid = kd.scan_docs(store)
        self.assertEqual(invalid, [])
        self.assertEqual(len(scanned), 18)
        by_slug = {doc.slug: doc for doc in scanned}
        self.assertEqual(set(by_slug), {name[:-3] for name in docs})
        for name in docs:
            slug = name[:-3]
            doc = by_slug[slug]
            parse = kd.parse_doc_text(
                (store.docs_dir / f"{slug}.md").read_text(encoding="utf-8"),
                slug=slug,
            )
            self.assertEqual(parse.k_uid, doc.k_uid)
        # 原始 k_uid 保留
        self.assertEqual(by_slug["agent-memory"].k_uid, uid(1))
        self.assertEqual(by_slug["retrieval-engine"].k_uid, uid(2))
        # status：--mark-raw 命中 raw，其余 curated
        self.assertEqual(by_slug["memory-decay"].status, kd.KD_STATUS_RAW)
        self.assertEqual(by_slug["standalone-one"].status, kd.KD_STATUS_RAW)
        self.assertEqual(by_slug["agent-memory"].status, kd.KD_STATUS_CURATED)

        # 关系转换为 `> [!补充]` + [[slug]] 链接
        granularity = by_slug["memory-granularity"].body
        self.assertIn("> [!补充]", granularity)
        self.assertIn("[[agent-memory]]", granularity)
        self.assertIn("[[retrieval-engine]]", granularity)
        self.assertIn("与检索引擎主篇横向关联", granularity)
        standalone_six = by_slug["standalone-six"].body
        self.assertIn("> [!补充]", standalone_six)
        self.assertIn("[[agent-memory]]", standalone_six)
        self.assertIn("[[retrieval-engine]]", by_slug["standalone-seven"].body)

        # 书籍：顶层 Hub 规则 + chapters 排序 (updated_at ASC, slug ASC)
        books, invalid_books = kd.scan_books(store)
        self.assertEqual(invalid_books, [])
        book_by_id = {book.book_id: book for book in books}
        self.assertEqual(set(book_by_id), {"agent-memory", "retrieval-engine"})
        hub1_book = book_by_id["agent-memory"]
        self.assertEqual(hub1_book.title, "Agent 记忆主篇")
        self.assertEqual(hub1_book.category, "llm-engineering")
        self.assertEqual(
            [e.target_slug for _pt, es in hub1_book.parts for e in es],
            [
                "agent-memory",
                "memory-decay",
                "memory-synaptic",
                "memory-consolidation",
                "memory-granularity",
            ],
        )
        hub2_book = book_by_id["retrieval-engine"]
        self.assertEqual(hub2_book.title, "检索引擎主篇")
        self.assertEqual(hub2_book.category, "retrieval")
        self.assertEqual(
            [e.target_slug for _pt, es in hub2_book.parts for e in es],
            [
                "retrieval-engine",
                "hybrid-recall",
                "query-expansion",
                "fts5-indexing",
                "bm25-ranking",
            ],
        )
        # 0-in/0-out 独立文档永不成为书
        self.assertNotIn("standalone-one", book_by_id)

        # 跳过元数据报告四类齐全
        skipped = payload["skipped_metadata"]
        self.assertEqual(set(skipped), {
            "k_revs", "absorbed_uids", "origin_topics", "tombstones"
        })
        self.assertEqual(skipped["k_revs"]["count"], 1)
        self.assertTrue(skipped["k_revs"]["files"])
        self.assertEqual(skipped["absorbed_uids"]["count"], 2)
        self.assertIn("agent-memory", skipped["absorbed_uids"]["by_doc"])
        self.assertEqual(skipped["origin_topics"]["count"], 2)
        self.assertIn("agent-memory", skipped["origin_topics"]["by_doc"])
        self.assertEqual(skipped["tombstones"]["count"], 2)
        self.assertEqual(skipped["tombstones"]["knowledge_count"], 1)
        self.assertTrue(skipped["tombstones"]["ledger_present"])

        # undo 已提交且可回滚整单创建
        self.assertEqual(payload["undo_state"], "committed")
        self.assertEqual(len(list(store.undo_dir.glob("*.json"))), 1)
        undo_payload = self.run_json([
            "undo", "--store-dir", str(store.root), "--json"
        ])
        self.assertEqual(undo_payload["resolved"][0]["op"], "migrate_topicdock")
        scanned_after, _invalid = kd.scan_docs(store)
        self.assertEqual(scanned_after, [])
        books_after, _invalid = kd.scan_books(store)
        self.assertEqual(books_after, [])

    def test_zero_edges_fixture_creates_zero_books(self):
        docs = {
            "solo-one.md": make_legacy_doc_text(
                k_uid=uid(31), k_slug="solo-one", title="独立一",
                domain="misc", sections=make_legacy_sections("独立一"),
            ),
            "solo-two.md": make_legacy_doc_text(
                k_uid=uid(32), k_slug="solo-two", title="独立二",
                domain="misc", sections=make_legacy_sections("独立二"),
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-zero", docs)
        store = self.make_store("zero")
        payload = self.run_migrate(store, knowledge_dir, "--books-from-extends")
        self.assertEqual(payload["docs_created"], 2)
        self.assertEqual(payload["books_created"], 0)
        self.assertEqual(payload["books"], [])
        books, invalid = kd.scan_books(store)
        self.assertEqual(books, [])
        self.assertEqual(invalid, [])

    def test_anomalous_slug_and_domain_normalized_and_logged(self):
        docs = {
            "Legacy_Slug.md": make_legacy_doc_text(
                k_uid=uid(41), k_slug="Legacy_Slug",
                title="异常 slug 文档", domain="Data Science!",
                aliases=["异常"], summary="异常摘要",
                sections=make_legacy_sections("异常甲"),
            ),
            "旧版_知识.md": make_legacy_doc_text(
                k_uid=uid(42), k_slug="旧版_知识",
                title="非 ASCII slug 文档", domain="",
                aliases=["非ascii"], summary="非ASCII摘要",
                sections=make_legacy_sections("异常乙"),
            ),
            "success.md": make_legacy_doc_text(
                k_uid=uid(43), k_slug="success-doc",
                title="正常文档", domain="retrieval",
                aliases=["正常"], summary="正常摘要",
                sections=make_legacy_sections("正常"),
            ),
            # 合法 slug 冲突：第二篇保留原始合法 slug 于 legacy_slugs
            "dup-a.md": make_legacy_doc_text(
                k_uid=uid(44), k_slug="dup-slug",
                title="重复甲", domain="misc",
                sections=make_legacy_sections("重复甲"),
            ),
            "dup-b.md": make_legacy_doc_text(
                k_uid=uid(45), k_slug="dup-slug",
                title="重复乙", domain="misc",
                sections=make_legacy_sections("重复乙"),
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-anom", docs)
        store = self.make_store("anom")
        payload = self.run_migrate(store, knowledge_dir)
        self.assertEqual(payload["docs_created"], 5)
        self.assertEqual(payload["books_created"], 0)
        self.assertTrue(payload["oracle"]["passed"])
        docs_by_slug = {d["slug"]: d for d in payload["documents"]}
        # 合法 slug 保留原样
        self.assertIn("success-doc", docs_by_slug)
        self.assertEqual(docs_by_slug["success-doc"]["category"], "retrieval")
        # 异常 slug 规范化
        self.assertIn("legacy-slug", docs_by_slug)
        self.assertEqual(docs_by_slug["legacy-slug"]["category"], "data-science")
        zhe_doc = next(
            d for d in payload["documents"] if d["k_uid"] == uid(42)
        )
        self.assertRegex(zhe_doc["slug"], r"^[a-z0-9][a-z0-9-]{0,63}$")
        self.assertEqual(zhe_doc["category"], "general")
        # 原始异常 slug 记录在迁移报告（规范化映射）
        norm_by_uid = {item["k_uid"]: item for item in payload["slug_normalizations"]}
        self.assertEqual(norm_by_uid[uid(41)]["original"], "Legacy_Slug")
        self.assertEqual(norm_by_uid[uid(41)]["normalized"], "legacy-slug")
        self.assertEqual(norm_by_uid[uid(42)]["original"], "旧版_知识")
        self.assertEqual(
            norm_by_uid[uid(42)]["normalized"], zhe_doc["slug"]
        )
        # domain 映射日志
        domain_by_slug = {item["slug"]: item for item in payload["domain_mapping"]}
        self.assertEqual(
            domain_by_slug["legacy-slug"]["from"], "Data Science!"
        )
        self.assertEqual(domain_by_slug["legacy-slug"]["to"], "data-science")
        self.assertFalse(domain_by_slug["legacy-slug"]["fallback"])
        self.assertEqual(domain_by_slug[zhe_doc["slug"]]["from"], "")
        self.assertEqual(domain_by_slug[zhe_doc["slug"]]["to"], "general")
        self.assertTrue(domain_by_slug[zhe_doc["slug"]]["fallback"])
        self.assertNotIn("success-doc", domain_by_slug)
        # 冲突合法 slug 第二篇规范化；原 slug 是另一篇的 live slug → 只记报告，
        # 绝不写入 legacy_slugs（否则会污染 book_neighbors）。
        dup_b = next(d for d in payload["documents"] if d["k_uid"] == uid(45))
        self.assertEqual(dup_b["slug"], "dup-slug-2")
        self.assertEqual(dup_b["legacy_slugs"], [])
        self.assertNotIn("dup-slug-2", payload["legacy_slugs"])
        self.assertEqual(payload["legacy_slugs"], {})
        norm_dup = norm_by_uid[uid(45)]
        self.assertEqual(norm_dup["original"], "dup-slug")
        self.assertEqual(norm_dup["normalized"], "dup-slug-2")
        self.assertFalse(norm_dup["legacy_slug_persisted"])
        self.assertEqual(norm_dup["reason"], "collision")
        self.assertEqual(norm_by_uid[uid(41)]["reason"], "invalid_slug_grammar")
        doc_b = kd.parse_doc_text(
            (store.docs_dir / "dup-slug-2.md").read_text(encoding="utf-8"),
            slug="dup-slug-2",
        )
        self.assertEqual(doc_b.legacy_slugs, [])
        scanned, invalid = kd.scan_docs(store)
        self.assertEqual(invalid, [])
        self.assertEqual(len(scanned), 5)
        # 书只引用 dup-slug：dup-slug-2 不可报告该书为邻居，dup-slug 可以。
        self.write_book(
            store,
            "dup-book",
            category="misc",
            entries=(("dup-slug", "", "重复甲", ""),),
        )
        self.run_json([
            "index", "--store-dir", str(store.root), "--json"
        ])
        read_second = self.run_json([
            "read", "dup-slug-2", "--store-dir", str(store.root), "--json"
        ])
        self.assertEqual(read_second["book_neighbors"], [])
        read_first = self.run_json([
            "read", "dup-slug", "--store-dir", str(store.root), "--json"
        ])
        self.assertTrue(any(
            item["book_id"] == "dup-book"
            for item in read_first["book_neighbors"]
        ))

    # ---- F2：未知 frontmatter / 非 mechanism role / 多 relation 类型 ---- ----

    def test_unknown_frontmatter_roles_and_relation_types_preserved(self):
        docs = {
            "alpha-doc.md": make_legacy_doc_text(
                k_uid=uid(201), k_slug="alpha-doc",
                title="角色与未知键文档", domain="misc",
                sections=[
                    {
                        "sec_id": "S1", "role": "principle",
                        "title": "原则小节", "insight": "原则洞察",
                        "body": "原则正文。",
                        "examples": [{
                            "title": "原则例", "scenario": "原则场景",
                            "takeaway": "原则结论",
                        }],
                    },
                    {
                        "sec_id": "S2", "role": "pitfall",
                        "title": "陷阱小节", "insight": "陷阱洞察",
                        "body": "陷阱正文。",
                        "examples": [{
                            "title": "陷阱例", "scenario": "陷阱场景",
                            "takeaway": "陷阱结论",
                        }],
                    },
                ],
                relations=[
                    {
                        "type": "requires", "target_slug": "beta-doc",
                        "target_uid": uid(202), "note": "依赖乙文档",
                    },
                    {
                        "type": "contrasts", "target_slug": "gamma-doc",
                        "target_uid": uid(203), "note": "对照丙文档",
                    },
                ],
                frontmatter_extra=(
                    "custom_meta: 保留未知键值",
                    'obsidian_extra: ["a", "b"]',
                ),
            ),
            "beta-doc.md": make_legacy_doc_text(
                k_uid=uid(202), k_slug="beta-doc", title="乙文档",
                domain="misc", sections=make_legacy_sections("乙"),
            ),
            "gamma-doc.md": make_legacy_doc_text(
                k_uid=uid(203), k_slug="gamma-doc", title="丙文档",
                domain="misc", sections=make_legacy_sections("丙"),
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-extra", docs)
        store = self.make_store("extra")
        payload = self.run_migrate(store, knowledge_dir)
        self.assertEqual(payload["docs_created"], 3)
        self.assertTrue(payload["oracle"]["passed"])
        alpha_path = store.docs_dir / "alpha-doc.md"
        alpha = kd.parse_doc_text(
            alpha_path.read_text(encoding="utf-8"), slug="alpha-doc"
        )
        # 未知 frontmatter 键经 raw_blocks 原样保留并可往返
        self.assertEqual(
            alpha.raw_blocks,
            [
                "custom_meta: 保留未知键值",
                'obsidian_extra: ["a", "b"]',
            ],
        )
        roundtrip = kd.parse_doc_text(
            kd.render_doc_text(alpha), slug="alpha-doc"
        )
        self.assertEqual(roundtrip.raw_blocks, alpha.raw_blocks)
        # sec_id 与语义 role 保留在标准 Markdown 标题中
        self.assertIn("sec_id=S1", alpha.body)
        self.assertIn("role=principle", alpha.body)
        self.assertIn("sec_id=S2", alpha.body)
        self.assertIn("role=pitfall", alpha.body)
        self.assertIn("原则洞察", alpha.body)
        self.assertIn("陷阱结论", alpha.body)
        # 多 relation 类型全部保留（含 [type] 与链接目标）
        self.assertIn("[[beta-doc]]", alpha.body)
        self.assertIn("[requires]", alpha.body)
        self.assertIn("[[gamma-doc]]", alpha.body)
        self.assertIn("[contrasts]", alpha.body)
        self.assertIn("依赖乙文档", alpha.body)
        self.assertIn("对照丙文档", alpha.body)
        # 直接检查 alpha 的 oracle 内容单元：钉死五类新增单元全部存在
        legacy_alpha = kd._kd_parse_legacy_doc_text(
            docs["alpha-doc.md"], filename_stem="alpha-doc"
        )
        units = kd._kd_migration_content_units(legacy_alpha, {}, {})
        labels = {label for label, _text in units}
        self.assertTrue({
            "frontmatter_extra_key",
            "frontmatter_extra_line",
            "section_sec_id",
            "section_role",
            "relation_type",
        } <= labels)
        for expected_tuple in (
            ("frontmatter_extra_key", "custom_meta"),
            ("frontmatter_extra_key", "obsidian_extra"),
            ("frontmatter_extra_line", "custom_meta: 保留未知键值"),
            ("frontmatter_extra_line", 'obsidian_extra: ["a", "b"]'),
            ("section_sec_id", "S1"),
            ("section_sec_id", "S2"),
            ("section_role", "principle"),
            ("section_role", "pitfall"),
            ("relation_type", "requires"),
            ("relation_type", "contrasts"),
        ):
            self.assertIn(expected_tuple, units)
        self.assertGreaterEqual(payload["oracle"]["units_checked"], 30)

    def test_unknown_frontmatter_core_key_collision_fails_closed_named(self):
        docs = {
            "collide-doc.md": make_legacy_doc_text(
                k_uid=uid(211), k_slug="collide-doc",
                title="键冲突文档", domain="misc",
                sections=make_legacy_sections("冲突"),
                frontmatter_extra=("category: legacy-冲突值",),
            ),
            "ok-doc.md": make_legacy_doc_text(
                k_uid=uid(212), k_slug="ok-doc",
                title="正常文档", domain="misc",
                sections=make_legacy_sections("正常"),
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-collide", docs)
        store = self.make_store("collide")
        before = self.store_tree(store)
        payload = self.run_migrate(store, knowledge_dir, expected_code=7)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertIn("frontmatter_conflicts", payload["error"])
        self.assertIn("kd-core-key-collision", payload["error"])
        self.assertIn("category", payload["error"])
        self.assertIn("collide-doc", payload["error"])
        self.assertEqual(self.store_tree(store), before)
        self.assertEqual(list(store.undo_dir.glob("*.json")), [])

    def test_surviving_pending_fixture_matrix(self):
        base_doc = {
            "doc-pending.md": make_legacy_doc_text(
                k_uid=uid(51), k_slug="doc-pending",
                title="待迁文档", domain="misc",
                sections=make_legacy_sections("待迁"),
            ),
        }
        case_index = {"n": 0}

        def fresh_case(pending_writes):
            case_index["n"] += 1
            idx = case_index["n"]
            legacy_root, knowledge_dir = self.build_legacy(
                f"legacy-pending-{idx}", base_doc
            )
            for relative, content in pending_writes.items():
                target = legacy_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, str):
                    target.write_text(content, encoding="utf-8")
                else:
                    target.write_text(
                        json.dumps(content, ensure_ascii=False),
                        encoding="utf-8",
                    )
            store = self.make_store(f"pending-store-{idx}")
            return legacy_root, knowledge_dir, store

        def assert_refused(pending_writes, label):
            with self.subTest(label=label):
                legacy_root, knowledge_dir, store = fresh_case(pending_writes)
                before_source = self.snapshot_dir(legacy_root)
                before_store = self.store_tree(store)
                payload = self.run_migrate(
                    store, knowledge_dir, expected_code=7
                )
                self.assertEqual(payload["status"], "INVALID_INPUT")
                self.assertIn("pending", payload["error"])
                self.assertEqual(self.store_tree(store), before_store)
                self.assertEqual(self.snapshot_dir(legacy_root), before_source)

        def assert_allowed(pending_writes, label, *extra):
            with self.subTest(label=label):
                legacy_root, knowledge_dir, store = fresh_case(pending_writes)
                before_source = self.snapshot_dir(legacy_root)
                payload = self.run_migrate(
                    store, knowledge_dir, *extra, expected_code=0
                )
                self.assertEqual(payload["docs_created"], 1)
                self.assertEqual(payload["source_writes"], 0)
                self.assertEqual(self.snapshot_dir(legacy_root), before_source)

        # 直播槽 k_delete / k_merge 墓碑 pending
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "k_delete",
                    "deleted_uids": [uid(999)],
                    "ledger": {},
                    "target_ledger_sha": "0" * 64,
                    "deferred": [],
                }
            },
            "live-k_delete",
        )
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "k_merge",
                    "dst_k_uid": uid(1), "dst_slug": "dst",
                    "new_rev_oid": "v1:" + "c" * 64,
                    "old_dst_md_path": "knowledge/x.md",
                    "old_dst_md": "", "old_dst_md_sha": "0" * 64,
                    "new_dst_md_sha": "1" * 64,
                    "new_krev_path": "k_revs/krev-x.md",
                    "created_krev": False, "new_krev_sha": "2" * 64,
                    "deleted_uids": [uid(2)], "ledger": {},
                    "deferred": [],
                }
            },
            "live-k_merge",
        )
        # 迁移后的 -legacy 与 -legacy-N 名称（内容无关，存在即拒）
        assert_refused(
            {".topicdock-tombstone-pending-legacy.json": "{}"},
            "relocated-tombstone-legacy",
        )
        assert_refused(
            {".topicdock-tombstone-pending-legacy-2.json": "{}"},
            "relocated-tombstone-legacy-2",
        )
        assert_refused(
            {".topicdock-amend-pending-legacy.json": "{}"},
            "relocated-amend-legacy",
        )
        assert_refused(
            {".topicdock-amend-pending-legacy-2.json": "{}"},
            "relocated-amend-legacy-2",
        )
        # k_entries 形式：list 与 dict-of-entries
        k_entry = {
            "k_slug": "doc-pending", "k_uid": uid(51),
            "old_rev_oid": "v1:" + "d" * 64,
            "new_rev_oid": "v1:" + "e" * 64,
            "expected_md_sha": "f" * 64,
        }
        assert_refused(
            {
                ".topicdock-amend-pending.json": {
                    "hop_id": "", "expected_sha": "",
                    "k_entries": [k_entry],
                }
            },
            "amend-k_entries-list",
        )
        assert_refused(
            {
                ".topicdock-amend-pending.json": {
                    "hop_id": "", "expected_sha": "",
                    "k_entries": {"doc-pending": k_entry},
                }
            },
            "amend-k_entries-dict",
        )
        # knowledge-bearing import_propagate（plan kind=knowledge）
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "import_propagate",
                    "ledger": {},
                    "target_ledger_sha": "0" * 64,
                    "deferred": [],
                    "plan": [{
                        "kind": "knowledge", "uid": uid(77),
                        "slug": "doc-pending", "action": "unlink",
                        "md_path": "knowledge/doc-pending.md",
                        "expected_md_sha": "0" * 64,
                    }],
                }
            },
            "import_propagate-knowledge-plan",
        )
        # knowledge-bearing import_propagate（deferred 路径在 knowledge/ 下）
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "import_propagate",
                    "ledger": {},
                    "target_ledger_sha": "0" * 64,
                    "plan": [{
                        "kind": "topic", "topic_id": "t1",
                        "action": "delete_topic",
                        "md_path": "topics/t1.md",
                        "expected_md_sha": "0" * 64,
                        "dead_hops": [],
                    }],
                    "deferred": [{
                        "path": "knowledge/doc-pending.md",
                        "expected_sha": "0" * 64,
                    }],
                }
            },
            "import_propagate-knowledge-deferred",
        )
        # import_propagate：plan 项缺省 kind（旧版 execute 默认 knowledge），
        # 且无 deferred / old_dst_md_path 知识路径 → 隔离 missing-kind 谓词
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "import_propagate",
                    "ledger": {},
                    "target_ledger_sha": "0" * 64,
                    "deferred": [],
                    "plan": [{
                        "uid": uid(78),
                        "slug": "doc-pending",
                        "action": "unlink",
                        "md_path": "topics/t1.md",
                        "expected_md_sha": "0" * 64,
                    }],
                }
            },
            "import_propagate-missing-kind-only",
        )
        # import_propagate：plan/deferred 显式纯 topic / 空，仅 old_dst_md_path
        # 指向 k_revs/ → 必须到达并命中尾端路径谓词
        assert_refused(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "import_propagate",
                    "ledger": {},
                    "target_ledger_sha": "0" * 64,
                    "deferred": [],
                    "old_dst_md_path": "k_revs/krev-0123456789abcdef.md",
                    "plan": [{
                        "kind": "topic", "topic_id": "t1",
                        "action": "delete_topic",
                        "md_path": "topics/t1.md",
                        "expected_md_sha": "0" * 64,
                        "dead_hops": [],
                    }],
                }
            },
            "import_propagate-old-dst-krevs-path-only",
        )
        # 纯 topic amend-pending（无 k_entries）不触发拒迁
        assert_allowed(
            {
                ".topicdock-amend-pending.json": {
                    "hop_id": "H1", "expected_sha": "0" * 64,
                }
            },
            "pure-topic-amend-allowed",
        )
        # 纯 topic delete 墓碑 pending 不触发拒迁
        assert_allowed(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "delete",
                    "topic_ids": ["t1"], "ledger": {},
                    "target_ledger_sha": "0" * 64, "deferred": [],
                }
            },
            "pure-topic-tombstone-allowed",
        )
        # knowledge-free import_propagate 不触发拒迁
        assert_allowed(
            {
                ".topicdock-tombstone-pending.json": {
                    "v": 2, "op": "import_propagate",
                    "ledger": {}, "target_ledger_sha": "0" * 64,
                    "deferred": [],
                    "plan": [{
                        "kind": "topic", "topic_id": "t1",
                        "action": "delete_topic",
                        "md_path": "topics/t1.md",
                        "expected_md_sha": "0" * 64,
                        "dead_hops": [],
                    }],
                }
            },
            "topic-only-import-propagate-allowed",
        )
        # --ignore-pending 覆盖拒迁
        legacy_root, knowledge_dir, store = fresh_case({
            ".topicdock-tombstone-pending.json": {
                "v": 2, "op": "k_delete",
                "deleted_uids": [uid(999)], "ledger": {},
                "target_ledger_sha": "0" * 64, "deferred": [],
            }
        })
        before_source = self.snapshot_dir(legacy_root)
        payload = self.run_migrate(
            store, knowledge_dir, "--ignore-pending", expected_code=0
        )
        self.assertEqual(payload["docs_created"], 1)
        self.assertEqual(
            [item["name"] for item in payload["pending_ignored"]],
            [".topicdock-tombstone-pending.json"],
        )
        self.assertEqual(self.snapshot_dir(legacy_root), before_source)

    def test_oracle_uncovered_unit_refuses_with_zero_kd_writes(self):
        docs = {
            "doc-oracle.md": make_legacy_doc_text(
                k_uid=uid(61), k_slug="doc-oracle",
                title="覆盖核对文档", domain="misc",
                sections=make_legacy_sections("核对", 2),
            )
        }
        legacy_root, knowledge_dir = self.build_legacy("legacy-oracle", docs)
        store = self.make_store("oracle")
        before_source = self.snapshot_dir(legacy_root)
        before_store = self.store_tree(store)
        original = kd._kd_migration_content_units

        def injected_units(legacy, slug_by_uid, slug_by_orig):
            return list(original(legacy, slug_by_uid, slug_by_orig)) + [
                ("injected", "INJECTED-UNCOVERED-UNIT-XYZ")
            ]

        kd._kd_migration_content_units = injected_units
        self.addCleanup(
            setattr, kd, "_kd_migration_content_units", original
        )
        payload = self.run_migrate(store, knowledge_dir, expected_code=7)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertIn("INJECTED-UNCOVERED-UNIT-XYZ", payload["error"])
        self.assertIn("覆盖核对失败", payload["error"])
        # 整单拒绝：0 knowledgedock 写入、0 undo 条目、源目录不变
        self.assertEqual(self.store_tree(store), before_store)
        self.assertEqual(list(store.undo_dir.glob("*.json")), [])
        self.assertEqual(self.snapshot_dir(legacy_root), before_source)

    def test_transitive_companion_chain_assigned_to_reachable_hub(self):
        hub_uid = uid(301)
        mid_uid = uid(302)
        docs = {
            "root-hub.md": make_legacy_doc_text(
                k_uid=hub_uid, k_slug="root-hub", title="根 Hub",
                domain="misc", updated_at="2026-12-01T00:00:00Z",
                sections=make_legacy_sections("根"),
            ),
            "mid-doc.md": make_legacy_doc_text(
                k_uid=mid_uid, k_slug="mid-doc", title="中间伴生",
                domain="misc", updated_at="2026-12-03T00:00:00Z",
                sections=make_legacy_sections("中"),
                relations=[{
                    "type": "extends", "target_slug": "root-hub",
                    "target_uid": hub_uid, "note": "中间指向根 Hub",
                }],
            ),
            "leaf-doc.md": make_legacy_doc_text(
                k_uid=uid(303), k_slug="leaf-doc", title="叶子伴生",
                domain="misc", updated_at="2026-12-02T00:00:00Z",
                sections=make_legacy_sections("叶"),
                relations=[{
                    "type": "extends", "target_slug": "mid-doc",
                    "target_uid": mid_uid, "note": "叶子指向中间伴生",
                }],
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-transitive", docs)
        store = self.make_store("transitive")
        payload = self.run_migrate(store, knowledge_dir, "--books-from-extends")
        self.assertEqual(payload["books_created"], 1)
        self.assertEqual(payload["books"][0]["book_id"], "root-hub")
        # 传递可达唯一 Hub root-hub；chapters=[hub]+伴生按 (updated_at, slug)
        self.assertEqual(
            payload["books"][0]["chapters"],
            ["root-hub", "leaf-doc", "mid-doc"],
        )

    def test_human_output_reports_normalizations_oracle_and_skipped_metadata(self):
        docs = {
            "Legacy_Anom.md": make_legacy_doc_text(
                k_uid=uid(401), k_slug="Legacy_Anom",
                title="人类输出文档", domain="Data Science!",
                aliases=["输出"], summary="输出摘要",
                sections=make_legacy_sections("输出"),
                absorbed_uids=[uid(402)],
                origin_topics=[{
                    "topic_id": "topic-out", "topic_uid": uid(403),
                    "summary": "来源摘要",
                }],
            )
        }
        _legacy_root, knowledge_dir = self.build_legacy(
            "legacy-human",
            docs,
            k_revs=["krev-aaaabbbbccccdddd.md"],
            tombstones={
                uid(404): {
                    "kind": "knowledge",
                    "slug": "old-doc",
                    "deleted_at": "2026-12-01T00:00:00Z",
                    "max_rev_seq": 1,
                    "last_rev_oid": "v1:" + "a" * 64,
                    "covered_oids": [],
                    "absorbed_uids": [],
                    "merged_into_uid": "",
                }
            },
        )
        store = self.make_store("human")
        code, out = self.run_main([
            "migrate-topicdock",
            "--from",
            str(knowledge_dir),
            "--store-dir",
            str(store.root),
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("knowledgedock: OK", out)
        self.assertIn("slug_normalizations:", out)
        self.assertIn("Legacy_Anom -> legacy-anom", out)
        self.assertIn("domain_mapping:", out)
        self.assertIn("Data Science! -> data-science", out)
        self.assertIn("oracle: passed=True", out)
        self.assertIn("skipped_metadata:", out)
        for category in ("absorbed_uids", "k_revs", "origin_topics", "tombstones"):
            self.assertIn(f"- {category}:", out)

    def test_multi_parent_dag_companion_lexicographically_smallest_hub(self):
        hub_alpha_uid = uid(71)
        hub_zeta_uid = uid(72)
        docs = {
            "zeta-hub.md": make_legacy_doc_text(
                k_uid=hub_zeta_uid, k_slug="zeta-hub",
                title="Zeta Hub", domain="misc",
                updated_at="2026-12-01T00:00:00Z",
                sections=make_legacy_sections("Zeta"),
            ),
            "alpha-hub.md": make_legacy_doc_text(
                k_uid=hub_alpha_uid, k_slug="alpha-hub",
                title="Alpha Hub", domain="misc",
                updated_at="2026-12-01T00:00:00Z",
                sections=make_legacy_sections("Alpha"),
            ),
            "shared-child.md": make_legacy_doc_text(
                k_uid=uid(73), k_slug="shared-child",
                title="多父伴生", domain="misc",
                updated_at="2026-12-02T00:00:00Z",
                sections=make_legacy_sections("伴生"),
                relations=[
                    {
                        "type": "extends",
                        "target_slug": "zeta-hub",
                        "target_uid": hub_zeta_uid,
                        "note": "指向 zeta",
                    },
                    {
                        "type": "extends",
                        "target_slug": "alpha-hub",
                        "target_uid": hub_alpha_uid,
                        "note": "指向 alpha",
                    },
                ],
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-dag", docs)
        store = self.make_store("dag")
        payload = self.run_migrate(store, knowledge_dir, "--books-from-extends")
        self.assertEqual(payload["books_created"], 2)
        by_id = {book["book_id"]: book for book in payload["books"]}
        self.assertEqual(set(by_id), {"alpha-hub", "zeta-hub"})
        # 字典序最小可达 Hub = alpha-hub
        self.assertEqual(
            by_id["alpha-hub"]["chapters"], ["alpha-hub", "shared-child"]
        )
        self.assertEqual(by_id["zeta-hub"]["chapters"], ["zeta-hub"])

    def test_explicit_book_and_mutual_exclusion(self):
        docs = {
            "doc-a.md": make_legacy_doc_text(
                k_uid=uid(81), k_slug="doc-a", title="甲",
                domain="algorithms", updated_at="2026-12-01T00:00:00Z",
                sections=make_legacy_sections("甲"),
            ),
            "doc-b.md": make_legacy_doc_text(
                k_uid=uid(82), k_slug="doc-b", title="乙",
                domain="algorithms", updated_at="2026-12-02T00:00:00Z",
                sections=make_legacy_sections("乙"),
            ),
            "doc-c.md": make_legacy_doc_text(
                k_uid=uid(83), k_slug="doc-c", title="丙",
                domain="python", updated_at="2026-12-03T00:00:00Z",
                sections=make_legacy_sections("丙"),
            ),
        }
        _root, knowledge_dir = self.build_legacy("legacy-book", docs)
        # 互斥：--books-from-extends 与 --book 同时给出 → exit 2 USAGE_ERROR
        store = self.make_store("book-excl")
        before = self.store_tree(store)
        payload = self.run_migrate(
            store,
            knowledge_dir,
            "--books-from-extends",
            "--book",
            "bk-x:某书:doc-a",
            expected_code=2,
        )
        self.assertEqual(payload["status"], "USAGE_ERROR")
        self.assertEqual(self.store_tree(store), before)
        # 显式 --book（可重复）
        payload = self.run_migrate(
            store,
            knowledge_dir,
            "--book",
            "bk-main:主书:doc-a,doc-b",
            "--book",
            "bk-extra:副书:doc-c",
        )
        self.assertEqual(payload["books_created"], 2)
        books, invalid = kd.scan_books(store)
        self.assertEqual(invalid, [])
        by_id = {book.book_id: book for book in books}
        self.assertEqual(by_id["bk-main"].title, "主书")
        self.assertEqual(by_id["bk-main"].category, "algorithms")
        self.assertEqual(
            [e.target_slug for _pt, es in by_id["bk-main"].parts for e in es],
            ["doc-a", "doc-b"],
        )
        self.assertEqual(by_id["bk-extra"].title, "副书")
        self.assertEqual(by_id["bk-extra"].category, "python")
        self.assertEqual(
            [e.target_slug for _pt, es in by_id["bk-extra"].parts for e in es],
            ["doc-c"],
        )


# ---- R1–R4 再平衡规划谓词 ----


class TestRebalancePlans(KdMigrateTestCase):
    def test_r4_cluster_book_and_overlap_merge_suggestions(self):
        store = self.make_store("r4")
        # 3 篇同 category（互不重叠）→ book 建议
        self.write_doc(
            store, "alpha-one", title="alpha one", category="algorithms",
            tags=("alpha",), summary="first item", body="甲文。\n",
        )
        self.write_doc(
            store, "beta-two", title="beta two", category="algorithms",
            tags=("beta",), summary="second item", body="乙文。\n",
        )
        self.write_doc(
            store, "gamma-three", title="gamma three", category="algorithms",
            tags=("gamma",), summary="third item", body="丙文。\n",
        )
        # 2 篇高重叠 → merge 建议
        self.write_doc(
            store, "bm25-core", title="BM25 检索算法", category="retrieval",
            tags=("bm25", "search"), summary="检索打分机制",
            body="BM25 检索算法正文一。\n",
        )
        self.write_doc(
            store, "bm25-notes", title="BM25 检索算法详解",
            category="retrieval", tags=("bm25", "search"),
            summary="检索打分机制",
            body="BM25 检索算法正文二，内容更长一些。\n",
        )
        before = self.store_tree(store)
        plan = kd.kd_plan_r4_shelf_rebalance(store)
        self.assertEqual(set(plan), {
            "book_suggestions", "merge_suggestions", "suggestions"
        })
        book_by_cat = {
            item["category"]: item for item in plan["book_suggestions"]
        }
        self.assertIn("algorithms", book_by_cat)
        self.assertEqual(
            book_by_cat["algorithms"]["slugs"],
            ["alpha-one", "beta-two", "gamma-three"],
        )
        self.assertEqual(book_by_cat["algorithms"]["kind"], "book_suggestion")
        self.assertNotIn("retrieval", book_by_cat)
        overlaps = [
            item for item in plan["merge_suggestions"]
            if {item["src_slug"], item["dst_slug"]} == {"bm25-core", "bm25-notes"}
        ]
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0]["kind"], "merge_suggestion")
        self.assertGreaterEqual(
            overlaps[0]["overlap"], kd.KD_REBALANCE_OVERLAP_THRESHOLD
        )
        self.assertIn("bm25", overlaps[0]["shared_terms"])
        self.assertEqual(plan["suggestions"], [
            *plan["book_suggestions"], *plan["merge_suggestions"]
        ])
        # 只产出建议，0 写入
        self.assertEqual(self.store_tree(store), before)

    def test_r3_split_plan_shape_no_writes(self):
        store = self.make_store("r3")
        body = (
            "直觉导言：本主题讲清楚核心判断。\n\n"
            "## 直觉\n\n直觉段落内容。\n\n"
            "## 细节一\n\n细节一正文内容。\n\n"
            "## 细节二\n\n细节二正文内容。\n"
        )
        self.write_doc(
            store, "long-doc", k_uid="k-long", title="长文档",
            category="python", tags=("split",), summary="长文摘要",
            body=body,
        )
        self.write_book(
            store, "bk", category="python",
            entries=(("long-doc", "", "长文档", "导言"),),
        )
        before = self.store_tree(store)
        plan = kd.kd_plan_r3_doc_split(
            store,
            "long-doc",
            "long-child",
            ["细节一", "细节二"],
            child_title="细节子文档",
            child_k_uid="k-child",
        )
        self.assertEqual(plan["kind"], "doc_split")
        self.assertEqual(plan["parent_slug"], "long-doc")
        self.assertEqual(plan["child_slug"], "long-child")
        self.assertEqual(plan["moved_sections"], ["细节一", "细节二"])
        self.assertEqual(plan["remaining_sections"], ["直觉"])
        parent = plan["parent"]
        self.assertIn("[[long-child]]", parent["body"])
        self.assertIn("直觉段落内容", parent["body"])
        self.assertNotIn("细节一正文内容", parent["body"])
        self.assertIn("[[long-child]]", parent["draft_text"])
        child = plan["child"]
        self.assertEqual(child["slug"], "long-child")
        self.assertEqual(child["title"], "细节子文档")
        self.assertIn("细节一正文内容", child["body"])
        self.assertIn("细节二正文内容", child["body"])
        self.assertIn("## 细节一", child["body"])
        self.assertIn("细节子文档", child["draft_text"])
        self.assertEqual(len(plan["book_insertions"]), 1)
        insertion = plan["book_insertions"][0]
        self.assertEqual(insertion["book_id"], "bk")
        self.assertEqual(insertion["relpath"], "books/bk.md")
        self.assertEqual(insertion["after_slug"], "long-doc")
        self.assertEqual(
            insertion["suggested_slugs"], ["long-doc", "long-child"]
        )
        self.assertTrue(plan["commands"])
        self.assertTrue(any(
            cmd.get("command") == "write" and cmd.get("slug") == "long-child"
            for cmd in plan["commands"]
        ))
        self.assertTrue(any(
            cmd.get("command") == "write" and cmd.get("slug") == "long-doc"
            for cmd in plan["commands"]
        ))
        self.assertTrue(any(
            cmd.get("command") == "book"
            and cmd.get("action") == "add"
            and cmd.get("target_slug") == "long-child"
            for cmd in plan["commands"]
        ))
        # 规划函数不写盘
        self.assertEqual(self.store_tree(store), before)
        self.assertEqual(self.store_tree(store), before)
        with self.assertRaises(kd.KdInvalidInputError):
            kd.kd_plan_r3_doc_split(
                store, "long-doc", "other-child", ["不存在的小节"]
            )

    def test_r1_fusion_and_r2_reorder_plans(self):
        # R1：相邻小节均很小 → section_fusion 建议
        doc = kd.parse_doc_text(
            make_doc_text(
                body=(
                    "导言。\n\n## 第一节\n\n甲。\n\n## 第二节\n\n乙。\n"
                )
            ),
            slug="fusion-doc",
        )
        fusion = kd.kd_plan_r1_section_fusion(doc)
        self.assertEqual(len(fusion), 1)
        self.assertEqual(fusion[0]["kind"], "section_fusion")
        self.assertEqual(fusion[0]["slug"], "fusion-doc")
        self.assertEqual(fusion[0]["headings"], ["第一节", "第二节"])
        big = kd.parse_doc_text(
            make_doc_text(
                body=(
                    "导言。\n\n## 大节一\n\n" + "很长的内容。" * 100 +
                    "\n\n## 大节二\n\n" + "另一段很长内容。" * 100 + "\n"
                )
            ),
            slug="big-doc",
        )
        self.assertEqual(kd.kd_plan_r1_section_fusion(big), [])
        # R2：书内被引用文档排在引用者之后 → doc_reorder 建议
        store = self.make_store("r2")
        self.write_doc(
            store, "base-doc", title="基础", category="python",
            body="基础内容。\n",
        )
        self.write_doc(
            store, "user-doc", title="引用者", category="python",
            body="见 [[base-doc]]。\n",
        )
        self.write_book(
            store, "bk", category="python",
            entries=(
                ("user-doc", "", "引用者", ""),
                ("base-doc", "", "基础", ""),
            ),
        )
        before = self.store_tree(store)
        reorder = kd.kd_plan_r2_doc_reorder(store)
        self.assertEqual(len(reorder), 1)
        self.assertEqual(reorder[0]["kind"], "doc_reorder")
        self.assertEqual(reorder[0]["book_id"], "bk")
        self.assertEqual(
            reorder[0]["suggested_order"], ["base-doc", "user-doc"]
        )
        self.assertIn(
            {"slug": "base-doc", "before": "user-doc"},
            reorder[0]["moved"],
        )
        self.assertEqual(self.store_tree(store), before)


# ---- doctor --fix-rebind ----


class TestDoctorFixRebind(KdMigrateTestCase):
    def _rebind_store(self):
        store = self.make_store("rebind")
        self.write_doc(
            store, "new-topic", k_uid="k-uid-new", title="新主题",
            category="python", body="正文。\n",
        )
        self.write_capture(
            store, "old-topic", capture_id=CAPTURE_ID_1,
            target_slug="old-topic", target_k_uid="k-uid-new",
            core="见 [[old-topic]] 的说明。",
        )
        return store

    def _cli_doctor(self, store, *extra, expected_code=0):
        return self.run_json(
            ["doctor", "--store-dir", str(store.root), *extra, "--json"],
            expected_code=expected_code,
        )

    def test_fix_rebind_relocates_unambiguous_updates_target_and_reports_ambiguous(self):
        store = self._rebind_store()
        # 歧义（两个文档共享 k_uid）与零匹配
        self.write_doc(store, "dup-one", k_uid="k-uid-dup", title="重复一")
        self.write_doc(store, "dup-two", k_uid="k-uid-dup", title="重复二")
        self.write_capture(
            store, "old-dup", capture_id="20261221-101500-ab13",
            target_slug="old-dup", target_k_uid="k-uid-dup",
        )
        self.write_capture(
            store, "old-none", capture_id="20261221-101500-ab14",
            target_slug="old-none", target_k_uid="k-uid-missing",
        )
        before = self.store_tree(store)
        dry = self._cli_doctor(store, "--fix-rebind", "--dry-run")
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["action"], "fix-rebind")
        self.assertTrue(dry["plan_token"])
        self.assertEqual(len(dry["relocations"]), 1)
        relocation = dry["relocations"][0]
        self.assertEqual(relocation["dir_slug"], "old-topic")
        self.assertEqual(relocation["new_slug"], "new-topic")
        self.assertEqual(
            relocation["from_relpath"],
            f"captures/old-topic/{CAPTURE_ID_1}.md",
        )
        self.assertEqual(
            relocation["to_relpath"], f"captures/new-topic/{CAPTURE_ID_1}.md"
        )
        self.assertIn(f"captures/old-topic/{CAPTURE_ID_1}.md", dry["targets"])
        self.assertIn(f"captures/new-topic/{CAPTURE_ID_1}.md", dry["targets"])
        self.assertEqual(len(dry["ambiguous_captures"]), 1)
        self.assertEqual(
            dry["ambiguous_captures"][0]["candidates"],
            ["dup-one", "dup-two"],
        )
        self.assertEqual(len(dry["unmatched_captures"]), 1)
        self.assertEqual(dry["unmatched_captures"][0]["dir_slug"], "old-none")
        # dry-run 0 写入
        self.assertEqual(self.store_tree(store), before)

        applied = self._cli_doctor(
            store,
            "--fix-rebind",
            "--yes",
            "--plan-token",
            dry["plan_token"],
        )
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["undo_state"], "committed")
        self.assertEqual(applied["moved_captures"], [
            f"captures/new-topic/{CAPTURE_ID_1}.md"
        ])
        self.assertEqual(len(applied["ambiguous_captures"]), 1)
        self.assertEqual(len(applied["unmatched_captures"]), 1)
        old_path = store.captures_dir / "old-topic" / f"{CAPTURE_ID_1}.md"
        new_path = store.captures_dir / "new-topic" / f"{CAPTURE_ID_1}.md"
        self.assertFalse(old_path.exists())
        self.assertFalse((store.captures_dir / "old-topic").exists())
        self.assertTrue(new_path.is_file())
        moved = kd.parse_capture_text(
            new_path.read_text(encoding="utf-8"), capture_id=CAPTURE_ID_1
        )
        self.assertEqual(moved.target_slug, "new-topic")
        self.assertEqual(moved.target_k_uid, "k-uid-new")
        self.assertIn("[[new-topic]]", moved.core)
        self.assertNotIn("[[old-topic]]", moved.core)
        # 歧义 / 零匹配 capture 原地不动
        self.assertTrue(
            (store.captures_dir / "old-dup" / "20261221-101500-ab13.md").is_file()
        )
        self.assertTrue(
            (store.captures_dir / "old-none" / "20261221-101500-ab14.md").is_file()
        )
        # undo 还原搬迁
        undo = self.run_json(["undo", "--store-dir", str(store.root), "--json"])
        self.assertEqual(undo["resolved"][0]["op"], "doctor_fix_rebind")
        self.assertTrue(old_path.is_file())
        self.assertFalse(new_path.exists())

    def test_fix_rebind_gated_by_pending_interrupted_op(self):
        store = self._rebind_store()
        dry = self._cli_doctor(store, "--fix-rebind", "--dry-run")
        entry_id = "0000000000000001-aaaa"
        (store.undo_dir / f"{entry_id}.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entry_id": entry_id,
                    "state": "pending",
                    "op": "write",
                    "created_at": "2026-12-21T00:00:00Z",
                    "files": {},
                    "created_paths": {},
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        old_path = store.captures_dir / "old-topic" / f"{CAPTURE_ID_1}.md"
        before = self.store_tree(store)
        payload = self._cli_doctor(
            store,
            "--fix-rebind",
            "--yes",
            "--plan-token",
            dry["plan_token"],
            expected_code=7,
        )
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertIn("INTERRUPTED_OP", payload["error"])
        self.assertEqual(self.store_tree(store), before)
        self.assertTrue(old_path.is_file())
        self.assertFalse(
            (store.captures_dir / "new-topic" / f"{CAPTURE_ID_1}.md").exists()
        )
        # --ignore-interrupted 显式放行
        applied = self._cli_doctor(
            store,
            "--fix-rebind",
            "--yes",
            "--plan-token",
            dry["plan_token"],
            "--ignore-interrupted",
        )
        self.assertEqual(applied["undo_state"], "committed")
        self.assertTrue(
            (store.captures_dir / "new-topic" / f"{CAPTURE_ID_1}.md").is_file()
        )

    def test_fix_rebind_without_dry_run_or_token_is_usage_error(self):
        store = self._rebind_store()
        before = self.store_tree(store)
        payload = self._cli_doctor(
            store, "--fix-rebind", expected_code=2
        )
        self.assertEqual(payload["status"], "USAGE_ERROR")
        self.assertEqual(self.store_tree(store), before)

    def test_fix_rebind_stale_hash_exit_4_after_external_edit(self):
        store = self._rebind_store()
        dry = self._cli_doctor(store, "--fix-rebind", "--dry-run")
        # 外部编辑被搬迁的 capture（第三哈希）→ STALE_BASE exit 4，0 写入
        old_path = store.captures_dir / "old-topic" / f"{CAPTURE_ID_1}.md"
        old_path.write_text(
            old_path.read_text(encoding="utf-8") + "\n外部编辑追加。\n",
            encoding="utf-8",
        )
        edited_sha = hashlib.sha256(old_path.read_bytes()).hexdigest()
        before_undo = list(store.undo_dir.glob("*.json"))
        payload = self._cli_doctor(
            store,
            "--fix-rebind",
            "--yes",
            "--plan-token",
            dry["plan_token"],
            expected_code=4,
        )
        self.assertEqual(payload["status"], "STALE_BASE")
        self.assertTrue(old_path.is_file())
        self.assertEqual(
            hashlib.sha256(old_path.read_bytes()).hexdigest(), edited_sha
        )
        self.assertFalse(
            (store.captures_dir / "new-topic" / f"{CAPTURE_ID_1}.md").exists()
        )
        self.assertEqual(list(store.undo_dir.glob("*.json")), before_undo)

    def test_fix_rebind_stale_plan_target_set_exit_4(self):
        store = self._rebind_store()
        dry = self._cli_doctor(store, "--fix-rebind", "--dry-run")
        # dry-run 后外部新增另一条孤儿 capture → 锁内重算目标集合漂移
        self.write_capture(
            store, "old-topic-two", capture_id="20261221-101500-ab15",
            target_slug="old-topic-two", target_k_uid="k-uid-new",
        )
        before_undo = list(store.undo_dir.glob("*.json"))
        payload = self._cli_doctor(
            store,
            "--fix-rebind",
            "--yes",
            "--plan-token",
            dry["plan_token"],
            expected_code=4,
        )
        self.assertEqual(payload["status"], "STALE_BASE")
        self.assertTrue(
            (store.captures_dir / "old-topic" / f"{CAPTURE_ID_1}.md").is_file()
        )
        self.assertFalse(
            (store.captures_dir / "new-topic" / f"{CAPTURE_ID_1}.md").exists()
        )
        self.assertEqual(list(store.undo_dir.glob("*.json")), before_undo)


if __name__ == "__main__":
    unittest.main()
