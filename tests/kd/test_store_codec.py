"""KnowledgeDock L1–L2 首批切片测试：store 布局与寻址、YAML 子集与
docs/books/captures 编解码、2 态有效状态推导、fail-soft invalid_files
归档与 init CLI 骨架。

每个测试隔离 HOME 与 cwd（临时目录）并清洗 KNOWLEDGEDOCK_DIR，收尾断言
真实 HOME 顶层条目无变更、且真实 HOME 未新建 .knowledgedock / .agents。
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
    extra_raw="",
):
    """构造一份合法 docs/<slug>.md 文本（8 核心键 + 可选 legacy/未知键）。"""
    lines = [
        "---",
        f"k_uid: {k_uid}",
        f"title: {title}",
        "tags:",
    ]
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
    if extra_raw:
        lines.append(extra_raw)
    lines.extend(["---", "", body])
    return "\n".join(lines)


BOOK_TEXT = (
    "---\n"
    "book_id: algo-book\n"
    "title: 算法书\n"
    "category: algorithms\n"
    "summary: 一本测试书\n"
    "updated_at: 2026-12-21\n"
    "---\n"
    "\n"
    "这是导言。\n"
    "\n"
    "## 阅读目录\n"
    "\n"
    "1. [[hash-table|哈希表]] — 从这里入门\n"
    "\n"
    "### Part 1\n"
    "\n"
    "1. [[two-pointer]]\n"
    "2. [[binary-search|二分]] — 配合 [[hash-table]] 食用\n"
)

CAPTURE_TEXT = (
    "---\n"
    "captured_at: 2026-12-21T10:15:00\n"
    "target_slug: doc-slug\n"
    "target_k_uid: k-uid-1\n"
    "source_hint: 聊天记录\n"
    "---\n"
    "\n"
    "## Core\n"
    "\n"
    "核心内容\n"
    "\n"
    "## Examples\n"
    "\n"
    "```python\n"
    "print(1)\n"
    "```\n"
    "\n"
    "## Confusion\n"
    "\n"
    "困惑点\n"
)

CAPTURE_ID = "20261221-101500-ab12"


class KdTestCase(unittest.TestCase):
    """隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop("KNOWLEDGEDOCK_DIR", None)
        self.tmp_root = Path(tempfile.mkdtemp(prefix="knowledgedock-kd-")).resolve()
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
            os.environ.pop("KNOWLEDGEDOCK_DIR", None)
        else:
            os.environ["KNOWLEDGEDOCK_DIR"] = self._orig_env_store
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

    def _store(self) -> kd.KdStore:
        """在隔离 workspace 下初始化一个临时 store。"""
        store, _ = kd.initialize_store(self.workspace_dir / kd.KD_STORE_DIRNAME)
        return store


class TestSlugGrammar(KdTestCase):
    def test_slug_accepts_valid_matrix(self):
        for value in ("a", "0abc", "abc-123", "a" * 64, "x-y-z9"):
            self.assertEqual(kd.validate_slug(value), value)

    def test_slug_rejects_invalid_matrix(self):
        for value in (
            "Foo",
            "a~b",
            "a,b",
            "中文",
            "a#b",
            "",
            "-ab",
            "a" * 65,
            " a",
            "a b",
            "A",
            "a/b",
            "a.b",
            "a~",
            "a\n",
        ):
            with self.assertRaises(kd.KdInvalidInputError):
                kd.validate_slug(value)

    def test_category_boundaries(self):
        self.assertEqual(kd.validate_category("a" * 32), "a" * 32)
        for value in ("a" * 33, "Python", "机器学习", "a b", "", "a\n"):
            with self.assertRaises(kd.KdInvalidInputError):
                kd.validate_category(value)

    def test_capture_id_grammar(self):
        self.assertEqual(kd.validate_capture_id(CAPTURE_ID), CAPTURE_ID)
        for value in (
            "20261221-1015-ab12",
            "20261221-101500-AB12",
            "20261221-101500-ab123",
            "bad-stem",
            "2026122-1015000-ab12",
            CAPTURE_ID + "\n",
        ):
            with self.assertRaises(kd.KdInvalidInputError):
                kd.validate_capture_id(value)


class TestYamlSubset(KdTestCase):
    def test_scalar_plain_single_double(self):
        fields, raw_blocks = kd.parse_frontmatter(
            "a: plain value\nb: 'sin gle'\nc: \"dou\\\"ble\"\nd: \"tab\\there\"\n",
            ("a", "b", "c", "d"),
        )
        self.assertEqual(
            fields,
            {"a": "plain value", "b": "sin gle", "c": 'dou"ble', "d": "tab\there"},
        )
        self.assertEqual(raw_blocks, [])

    def test_scalar_rejects_unclosed_quote(self):
        with self.assertRaises(kd.KdYamlError):
            kd.parse_frontmatter("a: 'unclosed\n", ("a",))

    def test_flow_list_variants(self):
        fields, _ = kd.parse_frontmatter(
            "tags: [\"x\", 'y', z]\nempty: []\n",
            ("tags", "empty"),
        )
        self.assertEqual(fields["tags"], ["x", "y", "z"])
        self.assertEqual(fields["empty"], [])

    def test_flow_list_rejects_unclosed_and_nested(self):
        with self.assertRaises(kd.KdYamlError):
            kd.parse_frontmatter("a: [\"x\"\n", ("a",))
        with self.assertRaises(kd.KdYamlError):
            kd.parse_frontmatter("a: [\"x\", [\"y\"]]\n", ("a",))

    def test_block_list_obsidian_style(self):
        fields, _ = kd.parse_frontmatter(
            "tags:\n  - one\n  - two three\nnext: v\n",
            ("tags", "next"),
        )
        self.assertEqual(fields["tags"], ["one", "two three"])
        self.assertEqual(fields["next"], "v")

    def test_unknown_keys_stored_verbatim(self):
        text = (
            "aliases: [one, two]\n"
            "cssclasses:\n"
            "  - wide\n"
            "  - narrow\n"
            "known: v\n"
        )
        fields, raw_blocks = kd.parse_frontmatter(text, ("known",))
        self.assertEqual(fields, {"known": "v"})
        self.assertEqual(
            raw_blocks,
            ["aliases: [one, two]", "cssclasses:\n  - wide\n  - narrow"],
        )

    def test_unknown_keys_reemitted_byte_identically(self):
        text = (
            "aliases: [one, two]\n"
            "cssclasses:\n"
            "  - wide\n"
            "  - narrow\n"
            "known: v\n"
        )
        fields, raw_blocks = kd.parse_frontmatter(text, ("known",))
        rendered = kd.render_frontmatter(fields, raw_blocks)
        for block in raw_blocks:
            self.assertIn(block, rendered)

    def test_empty_block_list_known_list_key_yields_empty_list(self):
        fields, _ = kd.parse_frontmatter(
            "tags:\nnext: v\n", ("tags", "next"), list_keys=("tags",)
        )
        self.assertEqual(fields["tags"], [])
        self.assertEqual(fields["next"], "v")

    def test_empty_list_key_without_list_keys_stays_string(self):
        fields, _ = kd.parse_frontmatter("other:\n", ("other",))
        self.assertEqual(fields["other"], "")

    def test_unparsable_line_raises(self):
        with self.assertRaises(kd.KdYamlError):
            kd.parse_frontmatter("not a key line\n", ("a",))

    def test_duplicate_known_key_raises(self):
        with self.assertRaises(kd.KdYamlError):
            kd.parse_frontmatter("a: v\na: v2\n", ("a",))

    def test_split_frontmatter_missing_or_unclosed_raises(self):
        with self.assertRaises(kd.KdYamlError):
            kd.split_frontmatter("no markers here\n")
        with self.assertRaises(kd.KdYamlError):
            kd.split_frontmatter("---\nk: v\n")


class TestDocCodec(KdTestCase):
    def test_doc_roundtrip(self):
        text = make_doc_text()
        doc = kd.parse_doc_text(text, slug="doc-slug")
        self.assertEqual(doc.slug, "doc-slug")
        self.assertEqual(doc.k_uid, "k-uid-1")
        self.assertEqual(doc.tags, ["alpha", "beta"])
        self.assertEqual(doc.category, "python")
        self.assertEqual(doc.status, "curated")
        self.assertEqual(doc.summary, "一句话摘要")
        self.assertEqual(doc.body, "正文第一段。")
        again = kd.parse_doc_text(kd.render_doc_text(doc), slug="doc-slug")
        self.assertEqual(again, doc)

    def test_doc_body_callouts_and_wikilinks(self):
        body = (
            "> [!卡点] 先想清楚再动手\n"
            "\n"
            "> [!补充] 例子见下\n"
            "\n"
            "> [!边界] 不适用于流式场景\n"
            "\n"
            "参见 [[other-slug]]、[[other-slug|显示名]]、[[other-slug#小节|锚点文本]]\n"
        )
        doc = kd.parse_doc_text(make_doc_text(body=body), slug="doc-slug")
        self.assertEqual(doc.body, body)
        again = kd.parse_doc_text(kd.render_doc_text(doc), slug="doc-slug")
        self.assertEqual(again, doc)

    def test_doc_empty_tags_block_list_roundtrip(self):
        doc = kd.parse_doc_text(make_doc_text(tags=()), slug="doc-slug")
        self.assertEqual(doc.tags, [])
        again = kd.parse_doc_text(kd.render_doc_text(doc), slug="doc-slug")
        self.assertEqual(again, doc)

    def test_doc_missing_core_key_raises(self):
        text = make_doc_text().replace("valid_for: 通用\n", "")
        with self.assertRaises(kd.KdYamlError):
            kd.parse_doc_text(text, slug="doc-slug")

    def test_doc_bad_category_raises(self):
        with self.assertRaises(kd.KdInvalidInputError):
            kd.parse_doc_text(make_doc_text(category="Python大写"), slug="doc-slug")

    def test_doc_bad_status_raises(self):
        with self.assertRaises(kd.KdYamlError):
            kd.parse_doc_text(make_doc_text(status="draft"), slug="doc-slug")

    def test_doc_legacy_slugs_validated(self):
        with self.assertRaises(kd.KdInvalidInputError):
            kd.parse_doc_text(make_doc_text(legacy=("Bad_Slug",)), slug="doc-slug")

    def test_doc_legacy_slugs_roundtrip(self):
        doc = kd.parse_doc_text(
            make_doc_text(legacy=("old-one", "old-two")), slug="doc-slug"
        )
        self.assertEqual(doc.legacy_slugs, ["old-one", "old-two"])
        again = kd.parse_doc_text(kd.render_doc_text(doc), slug="doc-slug")
        self.assertEqual(again, doc)

    def test_doc_unknown_key_verbatim_roundtrip(self):
        doc = kd.parse_doc_text(
            make_doc_text(extra_raw="aliases: [备忘, 备份]"), slug="doc-slug"
        )
        self.assertEqual(doc.raw_blocks, ["aliases: [备忘, 备份]"])
        again = kd.parse_doc_text(kd.render_doc_text(doc), slug="doc-slug")
        self.assertEqual(again, doc)


class TestBookCodec(KdTestCase):
    def test_book_roundtrip_with_parts_and_gloss(self):
        book = kd.parse_book_text(BOOK_TEXT, book_id="algo-book")
        self.assertEqual(book.book_id, "algo-book")
        self.assertEqual(book.title, "算法书")
        self.assertEqual(book.intro, "这是导言。")
        self.assertEqual(len(book.parts), 2)
        part_title, entries = book.parts[0]
        self.assertIsNone(part_title)
        self.assertEqual(entries[0].target_slug, "hash-table")
        self.assertEqual(entries[0].display, "哈希表")
        self.assertEqual(entries[0].gloss, "从这里入门")
        part_title, entries = book.parts[1]
        self.assertEqual(part_title, "Part 1")
        self.assertEqual([e.target_slug for e in entries], ["two-pointer", "binary-search"])
        self.assertEqual(book.parts[1][1][1].gloss, "配合 [[hash-table]] 食用")
        again = kd.parse_book_text(kd.render_book_text(book), book_id="algo-book")
        self.assertEqual(again, book)

    def test_book_entry_heading_anchor(self):
        text = BOOK_TEXT.replace(
            "1. [[hash-table|哈希表]] — 从这里入门",
            "1. [[hash-table#核心|哈希表]] — 从这里入门",
        )
        book = kd.parse_book_text(text, book_id="algo-book")
        self.assertEqual(book.parts[0][1][0].heading, "核心")
        again = kd.parse_book_text(kd.render_book_text(book), book_id="algo-book")
        self.assertEqual(again, book)

    def test_book_missing_toc_raises(self):
        text = BOOK_TEXT.replace("## 阅读目录\n", "## 别的标题\n")
        with self.assertRaises(kd.KdYamlError):
            kd.parse_book_text(text, book_id="algo-book")

    def test_book_unparsable_toc_line_raises(self):
        text = BOOK_TEXT.replace("1. [[two-pointer]]\n", "随机文字行\n")
        with self.assertRaises(kd.KdYamlError):
            kd.parse_book_text(text, book_id="algo-book")

    def test_book_bad_entry_slug_raises(self):
        text = BOOK_TEXT.replace("[[two-pointer]]", "[[Bad_Slug]]")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.parse_book_text(text, book_id="algo-book")


class TestCaptureCodec(KdTestCase):
    def test_capture_roundtrip(self):
        capture = kd.parse_capture_text(CAPTURE_TEXT, capture_id=CAPTURE_ID)
        self.assertEqual(capture.capture_id, CAPTURE_ID)
        self.assertEqual(capture.target_slug, "doc-slug")
        self.assertEqual(capture.target_k_uid, "k-uid-1")
        self.assertEqual(capture.source_hint, "聊天记录")
        self.assertEqual(capture.core, "核心内容")
        self.assertIn("print(1)", capture.examples)
        self.assertEqual(capture.confusion, "困惑点")
        again = kd.parse_capture_text(
            kd.render_capture_text(capture), capture_id=CAPTURE_ID
        )
        self.assertEqual(again, capture)

    def test_capture_missing_section_raises(self):
        text = CAPTURE_TEXT.replace("## Confusion\n", "")
        with self.assertRaises(kd.KdYamlError):
            kd.parse_capture_text(text, capture_id=CAPTURE_ID)

    def test_capture_section_order_enforced(self):
        text = CAPTURE_TEXT.replace(
            "## Core\n", "__tmp__\n"
        ).replace("## Examples\n", "## Core\n").replace("__tmp__\n", "## Examples\n")
        with self.assertRaises(kd.KdYamlError):
            kd.parse_capture_text(text, capture_id=CAPTURE_ID)

    def test_capture_target_slug_validated(self):
        text = CAPTURE_TEXT.replace("target_slug: doc-slug", "target_slug: Bad_Slug")
        with self.assertRaises(kd.KdInvalidInputError):
            kd.parse_capture_text(text, capture_id=CAPTURE_ID)

    def test_capture_fence_with_heading_lines_roundtrip(self):
        text = CAPTURE_TEXT.replace(
            "```python\nprint(1)\n```",
            "```text\n## Core\n## Confusion\n```",
        )
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertIn("## Core", capture.examples)
        self.assertIn("## Confusion", capture.examples)
        self.assertEqual(capture.core, "核心内容")
        self.assertEqual(capture.confusion, "困惑点")
        again = kd.parse_capture_text(
            kd.render_capture_text(capture), capture_id=CAPTURE_ID
        )
        self.assertEqual(again, capture)

    def test_capture_unterminated_fence_tolerated(self):
        # Core 小节内未闭合的 ``` 围栏：按普通文本处理，其后的真实
        # ## Examples / ## Confusion 标题仍然生效（capture 可解析）。
        text = CAPTURE_TEXT.replace(
            "核心内容\n", "核心内容\n```python\nx = 1\n"
        ).replace("```python\nprint(1)\n```\n", "print(1)\n")
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertEqual(capture.core, "核心内容\n```python\nx = 1")
        self.assertEqual(capture.examples, "print(1)")
        self.assertEqual(capture.confusion, "困惑点")
        again = kd.parse_capture_text(
            kd.render_capture_text(capture), capture_id=CAPTURE_ID
        )
        self.assertEqual(again, capture)

    def test_capture_four_backtick_fence_with_inner_fence_roundtrip(self):
        # 4 个 backtick 的外层围栏包含内层 ``` 行：内层是内容，不开启
        # 新围栏，也不提前关闭外层（关闭需同字符且 >= 开启 run 长度）。
        text = CAPTURE_TEXT.replace(
            "```python\nprint(1)\n```",
            "````\n```python\nprint(1)\n````",
        )
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertEqual(
            capture.examples, "````\n```python\nprint(1)\n````"
        )
        self.assertEqual(capture.core, "核心内容")
        self.assertEqual(capture.confusion, "困惑点")
        again = kd.parse_capture_text(
            kd.render_capture_text(capture), capture_id=CAPTURE_ID
        )
        self.assertEqual(again, capture)

    def test_capture_tilde_fence_tracked(self):
        # ~~~ 围栏独立跟踪：内部的 ``` 行既不关闭 ~~~ 围栏，也不开启新围栏。
        text = CAPTURE_TEXT.replace(
            "```python\nprint(1)\n```",
            "~~~text\n```\n## Core\n~~~",
        )
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertEqual(capture.examples, "~~~text\n```\n## Core\n~~~")
        self.assertEqual(capture.core, "核心内容")
        self.assertEqual(capture.confusion, "困惑点")

    def test_capture_inline_triple_backtick_line_not_fence(self):
        # info string 含 backtick 的 ` ```py x``` ` 行是普通文本，不是围栏。
        text = CAPTURE_TEXT.replace(
            "```python\nprint(1)\n```", "```py x```"
        )
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertIn("```py x```", capture.examples)
        self.assertEqual(capture.core, "核心内容")
        self.assertEqual(capture.confusion, "困惑点")

    def test_capture_indented_fence_line_is_content(self):
        # 4+ 空格缩进的 ``` 行是代码内容：不开启围栏，也不切换 fence 状态。
        text = CAPTURE_TEXT.replace(
            "核心内容\n", "核心内容\n    ```python\n    x = 1\n"
        )
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertIn("    ```python", capture.core)
        self.assertEqual(capture.examples, "```python\nprint(1)\n```")
        self.assertEqual(capture.confusion, "困惑点")


    def test_capture_stray_opener_does_not_freeze_scanning(self):
        # Core 中的孤立 ~~~ 行（无同字符关闭行）按普通文本处理，且扫描
        # 从下一行继续：Examples 的 ```text 围栏仍正常配对，其内部的
        # `## Confusion` 行是围栏内容，真正的 ## Confusion 小节照常生效。
        text = CAPTURE_TEXT.replace(
            "核心内容\n", "核心内容\n~~~\n"
        ).replace("```python\nprint(1)\n```", "```text\n## Confusion\n```")
        capture = kd.parse_capture_text(text, capture_id=CAPTURE_ID)
        self.assertEqual(capture.core, "核心内容\n~~~")
        self.assertEqual(capture.examples, "```text\n## Confusion\n```")
        self.assertIn("## Confusion", capture.examples)
        self.assertEqual(capture.confusion, "困惑点")
        self.assertNotIn("## Confusion", capture.confusion)


class TestStoreScanning(KdTestCase):
    def test_scan_docs_fail_soft(self):
        store = self._store()
        (store.docs_dir / "good-slug.md").write_text(
            make_doc_text(), encoding="utf-8"
        )
        (store.docs_dir / "新笔记.md").write_text(make_doc_text(), encoding="utf-8")
        (store.docs_dir / "bad-yaml.md").write_text(
            "---\nnot a key line\n---\n\nx\n", encoding="utf-8"
        )
        docs, invalid = kd.scan_docs(store)
        self.assertEqual([d.slug for d in docs], ["good-slug"])
        self.assertEqual(
            [item.relpath for item in invalid],
            ["docs/bad-yaml.md", "docs/新笔记.md"],
        )

    def test_scan_books_fail_soft(self):
        store = self._store()
        (store.books_dir / "good-book.md").write_text(BOOK_TEXT, encoding="utf-8")
        (store.books_dir / "坏书名.md").write_text(BOOK_TEXT, encoding="utf-8")
        books, invalid = kd.scan_books(store)
        self.assertEqual([b.book_id for b in books], ["good-book"])
        self.assertEqual([item.relpath for item in invalid], ["books/坏书名.md"])

    def test_scan_captures_by_slug_dir(self):
        store = self._store()
        slug_dir = store.captures_dir / "doc-slug"
        slug_dir.mkdir()
        (slug_dir / f"{CAPTURE_ID}.md").write_text(CAPTURE_TEXT, encoding="utf-8")
        (slug_dir / "bad-stem.md").write_text(CAPTURE_TEXT, encoding="utf-8")
        bad_dir = store.captures_dir / "BadDir"
        bad_dir.mkdir()
        captures, invalid = kd.scan_captures(store)
        self.assertEqual([c.capture_id for c in captures], [CAPTURE_ID])
        relpaths = [item.relpath for item in invalid]
        self.assertIn(f"captures/doc-slug/bad-stem.md", relpaths)
        self.assertIn("captures/BadDir", relpaths)

    def test_collect_invalid_files_aggregates(self):
        store = self._store()
        (store.docs_dir / "BadDoc.md").write_text(make_doc_text(), encoding="utf-8")
        (store.books_dir / "BadBook.md").write_text(BOOK_TEXT, encoding="utf-8")
        relpaths = [item.relpath for item in kd.collect_invalid_files(store)]
        self.assertEqual(relpaths, ["docs/BadDoc.md", "books/BadBook.md"])

    def test_scan_missing_dirs_fail_soft(self):
        store = self._store()
        shutil.rmtree(store.docs_dir)
        self.assertEqual(kd.scan_docs(store), ([], []))


class TestCategoryLabelsCodec(KdTestCase):
    """C1：`categories.json` v1 解析 / 严格校验 / 默认合并 / fail-soft 与 fail-closed 入口。"""

    VALID_TEXT = (
        '{"schema_version": 1, "labels": {"retrieval-and-algorithms": "信息检索与图算法"}}'
    )

    def test_validate_category_label_bounds(self):
        for value in ("通用", "信息检索与图算法", "a", "x" * 64, "  带空格标签  ", "A & <b>"):
            self.assertEqual(kd.kd_validate_category_label(value), value)
        for value in (
            "",
            " ",
            "   ",
            "a" * 65,
            "  " + "a" * 65 + "  ",  # strip 后 65 > 64
            "行1\n行2",
            "行1\r行2",
            "制表\t符",
            "\x00标签",
            "\x1f标签",
            "标签\x7f",
            123,
            None,
            ["标签"],
        ):
            with self.assertRaises(kd.KdInvalidInputError, msg=repr(value)):
                kd.kd_validate_category_label(value)

    def test_parse_categories_labels_valid_and_sorted(self):
        labels = kd.kd_parse_categories_labels(
            '{"schema_version": 1, "labels": {"zeta": "乙", "alpha": "甲"}}'
        )
        self.assertEqual(list(labels), ["alpha", "zeta"])
        self.assertEqual(labels, {"alpha": "甲", "zeta": "乙"})
        self.assertEqual(
            kd.kd_parse_categories_labels('{"schema_version": 1, "labels": {}}'), {}
        )

    def test_parse_categories_rejects_corrupt_json(self):
        for text in ("{oops", "", "not json", '{"schema_version": 1, "labels": {', "[]"):
            with self.assertRaises(kd.KdInvalidInputError, msg=repr(text)):
                kd.kd_parse_categories_labels(text)

    def test_parse_categories_rejects_high_schema_version(self):
        with self.assertRaises(kd.KdSchemaVersionError) as ctx:
            kd.kd_parse_categories_labels('{"schema_version": 2, "labels": {}}')
        self.assertIn("knowledgedock doctor", str(ctx.exception))
        for version in (0, 3, 99):
            with self.assertRaises(kd.KdSchemaVersionError):
                kd.kd_parse_categories_labels(
                    '{"schema_version": %d, "labels": {}}' % version
                )

    def test_parse_categories_rejects_schema_violations(self):
        bad_texts = (
            '{"labels": {}}',  # 缺 schema_version
            '{"schema_version": "1", "labels": {}}',  # 非整数
            '{"schema_version": true, "labels": {}}',  # bool 非整数
            '{"schema_version": 1.0, "labels": {}}',  # float 非整数
            '{"schema_version": null, "labels": {}}',
            '{"schema_version": 1}',  # 缺 labels
            '{"schema_version": 1, "labels": []}',
            '{"schema_version": 1, "labels": {}, "extra": 1}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": ""}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": "   "}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": "a\\nb"}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": "a\\u0000b"}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": "a\\u007fb"}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": 123}}',
            '{"schema_version": 1, "labels": {"retrieval-and-algorithms": null}}',
            '{"schema_version": 1, "labels": {"' + "a" * 65 + '": "ok"}}',
            '{"schema_version": 1, "labels": {"' + "a" * 33 + '": "ok"}}',
            '{"schema_version": 1, "labels": {"BadCat": "ok"}}',
            '{"schema_version": 1, "labels": {"under_score": "ok"}}',
            '{"schema_version": 1, "labels": {"": "ok"}}',
            '{"schema_version": 1, "labels": {"中文": "ok"}}',
            '{"schema_version": 1, "labels": {"abc ": "ok"}}',
        )
        for text in bad_texts:
            with self.assertRaises(kd.KdInvalidInputError, msg=text):
                kd.kd_parse_categories_labels(text)

    def test_render_categories_text_format_and_roundtrip(self):
        labels = {"zeta": "乙", "alpha": "甲"}
        text = kd.kd_render_categories_text(labels)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(
            text,
            json.dumps(
                {
                    "schema_version": 1,
                    "labels": {"alpha": "甲", "zeta": "乙"},
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )
        self.assertEqual(kd.kd_parse_categories_labels(text), labels)

    def test_read_categories_snapshot_fail_closed(self):
        store = self._store()
        self.assertEqual(kd.kd_read_categories_snapshot(store), ({}, None))
        store.categories_path.write_text(self.VALID_TEXT, encoding="utf-8")
        expected_sha = hashlib.sha256(
            store.categories_path.read_bytes()
        ).hexdigest()
        self.assertEqual(
            kd.kd_read_categories_snapshot(store),
            (
                {"retrieval-and-algorithms": "信息检索与图算法"},
                expected_sha,
            ),
        )
        store.categories_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(kd.KdInvalidInputError) as ctx:
            kd.kd_read_categories_snapshot(store)
        self.assertIn("knowledgedock doctor", str(ctx.exception))
        store.categories_path.write_text(
            '{"schema_version": 2, "labels": {}}', encoding="utf-8"
        )
        with self.assertRaises(kd.KdSchemaVersionError) as ctx:
            kd.kd_read_categories_snapshot(store)
        self.assertIn("knowledgedock doctor", str(ctx.exception))

    def test_load_category_labels_fail_soft_merge_and_fallback(self):
        store = self._store()
        labels, invalid = kd.kd_load_category_labels(store)
        self.assertIsNone(invalid)
        self.assertEqual(len(labels), 12)
        for slug in (
            "llm-engineering",
            "retrieval-and-algorithms",
            "system-architecture",
            "product-and-tooling",
            "information-retrieval",
            "architecture-principles",
            "concurrency",
            "data-lifecycle",
            "data-portability",
            "interface-design",
            "storage-architecture",
            "general",
        ):
            self.assertIn(slug, labels)
            self.assertTrue(labels[slug].strip())
        self.assertEqual(
            kd.kd_category_label(labels, "llm-engineering"), "大模型与 Agent 工程"
        )
        self.assertEqual(kd.kd_category_label(labels, "unlisted"), "unlisted")

        # 合法覆盖：覆盖默认键 + 新增未列出键，默认其余保留
        store.categories_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "labels": {
                        "llm-engineering": "自定义工程名",
                        "new-cat": "新分类",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        labels, invalid = kd.kd_load_category_labels(store)
        self.assertIsNone(invalid)
        self.assertEqual(kd.kd_category_label(labels, "llm-engineering"), "自定义工程名")
        self.assertEqual(kd.kd_category_label(labels, "new-cat"), "新分类")
        self.assertEqual(kd.kd_category_label(labels, "general"), "通用")

        # 损坏 JSON → 回退内置默认 + 原因
        store.categories_path.write_text("{corrupt", encoding="utf-8")
        labels, invalid = kd.kd_load_category_labels(store)
        self.assertIsNotNone(invalid)
        self.assertIn("knowledgedock doctor", invalid)
        self.assertEqual(labels, kd.KD_DEFAULT_CATEGORY_LABELS)

        # 高版本 → 回退内置默认 + 原因
        store.categories_path.write_text(
            '{"schema_version": 2, "labels": {"llm-engineering": "覆盖"}}',
            encoding="utf-8",
        )
        labels, invalid = kd.kd_load_category_labels(store)
        self.assertIsNotNone(invalid)
        self.assertEqual(labels, kd.KD_DEFAULT_CATEGORY_LABELS)
        self.assertEqual(
            kd.kd_category_label(labels, "llm-engineering"), "大模型与 Agent 工程"
        )

    def test_store_categories_path_property(self):
        store = self._store()
        self.assertEqual(store.categories_path, store.root / "categories.json")


class TestEffectiveStatus(KdTestCase):
    def test_derive_effective_status_matrix(self):
        self.assertEqual(kd.derive_effective_status("curated", 0), "curated")
        self.assertEqual(kd.derive_effective_status("curated", 2), "raw")
        self.assertEqual(kd.derive_effective_status("raw", 0), "raw")
        self.assertEqual(kd.derive_effective_status("raw", 3), "raw")

    def test_curated_doc_flips_raw_with_new_captures(self):
        store = self._store()
        (store.docs_dir / "doc-slug.md").write_text(make_doc_text(), encoding="utf-8")
        docs, _ = kd.scan_docs(store)
        pending = kd.count_pending_captures(store, "doc-slug")
        self.assertEqual(
            kd.derive_effective_status(docs[0].status, pending), "curated"
        )
        slug_dir = store.captures_dir / "doc-slug"
        slug_dir.mkdir()
        (slug_dir / f"{CAPTURE_ID}.md").write_text(CAPTURE_TEXT, encoding="utf-8")
        self.assertEqual(kd.count_pending_captures(store, "doc-slug"), 1)
        docs, _ = kd.scan_docs(store)
        pending = kd.count_pending_captures(store, "doc-slug")
        self.assertEqual(
            kd.derive_effective_status(docs[0].status, pending), "raw"
        )


class TestStoreResolution(KdTestCase):
    def _marker_store(self, root: Path) -> kd.KdStore:
        store, _ = kd.initialize_store(root)
        return store

    def test_explicit_dir_wins(self):
        target = self._marker_store(self.tmp_root / "explicit")
        (self.workspace_dir / kd.KD_STORE_DIRNAME).mkdir()  # 无标记的诱饵目录
        store = kd.resolve_store(
            explicit_dir=target.root,
            start_dir=self.workspace_dir,
            home=self.home_dir,
        )
        self.assertEqual(store.root, target.root)
        self.assertEqual(store.source, "explicit")

    def test_env_wins_over_upward(self):
        self._marker_store(self.workspace_dir / kd.KD_STORE_DIRNAME)
        other = self._marker_store(self.tmp_root / "other")
        os.environ[kd.KD_ENV_STORE_DIR] = str(other.root)
        store = kd.resolve_store(start_dir=self.workspace_dir, home=self.home_dir)
        self.assertEqual(store.root, other.root)
        self.assertEqual(store.source, "env")

    def test_upward_marker_at_parent(self):
        local = self._marker_store(self.workspace_dir / kd.KD_STORE_DIRNAME)
        sub = self.workspace_dir / "sub"
        sub.mkdir()
        store = kd.resolve_store(start_dir=sub, home=self.home_dir)
        self.assertEqual(store.root, local.root)
        self.assertEqual(store.source, "upward_marker")

    def test_upward_pointer_wins_over_local_marker(self):
        self._marker_store(self.workspace_dir / kd.KD_STORE_DIRNAME)
        target = self._marker_store(self.tmp_root / "target")
        agents_dir = self.workspace_dir / ".agents"
        agents_dir.mkdir()
        (agents_dir / "knowledgedock.json").write_text(
            json.dumps({"store_dir": str(target.root)}), encoding="utf-8"
        )
        deep = self.workspace_dir / "deep" / "er"
        deep.mkdir(parents=True)
        store = kd.resolve_store(start_dir=deep, home=self.home_dir)
        self.assertEqual(store.root, target.root)
        self.assertEqual(store.source, "upward_pointer")

    def test_upward_resolves_knowledgedock_dir_never_parent(self):
        local = self._marker_store(self.workspace_dir / kd.KD_STORE_DIRNAME)
        store = kd.resolve_store(
            start_dir=self.workspace_dir, home=self.home_dir
        )
        self.assertEqual(store.root, local.root)
        self.assertNotEqual(store.root, self.workspace_dir)

    def test_upward_never_examines_home(self):
        # $HOME 下的局部形态指针（非全局指针路径）绝不被向上搜索检查
        agents_dir = self.home_dir / ".agents"
        agents_dir.mkdir()
        (agents_dir / "knowledgedock.json").write_text(
            json.dumps({"store_dir": "/nowhere/target"}), encoding="utf-8"
        )
        proj = self.home_dir / "proj"
        proj.mkdir()
        self.assertIsNone(
            kd.resolve_store(start_dir=proj, home=self.home_dir)
        )

    def test_home_proj_sub_resolves_global_with_zero_home_writes(self):
        gstore = self._marker_store(self.home_dir / kd.KD_STORE_DIRNAME)
        sub = self.home_dir / "proj" / "sub"
        sub.mkdir(parents=True)
        before = sorted(os.listdir(self.home_dir))
        store = kd.resolve_store(start_dir=sub, home=self.home_dir)
        self.assertEqual(store.root, gstore.root)
        self.assertEqual(store.source, "global_default")
        self.assertEqual(sorted(os.listdir(self.home_dir)), before)

    def test_global_pointer(self):
        target = self._marker_store(self.tmp_root / "pointed")
        cfg_dir = self.home_dir / ".agents" / "knowledgedock"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.json").write_text(
            json.dumps({"store_dir": str(target.root)}), encoding="utf-8"
        )
        store = kd.resolve_store(start_dir=self.workspace_dir, home=self.home_dir)
        self.assertEqual(store.root, target.root)
        self.assertEqual(store.source, "global_pointer")

    def test_no_store_anywhere_returns_none(self):
        self.assertIsNone(
            kd.resolve_store(start_dir=self.workspace_dir, home=self.home_dir)
        )

    def test_corrupt_marker_and_pointer_fail_soft(self):
        broken = self.workspace_dir / kd.KD_STORE_DIRNAME / kd.KD_STATE_DIRNAME
        broken.mkdir(parents=True)
        (broken / kd.KD_MARKER_NAME).write_text("{oops", encoding="utf-8")
        cfg_dir = self.home_dir / ".agents" / "knowledgedock"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.json").write_text("not-json", encoding="utf-8")
        self.assertIsNone(
            kd.resolve_store(start_dir=self.workspace_dir, home=self.home_dir)
        )

    def test_bare_init_env_missing_dir_exits_3(self):
        os.environ[kd.KD_ENV_STORE_DIR] = str(self.tmp_root / "no-such-store")
        code, out = self.run_main(["init", "--json"])
        self.assertEqual(code, 3, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "UNINITIALIZED_STORE")
        self.assertEqual(payload["schema_version"], 1)

    def test_bare_init_dangling_pointer_exits_3(self):
        agents_dir = self.workspace_dir / ".agents"
        agents_dir.mkdir()
        (agents_dir / "knowledgedock.json").write_text(
            json.dumps({"store_dir": str(self.tmp_root / "gone")}),
            encoding="utf-8",
        )
        code, out = self.run_main(["init", "--json"])
        self.assertEqual(code, 3, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "UNINITIALIZED_STORE")


class TestInitCli(KdTestCase):
    def test_init_scope_local_creates_skeleton(self):
        code, out = self.run_main(["init", "--scope", "local", "--json"])
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "OK")
        self.assertTrue(payload["created"])
        store_root = self.workspace_dir / kd.KD_STORE_DIRNAME
        self.assertEqual(Path(payload["store_root"]), store_root)
        for name in ("docs", "books", "captures", "assets"):
            self.assertTrue((store_root / name).is_dir())
        marker = json.loads(
            (store_root / kd.KD_STATE_DIRNAME / kd.KD_MARKER_NAME).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(marker, {"schema_version": 1, "kind": "knowledgedock"})
        self.assertEqual(
            (store_root / ".gitignore").read_text(encoding="utf-8"), ".kd/\n"
        )
        for name in ("knowledgedock.db", ".dirty", ".lock"):
            self.assertTrue((store_root / kd.KD_STATE_DIRNAME / name).is_file())
        for name in ("undo", "site"):
            self.assertTrue((store_root / kd.KD_STATE_DIRNAME / name).is_dir())
        # 本地 init 不写 $HOME
        self.assertEqual(sorted(os.listdir(self.home_dir)), [])

    def test_init_bare_uninitialized_exits_3(self):
        code, out = self.run_main(["init", "--json"])
        self.assertEqual(code, 3, out)
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "UNINITIALIZED_STORE")

    def test_init_bare_after_local_init_reports_ok(self):
        self.run_main(["init", "--scope", "local", "--json"])
        sub = self.workspace_dir / "sub"
        sub.mkdir()
        os.chdir(sub)
        code, out = self.run_main(["init", "--json"])
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["source"], "upward_marker")

    def test_init_scope_global_creates_in_home(self):
        code, out = self.run_main(["init", "--scope", "global", "--json"])
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(
            Path(payload["store_root"]), self.home_dir / kd.KD_STORE_DIRNAME
        )

    def test_init_idempotent(self):
        self.run_main(["init", "--scope", "local", "--json"])
        code, out = self.run_main(["init", "--scope", "local", "--json"])
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertFalse(payload["created"])
        self.assertTrue(payload["already_initialized"])

    def test_init_path_writes_local_pointer(self):
        other = self.tmp_root / "other-project"
        other.mkdir()
        code, out = self.run_main(
            ["init", "--scope", "local", "--path", str(other), "--json"]
        )
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        pointer = other / ".agents" / "knowledgedock.json"
        self.assertEqual(payload["pointer"], str(pointer))
        data = json.loads(pointer.read_text(encoding="utf-8"))
        self.assertEqual(
            data, {"store_dir": str(self.workspace_dir / kd.KD_STORE_DIRNAME)}
        )
        store = kd.resolve_store(start_dir=other, home=self.home_dir)
        self.assertEqual(store.root, self.workspace_dir / kd.KD_STORE_DIRNAME)
        self.assertEqual(store.source, "upward_pointer")

    def test_init_path_home_writes_global_pointer(self):
        code, out = self.run_main(
            ["init", "--scope", "global", "--path", str(self.home_dir), "--json"]
        )
        self.assertEqual(code, 0, out)
        pointer = self.home_dir / kd.KD_GLOBAL_POINTER_RELPATH
        data = json.loads(pointer.read_text(encoding="utf-8"))
        self.assertEqual(
            data["store_dir"], str(self.home_dir / kd.KD_STORE_DIRNAME)
        )
        store = kd.resolve_store(start_dir=self.workspace_dir, home=self.home_dir)
        self.assertEqual(store.source, "global_pointer")

    def test_init_path_without_scope_exits_7_with_zero_writes(self):
        other = self.tmp_root / "untouched"
        other.mkdir()
        code, out = self.run_main(["init", "--path", str(other), "--json"])
        self.assertEqual(code, 7, out)
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertEqual(list(other.iterdir()), [])

    def test_init_refuses_corrupt_marker_fail_closed(self):
        state = self.workspace_dir / kd.KD_STORE_DIRNAME / kd.KD_STATE_DIRNAME
        state.mkdir(parents=True)
        (state / kd.KD_MARKER_NAME).write_text("{oops", encoding="utf-8")
        code, out = self.run_main(["init", "--scope", "local", "--json"])
        self.assertEqual(code, 7, out)
        payload = json.loads(out)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertFalse(
            (self.workspace_dir / kd.KD_STORE_DIRNAME / "docs").exists()
        )

    def test_init_refuses_foreign_marker_fail_closed(self):
        state = self.workspace_dir / kd.KD_STORE_DIRNAME / kd.KD_STATE_DIRNAME
        state.mkdir(parents=True)
        (state / kd.KD_MARKER_NAME).write_text(
            '{"schema_version": 1, "kind": "something-else"}', encoding="utf-8"
        )
        code, out = self.run_main(["init", "--scope", "local", "--json"])
        self.assertEqual(code, 7, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "INVALID_INPUT")
        self.assertFalse(
            (self.workspace_dir / kd.KD_STORE_DIRNAME / "docs").exists()
        )

    def test_human_output_narrow_layout(self):
        code, out = self.run_main(["init", "--scope", "local"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertTrue(lines[0].startswith("knowledgedock: OK"))
        self.assertTrue(
            any(line.strip().startswith("store_root:") for line in lines)
        )
        for line in lines:
            self.assertLess(len(line), 160)

    def test_argparse_usage_errors_exit_2(self):
        code, _ = self.run_main(["init", "--scope", "bogus"])
        self.assertEqual(code, 2)
        code, _ = self.run_main(["no-such-command"])
        self.assertEqual(code, 2)

    def test_unexpected_exception_maps_to_error_1(self):
        # handler 抛非 knowledgedock 异常 → 兜底映射 ERROR(1)，schema_version 仍在
        original = kd.cmd_init
        kd.cmd_init = lambda args: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            code, out = self.run_main(["init", "--scope", "local", "--json"])
        finally:
            kd.cmd_init = original
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ERROR")
        self.assertEqual(payload["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
