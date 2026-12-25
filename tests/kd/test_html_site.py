"""KnowledgeDock M8 HTML 站点层测试（隔离 HOME/cwd/env）。

覆盖：安全渲染器（默认转义 / URL 协议白名单 / callout / WikiLink 变体 /
Mermaid flowchart 子集 → 原生 HTML+SVG 可点击节点 / 不支持方言降级代码块）、
E2 增量多页站点（布局、shelf.js 紧凑数组、按分类 search shard、媒体镜像、
静态安全扫描）、脏集（changed ∪ backlink_delta ∪ inbound_linkers + affected
books + shard）、fail-soft（`derived_sync_warning` + `.dirty` 保留 → 下次
`knowledgedock index` 追赶）、AC4 外部编辑经 `knowledgedock index`/`knowledgedock open` 刷新、`knowledgedock open` CLI、
以及 3,000 文档 CJK 夹具上的 AC11 叶子写入性能/字节不变性预算（PY3.13 <
250ms / PY3.9 < 500ms，shelf.js <= 450 KB UTF-8）。

每个测试隔离 HOME / cwd / KNOWLEDGEDOCK_DIR 到临时目录，收尾断言真实 HOME
顶层条目无变更且未新建 .knowledgedock / .agents。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import types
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
    tags=("alpha", "beta"),
    summary="一句话摘要",
    valid_for="通用",
    status="curated",
    updated_at="2026-12-22",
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
    book_id="bk",
    title="测试书",
    category="python",
    summary="一本测试书",
    updated_at="2026-12-22",
    entries=(("doc-a", "", "第一章", ""),),
    intro="这是导言。",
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
    captured_at="2026-12-22T10:15:00",
    target_slug="doc-a",
    target_k_uid="k-uid-doc-a",
    source_hint="聊天记录",
    core="核心内容",
    examples="示例段落",
    confusion="困惑点",
):
    return "\n".join(
        [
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
    )


class KdSiteTestCase(unittest.TestCase):
    """隔离 HOME / cwd / env，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_kd = (_REAL_HOME / ".knowledgedock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self._orig_env_store = os.environ.pop(kd.KD_ENV_STORE_DIR, None)
        self._orig_webbrowser = kd.webbrowser
        self.opened_urls = []
        self.fake_webbrowser = types.SimpleNamespace(open=self._fake_open)
        kd.webbrowser = self.fake_webbrowser
        self.tmp_root = Path(
            tempfile.mkdtemp(prefix="knowledgedock-kd-html-")
        ).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
        self.inputs_dir = self.tmp_root / "inputs"
        self.inputs_dir.mkdir()
        os.environ["HOME"] = str(self.home_dir)
        os.chdir(self.workspace_dir)
        self.addCleanup(self._restore)

    def _fake_open(self, url):
        self.opened_urls.append(url)
        return True

    def _restore(self) -> None:
        kd.webbrowser = self._orig_webbrowser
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

    # ---- 运行与构造辅助 ----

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

    def make_store(self):
        store, _created = kd.initialize_store(
            self.workspace_dir / kd.KD_STORE_DIRNAME
        )
        return store

    def input_file(self, name, text):
        path = self.inputs_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def write_doc(self, store, slug, **kwargs):
        kwargs.setdefault("k_uid", f"k-uid-{slug}")
        path = store.docs_dir / f"{slug}.md"
        path.write_text(make_doc_text(**kwargs), encoding="utf-8")
        return path

    def doc_sha(self, store, slug):
        return kd.file_sha256(store.docs_dir / f"{slug}.md")

    def write_book(self, store, book_id="bk", **kwargs):
        path = store.books_dir / f"{book_id}.md"
        path.write_text(make_book_text(book_id=book_id, **kwargs), encoding="utf-8")
        return path

    def write_capture(self, store, slug, capture_id=CAPTURE_ID_1, **kwargs):
        slug_dir = store.captures_dir / slug
        slug_dir.mkdir(parents=True, exist_ok=True)
        path = slug_dir / f"{capture_id}.md"
        kwargs.setdefault("target_slug", slug)
        kwargs.setdefault("target_k_uid", f"k-uid-{slug}")
        path.write_text(make_capture_text(**kwargs), encoding="utf-8")
        return path

    def cli_index(self, store, *extra):
        return self.run_json(
            ["index", "--store-dir", str(store.root), *extra, "--json"]
        )

    def cli_write(self, store, slug, draft_path, *extra, expected_code=0):
        return self.run_json(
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

    def cli_book(self, store, action, book_id, *extra, expected_code=0):
        return self.run_json(
            [
                "book",
                action,
                book_id,
                "--store-dir",
                str(store.root),
                *extra,
                "--json",
            ],
            expected_code=expected_code,
        )

    def site_file(self, store, relpath):
        return store.site_dir / relpath

    def site_edges_rows(self, store):
        conn = sqlite3.connect(str(store.db_path))
        try:
            return sorted(
                (row[0], row[1], row[2])
                for row in conn.execute(
                    "SELECT target, source, kind FROM site_edges"
                )
            )
        finally:
            conn.close()

    def site_asset_ref_rows(self, store):
        conn = sqlite3.connect(str(store.db_path))
        try:
            return sorted(
                (row[0], row[1])
                for row in conn.execute("SELECT asset, owner FROM site_asset_refs")
            )
        finally:
            conn.close()

    def site_html_snapshot(self, store):
        """站点全部 HTML 文件 → SHA-256（相对路径）。"""
        snap = {}
        if not store.site_dir.is_dir():
            return snap
        for path in sorted(store.site_dir.rglob("*.html")):
            snap[path.relative_to(store.site_dir).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        return snap

    def site_mtime_map(self, store, pattern="*.html"):
        out = {}
        for path in store.site_dir.rglob(pattern):
            if path.is_file():
                out[path.relative_to(store.site_dir).as_posix()] = (
                    path.stat().st_mtime_ns
                )
        return out

    def shard_mtimes(self, store):
        return {
            path.name: path.stat().st_mtime_ns
            for path in (store.site_dir / "assets").glob("search-*.js")
        }

    def shelf_payload(self, store):
        text = (store.site_dir / "assets" / "shelf.js").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("window.KD_SHELF = "))
        return json.loads(text[len("window.KD_SHELF = "):].strip().rstrip(";"))

    def shard_payload(self, store, category):
        text = (
            store.site_dir / "assets" / f"search-{category}.js"
        ).read_text(encoding="utf-8")
        marker = f'window.KD_SEARCH_SHARDS["{category}"] = '
        self.assertIn(marker, text)
        rest = text.split(marker, 1)[1].strip().rstrip(";")
        return json.loads(rest)


# ---- AC11 安全渲染器单元测试 ----


class TestRendererSecurityAndMarkdown(KdSiteTestCase):
    def test_xss_payloads_escaped_and_blocked(self):
        body = (
            "<script>alert(1)</script>\n\n"
            "<img src=x onerror=alert(2)>\n\n"
            "<iframe src=\"https://evil.example\"></iframe>\n\n"
            "[js](javascript:alert(3)) ![img](javascript:alert(4)) "
            "[data](data:text/html,<script>alert(5)</script>) "
            "[ok](https://example.com/a) [mail](mailto:a@b.c)\n"
        )
        html = kd.kd_render_markdown(body, page_prefix="../")
        self.assertNotIn("<script", html)
        self.assertNotIn("<iframe", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;iframe", html)
        # 任何标签属性中不得含内联事件处理器
        tags = re.findall(r"<[^>]+>", html)
        for tag in tags:
            self.assertIsNone(
                re.search(r"\son[a-z]+\s*=", tag, re.IGNORECASE),
                f"unexpected inline handler in {tag!r}",
            )
        attrs = re.findall(r"(?:href|src)=\"([^\"]*)\"", html)
        for value in attrs:
            lowered = value.strip().lower()
            self.assertFalse(
                lowered.startswith(("javascript:", "data:", "vbscript:")),
                f"blocked URL emitted: {value!r}",
            )
        self.assertIn('href="https://example.com/a"', html)
        self.assertIn('href="mailto:a@b.c"', html)
        self.assertIn("kd-blocked-url", html)
        # data: 图片不得输出 img 标签
        self.assertNotIn("alert(4)", "".join(
            re.findall(r"<img[^>]*>", html)
        ))

    def test_wikilink_variants_and_anchor_slugification(self):
        body = (
            "[[doc-b]] [[doc-b|Bee 页]] [[doc-c#小节 Name|C 节]] "
            "[[old-alias]] [[missing-slug]]\n"
        )
        html = kd.kd_render_markdown(
            body,
            page_prefix="../",
            known_slugs=("doc-b", "doc-c"),
            slug_aliases={"old-alias": "doc-b"},
        )
        self.assertIn('<a class="kd-link" href="../docs/doc-b.html">doc-b</a>', html)
        self.assertIn(
            '<a class="kd-link" href="../docs/doc-b.html">Bee 页</a>', html
        )
        self.assertIn(
            '<a class="kd-link" href="../docs/doc-c.html#小节-name">C 节</a>', html
        )
        self.assertIn(
            '<a class="kd-link" href="../docs/doc-b.html">old-alias</a>', html
        )
        self.assertIn('<span class="kd-dangling"', html)
        self.assertIn(">missing-slug</span>", html)
        self.assertEqual(kd.kd_anchor_slug("小节 Name"), "小节-name")
        self.assertEqual(kd.kd_anchor_slug("a_b c"), "a-b-c")

    def test_callouts_code_lists_table_and_image_rewrite(self):
        body = (
            "> [!卡点] 小心\n> 细节 **加粗** 与 `[[doc-b]]`\n\n"
            "> [!补充]\n> 补充内容\n\n"
            "> [!边界]\n> 边界条件\n\n"
            "- 列表一\n- 列表二\n\n"
            "```python\nprint('<script>x</script>')\n[[doc-b]]\n```\n\n"
            "| 列 A | 列 B |\n|---|---|\n| 1 | 2 |\n\n"
            "![示意图](assets/doc-a/pic.png)\n"
        )
        html = kd.kd_render_markdown(
            body, page_prefix="../", known_slugs=("doc-b",)
        )
        self.assertIn('class="kd-callout kd-callout-pitfall"', html)
        self.assertIn('class="kd-callout kd-callout-supplement"', html)
        self.assertIn('class="kd-callout kd-callout-boundary"', html)
        self.assertIn("[!卡点]", html)
        self.assertIn("<strong>加粗</strong>", html)
        # 行内代码与围栏代码中的 [[doc-b]] 不得变成链接，且 <script> 转义
        self.assertIn("<code>[[doc-b]]</code>", html)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", html)
        self.assertNotIn("<script", html)
        self.assertIn('<ul class="kd-list">', html)
        self.assertIn("<table class=\"kd-table\">", html)
        self.assertIn('<img class="kd-image" src="../assets/media/doc-a/pic.png"', html)

    def test_list_html_is_newline_joined_exact_serialization(self):
        render = lambda body: kd.kd_render_markdown(
            body, page_prefix="../", known_slugs=()
        )
        self.assertEqual(
            render("- one\n- two\n\n1. x\n2. y\n"),
            '<ul class="kd-list">\n<li>one</li>\n<li>two</li>\n</ul>\n'
            '<ol class="kd-list">\n<li>x</li>\n<li>y</li>\n</ol>',
        )
        self.assertEqual(
            render("> - a\n> - b\n"),
            '<blockquote class="kd-quote"><ul class="kd-list">\n'
            "<li>a</li>\n<li>b</li>\n</ul></blockquote>",
        )
        self.assertEqual(
            render("> [!卡点] 注意\n> - a\n> - b\n"),
            '<div class="kd-callout kd-callout-pitfall" data-callout="卡点">'
            '<div class="kd-callout-title">[!卡点]</div>'
            '<div class="kd-callout-body"><p>注意</p>\n'
            '<ul class="kd-list">\n<li>a</li>\n<li>b</li>\n</ul>'
            "</div></div>",
        )

    def test_mermaid_flowchart_clickable_svg_node_and_determinism(self):
        body = (
            "前导段落。\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  start[阅读 [[doc-b]]] --> check{判断 <script>x</script>}\n"
            "  check -.-> end(结束)\n"
            "  subgraph grp [分组]\n"
            "  check ==> mid[中间]\n"
            "  end\n"
            "```\n\n"
            "尾随段落。\n"
        )
        first = kd.kd_render_markdown(
            body, page_prefix="../", known_slugs=("doc-b",)
        )
        second = kd.kd_render_markdown(
            body, page_prefix="../", known_slugs=("doc-b",)
        )
        self.assertEqual(first, second)
        self.assertIn("<svg", first)
        self.assertIn('<a class="kd-mermaid-link" href="../docs/doc-b.html"', first)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", first)
        self.assertNotIn("<script", first)
        self.assertIn('class="kd-mermaid-cluster"', first)
        self.assertIn("stroke-dasharray=\"4 3\"", first)  # 虚线边
        self.assertIn("stroke-width=\"2.6\"", first)  # 粗边
        self.assertIn("<p>前导段落。</p>", first)
        self.assertIn("<p>尾随段落。</p>", first)

    def test_mermaid_unsupported_dialect_degrades_to_styled_pre(self):
        body = (
            "```mermaid\n"
            "sequenceDiagram\n"
            "  Alice->>Bob: Hi <script>alert(1)</script>\n"
            "```\n"
        )
        html = kd.kd_render_markdown(body, page_prefix="../")
        self.assertNotIn("<svg", html)
        self.assertIn("kd-mermaid-fallback", html)
        self.assertIn("sequenceDiagram", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_malformed_mermaid_degrades_or_renders_safely(self):
        cases = {
            "unclosed-subgraph": (
                "```mermaid\nflowchart LR\n  subgraph g [分组]\n  a --> b\n```"
            ),
            "dangling-edge": "```mermaid\nflowchart LR\n  a -->\n```",
            "duplicate-ids": (
                "```mermaid\nflowchart LR\n  a[First] --> b\n  a[Second] --> b\n```"
            ),
            "wikilink-edge-label": (
                "```mermaid\nflowchart LR\n  a -->|参见 [[doc-b]]| b\n```"
            ),
            "unclosed-shape": "```mermaid\nflowchart LR\n  a[label --> b\n```",
        }
        rendered = {}
        for name, body in cases.items():
            with self.subTest(case=name):
                html = kd.kd_render_markdown(
                    body, page_prefix="../", known_slugs=("doc-b",)
                )
                self.assertNotIn("<script", html)
                self.assertTrue(
                    "<svg" in html or "kd-mermaid-fallback" in html,
                    f"{name} neither rendered SVG nor degraded: {html!r}",
                )
                rendered[name] = html
        self.assertIn("kd-mermaid-fallback", rendered["unclosed-subgraph"])
        self.assertIn("kd-mermaid-fallback", rendered["dangling-edge"])
        self.assertIn("kd-mermaid-fallback", rendered["unclosed-shape"])
        self.assertIn("<svg", rendered["duplicate-ids"])
        self.assertIn("Second", rendered["duplicate-ids"])
        self.assertIn("<svg", rendered["wikilink-edge-label"])
        self.assertIn("参见 [[doc-b]]", rendered["wikilink-edge-label"])

    def test_capture_sections_render_safe(self):
        capture_text = make_capture_text(
            core="核心 <script>alert(1)</script> [x](javascript:alert(9))",
            examples="例子 `[[doc-b]]` 与 [[doc-b]]",
            confusion="困惑 > [!卡点]\n> 内容",
        )
        for chunk in capture_text.split("## "):
            html = kd.kd_render_markdown(
                chunk, page_prefix="../", known_slugs=("doc-b",)
            )
            self.assertNotIn("<script", html)
            self.assertNotIn("href=\"javascript:", html)


# ---- 站点构建 / 导航 / open ----


class TestSiteBuildAndNavigation(KdSiteTestCase):
    def test_index_builds_pages_assets_shelf_and_shards(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="文档阿",
            category="python",
            tags=("alpha", "测试"),
            summary="摘要阿",
            body="See [[doc-b]] and ![图](assets/doc-a/pic.png)。",
        )
        self.write_doc(
            store,
            "doc-b",
            title="文档贝",
            category="database",
            summary="摘要贝",
            body="贝正文。",
        )
        self.write_doc(
            store,
            "doc-c",
            title="文档西",
            category="python",
            status="raw",
            body="西正文。",
        )
        self.write_capture(store, "doc-c", core="新素材")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.write_book(
            store,
            "bk",
            entries=(("doc-a", "", "第一章", "首章说明"), ("doc-b", "", "", "")),
            intro="导言 [[doc-a]]。",
        )
        payload = self.cli_index(store)
        self.assertEqual(payload["mode"], "rebuild")
        self.assertEqual(payload["site"]["mode"], "rebuild")
        self.assertEqual(payload["site"]["docs_rendered"], 3)
        self.assertEqual(payload["site"]["books_rendered"], 1)
        self.assertEqual(payload["site"]["media_mirrored"], 1)
        self.assertTrue(payload["dirty_cleared"])

        for rel in (
            "index.html",
            "docs/doc-a.html",
            "docs/doc-b.html",
            "docs/doc-c.html",
            "books/bk.html",
            "assets/shelf.js",
            "assets/style.css",
            "assets/app.js",
            "assets/search-python.js",
            "assets/search-database.js",
            "assets/media/doc-a/pic.png",
        ):
            self.assertTrue(self.site_file(store, rel).is_file(), rel)

        shelf = self.shelf_payload(store)
        self.assertEqual(shelf["v"], 1)
        self.assertEqual(shelf["categories"], ["database", "python"])
        docs_by_slug = {row[0]: row for row in shelf["docs"]}
        self.assertEqual(
            docs_by_slug["doc-a"],
            ["doc-a", "文档阿", 1, 0, 0],
        )
        self.assertEqual(docs_by_slug["doc-c"][3], 1)  # raw bit
        self.assertEqual(docs_by_slug["doc-c"][4], 1)  # pending count
        self.assertEqual(
            shelf["books"], [["bk", "测试书", 1, ["doc-a", "doc-b"]]]
        )
        # UTF-8 ensure_ascii=False：shelf.js 含原始汉字而非 \uXXXX
        shelf_raw = self.site_file(store, "assets/shelf.js").read_bytes()
        self.assertIn("文档阿".encode("utf-8"), shelf_raw)
        self.assertNotIn(b"\\u6587", shelf_raw)

        shard = self.shard_payload(store, "python")
        self.assertEqual(
            [item["slug"] for item in shard], ["doc-a", "doc-c"]
        )
        self.assertEqual(
            set(shard[0].keys()), {"slug", "title", "tags", "summary"}
        )
        self.assertEqual(shard[0]["tags"], ["alpha", "测试"])
        self.assertEqual(
            [item["slug"] for item in self.shard_payload(store, "database")],
            ["doc-b"],
        )

        doc_a_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/doc-b.html"', doc_a_html)
        self.assertIn(
            'src="../assets/media/doc-a/pic.png"', doc_a_html
        )
        self.assertIn('data-kd-slug="doc-a"', doc_a_html)
        self.assertIn('data-kd-cat="python"', doc_a_html)
        self.assertIn("文档阿", doc_a_html)
        # 媒体镜像字节一致
        self.assertEqual(
            self.site_file(store, "assets/media/doc-a/pic.png").read_bytes(),
            (asset_dir / "pic.png").read_bytes(),
        )
        # 书页目录链接
        book_html = self.site_file(store, "books/bk.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/doc-a.html"', book_html)
        self.assertIn('href="../docs/doc-b.html"', book_html)
        # 站点脚本经典加载（无 module）
        self.assertIn('<script src="../assets/shelf.js"></script>', doc_a_html)
        self.assertIn('<script src="../assets/app.js"></script>', doc_a_html)
        self.assertNotIn("module", doc_a_html)

    def test_index_rebuild_restores_deleted_site(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", body="A。")
        self.cli_index(store)
        page = self.site_file(store, "docs/doc-a.html")
        self.assertTrue(page.is_file())
        page.unlink()
        self.site_file(store, "assets/shelf.js").unlink()
        payload = self.cli_index(store)
        self.assertEqual(payload["site"]["mode"], "rebuild")
        self.assertTrue(page.is_file())
        self.assertTrue(self.site_file(store, "assets/shelf.js").is_file())
        # 正常增量 index
        payload2 = self.cli_index(store)
        self.assertEqual(payload2["site"]["mode"], "incremental")

    def test_cold_rebuild_reconstructs_site_db_tables_and_media(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            body="正文 ![图](assets/doc-a/pic.svg)。",
        )
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.svg").write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8"
        )
        self.write_book(store, "bk", entries=(("doc-a", "", "章", ""),))
        self.cli_index(store)
        # 破坏/删除站点目录与全部 site_* 派生表
        shutil.rmtree(store.site_dir, ignore_errors=True)
        conn = sqlite3.connect(str(store.db_path))
        try:
            for name in (
                "site_asset_refs",
                "site_edges",
                "site_books",
                "site_docs",
                "site_meta",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            conn.commit()
        finally:
            conn.close()
        payload = self.cli_index(store, "--rebuild")
        self.assertEqual(payload["mode"], "rebuild")
        self.assertEqual(payload["site"]["mode"], "rebuild")
        self.assertEqual(payload["site"]["docs_rendered"], 1)
        self.assertEqual(payload["site"]["books_rendered"], 1)
        for rel in (
            "index.html",
            "docs/doc-a.html",
            "books/bk.html",
            "assets/shelf.js",
            "assets/style.css",
            "assets/app.js",
            "assets/search-python.js",
            "assets/media/doc-a/pic.svg",
        ):
            self.assertTrue(self.site_file(store, rel).is_file(), rel)
        self.assertEqual(
            self.site_file(store, "assets/media/doc-a/pic.svg").read_bytes(),
            (asset_dir / "pic.svg").read_bytes(),
        )
        conn = sqlite3.connect(str(store.db_path))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            for name in (
                "site_docs",
                "site_books",
                "site_edges",
                "site_asset_refs",
                "site_meta",
            ):
                self.assertIn(name, tables)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM site_docs").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM site_books").fetchone()[0], 1
            )
            refs = [
                tuple(row)
                for row in conn.execute(
                    "SELECT asset, owner FROM site_asset_refs"
                )
            ]
            self.assertEqual(refs, [("assets/doc-a/pic.svg", "doc:doc-a")])
            schema = conn.execute(
                "SELECT value FROM site_meta WHERE key = 'site_schema'"
            ).fetchone()[0]
            self.assertEqual(schema, str(kd.KD_SITE_SCHEMA_VERSION))
        finally:
            conn.close()

    def test_v1_schema_site_tables_upgraded_by_incremental_refresh(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-a", body="正文 ![图](assets/doc-a/pic.svg)。"
        )
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.svg").write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8"
        )
        self.write_book(store, "bk", entries=(("doc-a", "", "章", ""),))
        self.cli_index(store)
        # 标注陈旧站点内容并按 v1（round-0）schema 重写 site_* 表
        self.site_file(store, "docs/doc-a.html").write_text(
            "STALE-V1-PAGE", encoding="utf-8"
        )
        self.site_file(store, "stale-marker.html").write_text(
            "STALE", encoding="utf-8"
        )
        conn = sqlite3.connect(str(store.db_path))
        try:
            for name in (
                "site_asset_refs",
                "site_edges",
                "site_books",
                "site_docs",
                "site_meta",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            conn.execute(
                "CREATE TABLE site_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE site_docs (slug TEXT PRIMARY KEY, k_uid TEXT NOT NULL,"
                " source_sha TEXT NOT NULL, category TEXT NOT NULL,"
                " title TEXT NOT NULL, status_bit INTEGER NOT NULL,"
                " pending INTEGER NOT NULL, legacy TEXT NOT NULL,"
                " links TEXT NOT NULL, assets TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE site_books (book_id TEXT PRIMARY KEY,"
                " source_sha TEXT NOT NULL, category TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE site_edges (target TEXT NOT NULL,"
                " source TEXT NOT NULL, PRIMARY KEY (target, source))"
            )
            conn.execute(
                "CREATE TABLE site_asset_refs (asset TEXT NOT NULL,"
                " slug TEXT NOT NULL, PRIMARY KEY (asset, slug))"
            )
            conn.execute(
                "INSERT INTO site_meta (key, value) VALUES ('site_schema', '1')"
            )
            conn.execute(
                "INSERT INTO site_asset_refs (asset, slug)"
                " VALUES ('assets/doc-a/pic.svg', 'doc-a')"
            )
            conn.execute(
                "INSERT INTO site_books (book_id, source_sha, category)"
                " VALUES ('ghost-book', 'deadbeef', 'python')"
            )
            conn.commit()
        finally:
            conn.close()
        payload = self.cli_index(store)
        # DB 同步仍为增量；站点因 schema 版本不符触发版本校验冷重置
        self.assertEqual(payload["mode"], "incremental")
        self.assertEqual(payload["site"]["mode"], "rebuild")
        self.assertEqual(payload["site"]["docs_rendered"], 1)
        self.assertEqual(payload["site"]["books_rendered"], 1)
        html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertNotIn("STALE-V1-PAGE", html)
        self.assertIn("正文", html)
        self.assertFalse(self.site_file(store, "stale-marker.html").exists())
        self.assertFalse(self.site_file(store, "books/ghost-book.html").exists())
        self.assertTrue(self.site_file(store, "books/bk.html").is_file())
        self.assertEqual(
            self.site_file(store, "assets/media/doc-a/pic.svg").read_bytes(),
            (asset_dir / "pic.svg").read_bytes(),
        )
        conn = sqlite3.connect(str(store.db_path))
        try:
            columns = [
                row[1]
                for row in conn.execute("PRAGMA table_info(site_asset_refs)")
            ]
            self.assertEqual(columns, ["asset", "owner"])
            refs = [
                tuple(row)
                for row in conn.execute(
                    "SELECT asset, owner FROM site_asset_refs"
                )
            ]
            self.assertEqual(refs, [("assets/doc-a/pic.svg", "doc:doc-a")])
            schema = conn.execute(
                "SELECT value FROM site_meta WHERE key = 'site_schema'"
            ).fetchone()[0]
            self.assertEqual(schema, str(kd.KD_SITE_SCHEMA_VERSION))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM site_docs").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM site_books").fetchone()[0], 1
            )
        finally:
            conn.close()

    def test_category_change_rewrites_both_old_and_new_search_shards(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", category="python", body="A 正文。")
        self.write_doc(store, "doc-b", category="python", body="B 正文。")
        self.write_doc(store, "doc-c", category="ml", body="C 正文。")
        self.cli_index(store)
        before = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (store.site_dir / "assets").glob("search-*.js")
        }
        draft = self.input_file(
            "draft-cat.md",
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="A 换类",
                category="database",
                body="A 新正文。",
            ),
        )
        self.cli_write(
            store, "doc-a", draft, "--base-sha", self.doc_sha(store, "doc-a")
        )
        after = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (store.site_dir / "assets").glob("search-*.js")
        }
        self.assertGreaterEqual(len(after), 3)
        self.assertNotEqual(after["search-python.js"], before["search-python.js"])
        self.assertNotEqual(after["search-database.js"], before.get("search-database.js"))
        self.assertEqual(after["search-ml.js"], before["search-ml.js"])
        self.assertEqual(
            [item["slug"] for item in self.shard_payload(store, "python")],
            ["doc-b"],
        )
        self.assertEqual(
            [item["slug"] for item in self.shard_payload(store, "database")],
            ["doc-a"],
        )
        shelf = self.shelf_payload(store)
        row = [item for item in shelf["docs"] if item[0] == "doc-a"][0]
        self.assertEqual(shelf["categories"][row[2]], "database")

    def test_malformed_mermaid_in_doc_still_builds_site(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            body=(
                "前导段落。\n\n"
                "```mermaid\nflowchart LR\n  a -->\n```\n\n"
                "```mermaid\nflowchart LR\n  subgraph g [未闭合]\n  a --> b\n```\n\n"
                "尾随段落。\n"
            ),
        )
        payload = self.cli_index(store)
        self.assertEqual(payload["status"], "OK")
        page = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("前导段落。", page)
        self.assertIn("尾随段落。", page)
        self.assertIn("kd-mermaid-fallback", page)
        self.assertNotIn("<script>", page)

    def test_kd_open_flushes_external_edit_and_opens_file_url(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-a", title="旧标题", body="旧正文。")
        self.cli_index(store)
        old_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("旧正文。", old_html)

        # 外部编辑（模拟 Obsidian 直接改 Markdown）
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-doc-a", title="新标题", body="外部编辑的新正文。"
            ),
            encoding="utf-8",
        )
        payload = self.run_json(
            ["open", "doc-a", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(payload["status"], "OK")
        self.assertEqual(payload["slug"], "doc-a")
        opened_path = Path(payload["path"])
        self.assertTrue(opened_path.is_file())
        self.assertEqual(opened_path, (store.site_dir / "docs" / "doc-a.html").resolve())
        self.assertTrue(payload["url"].startswith("file://"))
        self.assertTrue(payload["url"].endswith("/docs/doc-a.html"))
        self.assertEqual(self.opened_urls, [payload["url"]])
        self.assertFalse(store.dirty_path.exists())
        new_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("外部编辑的新正文。", new_html)
        self.assertIn("新标题", new_html)

        # 无 slug → 打开站点首页
        payload_index = self.run_json(
            ["open", "--store-dir", str(store.root), "--json"]
        )
        self.assertNotIn("slug", payload_index)
        self.assertEqual(
            Path(payload_index["path"]),
            (store.site_dir / "index.html").resolve(),
        )
        self.assertEqual(len(self.opened_urls), 2)

        # 未知 slug → NOT_FOUND (5)；未初始化 store → 3
        code, out = self.run_main(
            ["open", "no-such-doc", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(code, 5, out)
        code, out = self.run_main(
            ["open", "doc-a", "--store-dir", str(self.tmp_root / "nope"), "--json"]
        )
        self.assertEqual(code, 3, out)


# ---- 增量脏集（changed ∪ backlink_delta ∪ inbound_linkers + books/shards） ----


class TestIncrementalDirtySet(KdSiteTestCase):
    def test_leaf_write_rewrites_only_own_page_shelf_and_one_shard(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", category="python", body="A 原始正文。")
        self.write_doc(store, "doc-b", category="database", body="B 正文。")
        self.write_doc(store, "doc-c", category="python", body="C 正文。")
        self.cli_index(store)
        before_html = self.site_html_snapshot(store)
        before_shards = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (store.site_dir / "assets").glob("search-*.js")
        }
        before_shelf_mtime = self.site_file(store, "assets/shelf.js").stat().st_mtime_ns
        before_shard_mtime = self.shard_mtimes(store)

        draft = self.input_file(
            "draft-a.md",
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="A 新标题",
                category="python",
                summary="A 新摘要",
                body="A 更新正文。",
            ),
        )
        payload = self.cli_write(
            store,
            "doc-a",
            draft,
            "--base-sha",
            self.doc_sha(store, "doc-a"),
        )
        self.assertEqual(payload["status"], "OK")
        after_html = self.site_html_snapshot(store)
        changed = [
            rel
            for rel in sorted(set(before_html) | set(after_html))
            if before_html.get(rel) != after_html.get(rel)
        ]
        self.assertEqual(changed, ["docs/doc-a.html"])
        self.assertLessEqual(len(changed), 3)
        self.assertEqual(after_html["docs/doc-b.html"], before_html["docs/doc-b.html"])
        self.assertEqual(after_html["docs/doc-c.html"], before_html["docs/doc-c.html"])
        # shelf.js 必定重写
        self.assertNotEqual(
            self.site_file(store, "assets/shelf.js").stat().st_mtime_ns,
            before_shelf_mtime,
        )
        # 恰好 1 个 search shard 重写（doc-a 的 python）
        after_shards = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (store.site_dir / "assets").glob("search-*.js")
        }
        self.assertEqual(
            [name for name in sorted(after_shards) if after_shards[name] != before_shards[name]],
            ["search-python.js"],
        )
        after_shard_mtime = self.shard_mtimes(store)
        self.assertEqual(
            [name for name in sorted(after_shard_mtime) if after_shard_mtime[name] != before_shard_mtime.get(name)],
            ["search-python.js"],
        )

    def test_create_target_rerenders_inbound_linkers_and_backlinks(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", body="指向 [[doc-b]] 的链接。")
        self.write_doc(store, "doc-c", body="另见 [[doc-b|Bee]] 与 [[doc-b]]。")
        self.write_doc(store, "doc-d", category="database", body="无关文档。")
        self.write_book(
            store,
            "bk",
            entries=(("doc-b", "", "第二章", ""),),
            intro="导读 [[doc-b]]。",
        )
        # 先 index：此时 doc-b 尚不存在，[[doc-b]] 为悬空链接
        self.cli_index(store)
        before = self.site_html_snapshot(store)
        self.assertIn("kd-dangling", (self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")))
        self.assertFalse(self.site_file(store, "docs/doc-b.html").exists())

        draft = self.input_file(
            "draft-b.md",
            make_doc_text(
                k_uid="k-uid-doc-b",
                title="文档贝",
                category="python",
                body="贝正文。",
            ),
        )
        self.cli_write(store, "doc-b", draft, "--create")
        after = self.site_html_snapshot(store)
        self.assertIn("docs/doc-b.html", after)
        # 入链者被重渲染：悬空 → 可点击链接
        self.assertNotEqual(after["docs/doc-a.html"], before["docs/doc-a.html"])
        self.assertNotEqual(after["docs/doc-c.html"], before["docs/doc-c.html"])
        self.assertEqual(after["docs/doc-d.html"], before["docs/doc-d.html"])
        doc_a_html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn('<a class="kd-link" href="../docs/doc-b.html">doc-b</a>', doc_a_html)
        self.assertNotIn("kd-dangling", doc_a_html)
        # doc-b 页面反向链接列表列出 a、c 与书页引用
        b_html = self.site_file(store, "docs/doc-b.html").read_text(encoding="utf-8")
        self.assertIn("被引用", b_html)
        self.assertIn('href="../docs/doc-a.html"', b_html)
        self.assertIn('href="../docs/doc-c.html"', b_html)
        # 引用 doc-b 的书籍页也重渲染（intro 中悬空链接被解析）
        self.assertNotEqual(after["books/bk.html"], before["books/bk.html"])
        bk_html = self.site_file(store, "books/bk.html").read_text(encoding="utf-8")
        self.assertIn('href="../docs/doc-b.html"', bk_html)

    def test_delete_target_rerenders_inbound_linkers_and_removes_exclusive_media(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            category="python",
            body=(
                "A 正文 ![独占](assets/doc-a/excl.png) ![共享](assets/doc-a/shared.png)。"
            ),
        )
        self.write_doc(
            store,
            "doc-b",
            category="database",
            body="B 也引用 ![共享](assets/doc-a/shared.png)。",
        )
        self.write_doc(store, "doc-c", body="C 指向 [[doc-a]]。")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "excl.png").write_bytes(b"exclusive-png")
        (asset_dir / "shared.png").write_bytes(b"shared-png")
        self.write_book(store, "bk", entries=(("doc-a", "", "第一章", ""),))
        self.cli_index(store)
        self.assertTrue(self.site_file(store, "assets/media/doc-a/excl.png").is_file())
        self.assertTrue(self.site_file(store, "assets/media/doc-a/shared.png").is_file())
        before = self.site_html_snapshot(store)

        dry = self.run_json(
            ["delete", "doc-a", "--dry-run", "--store-dir", str(store.root), "--json"]
        )
        self.assertIn("assets/doc-a/excl.png", dry["exclusive_assets"])
        self.assertIn("assets/doc-a/shared.png", dry["left_assets"])
        self.run_json(
            [
                "delete",
                "doc-a",
                "--yes",
                "--plan-token",
                dry["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        after = self.site_html_snapshot(store)
        self.assertNotIn("docs/doc-a.html", after)
        self.assertNotEqual(after["docs/doc-c.html"], before["docs/doc-c.html"])
        c_html = self.site_file(store, "docs/doc-c.html").read_text(encoding="utf-8")
        self.assertIn("kd-dangling", c_html)
        # 唯一独占资产镜像被移除；共享/遗留资产镜像保留
        self.assertFalse(self.site_file(store, "assets/media/doc-a/excl.png").exists())
        self.assertTrue(self.site_file(store, "assets/media/doc-a/shared.png").is_file())
        # 书籍页被重渲染（条目被裁剪）
        self.assertNotEqual(after["books/bk.html"], before["books/bk.html"])
        bk_html = self.site_file(store, "books/bk.html").read_text(encoding="utf-8")
        self.assertNotIn('href="../docs/doc-a.html"', bk_html)
        # shelf 移除 doc-a
        self.assertNotIn("doc-a", [row[0] for row in self.shelf_payload(store)["docs"]])

    def test_backlink_delta_rerenders_targets_when_links_change(self):
        store = self.make_store()
        self.write_doc(store, "doc-x", body="X 正文。")
        self.write_doc(store, "doc-y", body="Y 引用 [[doc-x]]。")
        self.write_doc(store, "doc-z", body="Z 正文。")
        self.write_doc(store, "doc-w", category="database", body="W 无关。")
        self.cli_index(store)
        before = self.site_html_snapshot(store)
        x_before = self.site_file(store, "docs/doc-x.html").read_text(encoding="utf-8")
        self.assertIn('href="../docs/doc-y.html"', x_before)  # x 的反链含 y

        draft = self.input_file(
            "draft-y.md",
            make_doc_text(k_uid="k-uid-doc-y", body="Y 现在引用 [[doc-z]]。"),
        )
        self.cli_write(
            store, "doc-y", draft, "--base-sha", self.doc_sha(store, "doc-y")
        )
        after = self.site_html_snapshot(store)
        self.assertNotEqual(after["docs/doc-y.html"], before["docs/doc-y.html"])
        # backlink_delta：x 失去 y，z 获得 y → 两者页面重渲染
        self.assertNotEqual(after["docs/doc-x.html"], before["docs/doc-x.html"])
        self.assertNotEqual(after["docs/doc-z.html"], before["docs/doc-z.html"])
        self.assertEqual(after["docs/doc-w.html"], before["docs/doc-w.html"])
        x_after = self.site_file(store, "docs/doc-x.html").read_text(encoding="utf-8")
        z_after = self.site_file(store, "docs/doc-z.html").read_text(encoding="utf-8")
        self.assertNotIn('href="../docs/doc-y.html"', x_after)
        self.assertIn('href="../docs/doc-y.html"', z_after)

    def test_rename_dirty_set_updates_inbound_pages_book_and_shards(self):
        store = self.make_store()
        self.write_doc(store, "old-slug", category="python", body="Old 正文。")
        self.write_doc(store, "inbound", body="见 [[old-slug]] 与 [[old-slug|旧页]]。")
        self.write_doc(store, "other", category="database", body="无关。")
        self.write_book(store, "bk", entries=(("old-slug", "", "旧章", ""),))
        self.cli_index(store)
        before = self.site_html_snapshot(store)
        dry = self.run_json(
            [
                "rename",
                "old-slug",
                "new-slug",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.run_json(
            [
                "rename",
                "old-slug",
                "new-slug",
                "--yes",
                "--plan-token",
                dry["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        after = self.site_html_snapshot(store)
        self.assertNotIn("docs/old-slug.html", after)
        self.assertIn("docs/new-slug.html", after)
        self.assertNotEqual(after["docs/inbound.html"], before["docs/inbound.html"])
        inbound_html = self.site_file(store, "docs/inbound.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/new-slug.html"', inbound_html)
        self.assertNotIn('href="../docs/old-slug.html"', inbound_html)
        self.assertNotEqual(after["books/bk.html"], before["books/bk.html"])
        bk_html = self.site_file(store, "books/bk.html").read_text(encoding="utf-8")
        self.assertIn('href="../docs/new-slug.html"', bk_html)
        self.assertEqual(after["docs/other.html"], before["docs/other.html"])
        shelf = self.shelf_payload(store)
        slugs = [row[0] for row in shelf["docs"]]
        self.assertIn("new-slug", slugs)
        self.assertNotIn("old-slug", slugs)

    def test_merge_dirty_set_updates_dst_inbound_and_book(self):
        store = self.make_store()
        self.write_doc(store, "src-doc", category="python", body="Src 内容。")
        self.write_doc(store, "dst-doc", category="python", body="Dst 内容。")
        self.write_doc(store, "inbound", body="引用 [[src-doc]] 的正文。")
        self.write_book(store, "bk", entries=(("src-doc", "", "源章", ""),))
        self.cli_index(store)
        before = self.site_html_snapshot(store)
        draft = self.input_file(
            "merge-draft.md",
            make_doc_text(
                k_uid="k-uid-dst-doc",
                title="Dst 内容",
                category="python",
                body="合并后的 Dst 正文，含 [[src-doc]] 引用。",
            ),
        )
        dry = self.run_json(
            [
                "merge",
                "src-doc",
                "dst-doc",
                "--from-file",
                draft,
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.run_json(
            [
                "merge",
                "src-doc",
                "dst-doc",
                "--from-file",
                draft,
                "--yes",
                "--plan-token",
                dry["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        after = self.site_html_snapshot(store)
        self.assertNotIn("docs/src-doc.html", after)
        self.assertNotEqual(after["docs/dst-doc.html"], before["docs/dst-doc.html"])
        self.assertNotEqual(after["docs/inbound.html"], before["docs/inbound.html"])
        inbound_html = self.site_file(store, "docs/inbound.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/dst-doc.html"', inbound_html)
        self.assertNotIn('href="../docs/src-doc.html"', inbound_html)
        self.assertNotEqual(after["books/bk.html"], before["books/bk.html"])
        bk_html = self.site_file(store, "books/bk.html").read_text(encoding="utf-8")
        self.assertIn('href="../docs/dst-doc.html"', bk_html)

    def test_book_alias_resolution_updates_on_doc_create_and_delete(self):
        store = self.make_store()
        self.write_doc(store, "canon", body="Canon 正文。")
        self.write_book(
            store,
            "bk",
            entries=(("canon", "", "章", ""),),
            intro="导读 [[old-alias]]。",
        )
        self.cli_index(store)
        book_path = self.site_file(store, "books/bk.html")
        before = book_path.read_text(encoding="utf-8")
        self.assertIn("kd-dangling", before)
        self.assertNotIn('href="../docs/alias-doc.html"', before)

        draft = self.input_file(
            "draft-alias-doc.md",
            make_doc_text(
                k_uid="k-uid-alias-doc",
                title="别名文档",
                legacy=["old-alias"],
                body="带 legacy 别名的新文档。",
            ),
        )
        self.cli_write(store, "alias-doc", draft, "--create")
        resolved = book_path.read_text(encoding="utf-8")
        self.assertNotEqual(resolved, before)
        self.assertIn('href="../docs/alias-doc.html"', resolved)
        self.assertNotIn("kd-dangling", resolved)

        dry = self.run_json(
            [
                "delete",
                "alias-doc",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.run_json(
            [
                "delete",
                "alias-doc",
                "--yes",
                "--plan-token",
                dry["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        dangling_again = book_path.read_text(encoding="utf-8")
        self.assertIn("kd-dangling", dangling_again)
        self.assertNotIn('href="../docs/alias-doc.html"', dangling_again)

    def test_book_alias_add_and_remove_updates_book_page(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-a", title="文档 A", body="A 正文。")
        self.write_book(
            store,
            "bk",
            entries=(("doc-a", "", "章", ""),),
            intro="导读 [[alias-x]]。",
        )
        self.cli_index(store)
        book_path = self.site_file(store, "books/bk.html")
        self.assertIn("kd-dangling", book_path.read_text(encoding="utf-8"))

        # 别名新增：经 knowledgedock write 追加 legacy_slugs → 书籍页解析为可点击链接
        draft = self.input_file(
            "draft-alias-add.md",
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="文档 A",
                legacy=["alias-x"],
                body="A 正文（新增别名）。",
            ),
        )
        self.cli_write(
            store, "doc-a", draft, "--base-sha", self.doc_sha(store, "doc-a")
        )
        resolved = book_path.read_text(encoding="utf-8")
        self.assertIn(
            '<p>导读 <a class="kd-link" href="../docs/doc-a.html">alias-x</a>。</p>',
            resolved,
        )

        # 别名移除：外部编辑删除 legacy_slugs → knowledgedock index 后书籍页回落悬空
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="文档 A",
                body="A 正文（移除别名）。",
            ),
            encoding="utf-8",
        )
        self.cli_index(store)
        dangling = book_path.read_text(encoding="utf-8")
        self.assertIn(
            '<p>导读 <span class="kd-dangling" title="未解析链接: alias-x">alias-x</span>。</p>',
            dangling,
        )
        self.assertEqual(dangling.count('href="../docs/doc-a.html"'), 1)  # 仅目录条目


# ---- 资产镜像：书籍 intro 所有权 / Unicode+角括号目的地 / 资产-only 外部编辑 / refcount ----


class TestAssetMirrorOwnershipAndFreshness(KdSiteTestCase):
    def book_sha(self, store, book_id="bk"):
        return kd.file_sha256(store.books_dir / f"{book_id}.md")

    def test_book_intro_only_asset_mirrored_and_removed_on_book_delete(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", body="Doc 正文（无图片）。")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "book-only.svg").write_text(
            "<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8"
        )
        book_draft = self.input_file(
            "book-asset.md",
            make_book_text(
                book_id="bk",
                intro="导言 ![书图](assets/doc-a/book-only.svg)。",
                entries=(("doc-a", "", "章", ""),),
            ),
        )
        self.cli_book(store, "create", "bk", "--from-file", book_draft)
        mirror = self.site_file(store, "assets/media/doc-a/book-only.svg")
        self.assertTrue(mirror.is_file())
        self.assertEqual(
            mirror.read_bytes(), (asset_dir / "book-only.svg").read_bytes()
        )
        book_html = self.site_file(store, "books/bk.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('src="../assets/media/doc-a/book-only.svg"', book_html)
        # 书籍 intro 资产归属 book:bk，不冒充同名 doc
        conn = sqlite3.connect(str(store.db_path))
        try:
            refs = [
                tuple(row)
                for row in conn.execute(
                    "SELECT asset, owner FROM site_asset_refs"
                )
            ]
        finally:
            conn.close()
        self.assertEqual(refs, [("assets/doc-a/book-only.svg", "book:bk")])
        # 删除书籍 → 页面与独占镜像一并移除
        self.cli_book(
            store, "delete", "bk", "--base-sha", self.book_sha(store)
        )
        self.assertFalse(self.site_file(store, "books/bk.html").exists())
        self.assertFalse(mirror.exists())

    def test_shared_doc_and_book_asset_refcount_and_release(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-a", body="Doc 图 ![共享](assets/doc-a/shared.png)。"
        )
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "shared.png").write_bytes(b"shared-png-bytes")
        book_draft = self.input_file(
            "book-shared.md",
            make_book_text(
                book_id="bk",
                intro="导言 ![共享](assets/doc-a/shared.png) [[doc-a]]。",
                entries=(("doc-a", "", "章", ""),),
            ),
        )
        self.cli_book(store, "create", "bk", "--from-file", book_draft)
        self.cli_index(store)
        mirror = self.site_file(store, "assets/media/doc-a/shared.png")
        self.assertTrue(mirror.is_file())

        def ref_owners():
            conn = sqlite3.connect(str(store.db_path))
            try:
                return sorted(
                    tuple(row)
                    for row in conn.execute(
                        "SELECT asset, owner FROM site_asset_refs"
                    )
                )
            finally:
                conn.close()

        self.assertEqual(
            ref_owners(),
            [
                ("assets/doc-a/shared.png", "book:bk"),
                ("assets/doc-a/shared.png", "doc:doc-a"),
            ],
        )
        # 书页释放引用（book update）→ doc 仍引用，镜像保留
        updated = self.input_file(
            "book-shared-update.md",
            make_book_text(
                book_id="bk",
                intro="导言不再引用图片 [[doc-a]]。",
                entries=(("doc-a", "", "章", ""),),
            ),
        )
        self.cli_book(
            store,
            "update",
            "bk",
            "--from-file",
            updated,
            "--base-sha",
            self.book_sha(store),
        )
        self.assertTrue(mirror.is_file())
        self.assertEqual(ref_owners(), [("assets/doc-a/shared.png", "doc:doc-a")])
        # 书籍重新引用 → 两个 owner 计数
        self.cli_book(
            store,
            "update",
            "bk",
            "--from-file",
            book_draft,
            "--base-sha",
            self.book_sha(store),
        )
        self.assertEqual(len(ref_owners()), 2)
        # 删除文档：M6 生存者集合保留 store 资产（书 intro 仍引用），镜像保留
        dry = self.run_json(
            [
                "delete",
                "doc-a",
                "--dry-run",
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertIn("assets/doc-a/shared.png", dry["left_assets"])
        self.run_json(
            [
                "delete",
                "doc-a",
                "--yes",
                "--plan-token",
                dry["plan_token"],
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertTrue((asset_dir / "shared.png").is_file())
        self.assertTrue(mirror.is_file())
        self.assertEqual(ref_owners(), [("assets/doc-a/shared.png", "book:bk")])
        # 删除书籍（最后持有者）→ 镜像移除
        self.cli_book(
            store, "delete", "bk", "--base-sha", self.book_sha(store)
        )
        self.assertFalse(mirror.exists())
        self.assertEqual(ref_owners(), [])

    def test_unicode_and_angle_bracket_spaced_asset_names(self):
        store = self.make_store()
        cjk_name = "示意图.png"
        spaced_name = "my diagram.png"
        body = (
            "![图](assets/doc-a/示意图.png)\n\n"
            "![图](<assets/doc-a/my diagram.png>)\n\n"
            "```markdown\n![忽略](assets/doc-a/inside-fence.png)\n```\n\n"
            "行内 `![忽略](assets/doc-a/inside-code.png)`。\n"
        )
        self.write_doc(store, "doc-a", body=body)
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / cjk_name).write_bytes(b"cjk-bytes-\xe7\xa4\xba")
        (asset_dir / spaced_name).write_bytes(b"spaced-bytes")
        refs = kd.kd_extract_asset_refs(body)
        self.assertEqual(
            refs,
            [
                "assets/doc-a/my diagram.png",
                "assets/doc-a/示意图.png",
            ],
        )
        self.cli_index(store)
        for name, payload in (
            (cjk_name, b"cjk-bytes-\xe7\xa4\xba"),
            (spaced_name, b"spaced-bytes"),
        ):
            mirror = self.site_file(store, "assets/media/doc-a") / name
            self.assertTrue(mirror.is_file(), name)
            self.assertEqual(mirror.read_bytes(), payload)
        page = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn('src="../assets/media/doc-a/示意图.png"', page)
        self.assertIn('src="../assets/media/doc-a/my diagram.png"', page)
        self.assertFalse(
            self.site_file(store, "assets/media/doc-a/inside-fence.png").exists()
        )
        self.assertFalse(
            self.site_file(store, "assets/media/doc-a/inside-code.png").exists()
        )

    def test_multiline_paragraph_and_list_item_asset_refs_mirrored(self):
        store = self.make_store()
        body = (
            "![示意图\n替代文字](assets/doc-a/pic.png)\n\n"
            "- 列表项开始 ![示意\n  列表续行](assets/doc-a/list-pic.png)\n"
        )
        self.write_doc(store, "doc-a", body=body)
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.png").write_bytes(b"paragraph-multiline-png")
        (asset_dir / "list-pic.png").write_bytes(b"list-multiline-png")
        self.assertEqual(
            kd.kd_extract_asset_refs(body),
            ["assets/doc-a/list-pic.png", "assets/doc-a/pic.png"],
        )
        self.cli_index(store)
        for name, payload in (
            ("pic.png", b"paragraph-multiline-png"),
            ("list-pic.png", b"list-multiline-png"),
        ):
            mirror = self.site_file(store, "assets/media/doc-a") / name
            self.assertTrue(mirror.is_file(), name)
            self.assertEqual(mirror.read_bytes(), payload)
        page = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn('src="../assets/media/doc-a/pic.png"', page)
        self.assertIn('src="../assets/media/doc-a/list-pic.png"', page)

    def test_backtick_span_crossing_lines_ignores_asset_path(self):
        store = self.make_store()
        body = (
            "行内代码 `代码开始\n"
            "![隐藏](assets/doc-a/hidden.png)\n"
            "代码结束` 正文继续。\n"
        )
        self.write_doc(store, "doc-a", body=body)
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "hidden.png").write_bytes(b"hidden-bytes")
        self.assertEqual(kd.kd_extract_asset_refs(body), [])
        self.cli_index(store)
        self.assertFalse(
            self.site_file(store, "assets/media/doc-a/hidden.png").exists()
        )
        page = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertNotIn('src="../assets/media/doc-a/hidden.png"', page)
        self.assertIn("<code>", page)

    def test_quoted_fenced_block_asset_not_extracted_or_mirrored(self):
        store = self.make_store()
        body = (
            "> ```markdown\n"
            "> ![图](assets/doc-a/quoted-fence.png)\n"
            "> ```\n"
        )
        self.write_doc(store, "doc-a", body=body)
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "quoted-fence.png").write_bytes(b"quoted-fence-bytes")
        self.assertEqual(kd.kd_extract_asset_refs(body), [])
        self.cli_index(store)
        self.assertFalse(
            self.site_file(store, "assets/media/doc-a/quoted-fence.png").exists()
        )
        page = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("<blockquote", page)
        self.assertNotIn('src="../assets/media/doc-a/quoted-fence.png"', page)

    def test_asset_only_atomic_replacement_refreshes_mirror_without_html_rewrite(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-a", body="正文 ![图](assets/doc-a/pic.png)。"
        )
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        asset = asset_dir / "pic.png"
        asset.write_bytes(b"version-1")
        self.cli_index(store)
        mirror = self.site_file(store, "assets/media/doc-a/pic.png")
        self.assertEqual(mirror.read_bytes(), b"version-1")
        html_before = self.site_html_snapshot(store)

        def atomic_replace(data, offset_ns):
            tmp = asset.with_name("pic.png.tmp")
            tmp.write_bytes(data)
            stamp = time.time_ns() + offset_ns
            os.utime(tmp, ns=(stamp, stamp))
            os.replace(tmp, asset)

        # 外部原子替换已引用图片（Markdown 所有者未动）→ knowledgedock index 刷新镜像
        atomic_replace(b"version-2-longer", 2_000_000_000)
        payload = self.cli_index(store)
        self.assertGreaterEqual(payload["site"]["media_mirrored"], 1)
        self.assertEqual(mirror.read_bytes(), b"version-2-longer")
        self.assertEqual(self.site_html_snapshot(store), html_before)

        # 再次原子替换 → knowledgedock open 刷新镜像；干净 HTML 仍字节一致
        atomic_replace(b"version-3-even-longer", 4_000_000_000)
        open_payload = self.run_json(
            ["open", "doc-a", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(open_payload["status"], "OK")
        self.assertEqual(mirror.read_bytes(), b"version-3-even-longer")
        self.assertEqual(self.site_html_snapshot(store), html_before)
        self.assertFalse(store.dirty_path.exists())


# ---- fail-soft / AC4 外部编辑追赶 / capture 状态翻转 ----


class TestFailSoftAndExternalEdit(KdSiteTestCase):
    def test_site_refresh_failure_fail_soft_and_catch_up(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="旧标题", body="旧正文。")
        self.cli_index(store)
        original = kd._kd_refresh_site_locked

        def boom(_store, rebuild=False):
            raise RuntimeError("simulated site refresh failure")

        kd._kd_refresh_site_locked = boom
        try:
            draft = self.input_file(
                "draft-a.md",
                make_doc_text(
                    k_uid="k-uid-doc-a", title="新标题", body="新正文。"
                ),
            )
            payload = self.cli_write(
                store,
                "doc-a",
                draft,
                "--base-sha",
                self.doc_sha(store, "doc-a"),
            )
            self.assertEqual(payload["status"], "OK")
            self.assertIn("derived_sync_warning", payload)
            self.assertIn("simulated site refresh failure", payload["derived_sync_warning"])
            self.assertTrue(store.dirty_path.exists())
            self.assertIn(
                "旧正文。",
                self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8"),
            )
            # index 的站点刷新失败同样 fail-soft（exit 0 + warning + .dirty 保留）
            index_payload = self.run_json(
                ["index", "--store-dir", str(store.root), "--json"]
            )
            self.assertFalse(index_payload["dirty_cleared"])
            self.assertIn("derived_sync_warning", index_payload)
            self.assertTrue(store.dirty_path.exists())
        finally:
            kd._kd_refresh_site_locked = original
        # 恢复后下一次 index 自动追赶
        repaired = self.run_json(
            ["index", "--store-dir", str(store.root), "--json"]
        )
        self.assertTrue(repaired["dirty_cleared"])
        self.assertFalse(store.dirty_path.exists())
        html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("新正文。", html)
        self.assertIn("新标题", html)

    def test_external_edit_refreshed_by_index_and_open(self):
        store = self.make_store()
        doc_path = self.write_doc(store, "doc-a", title="起点标题", body="起点正文。")
        self.cli_index(store)
        # 第一次外部编辑 → knowledgedock index 追赶
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-doc-a", title="第一次外部标题", body="第一次外部正文。"
            ),
            encoding="utf-8",
        )
        self.assertIn(
            "起点正文。",
            self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8"),
        )
        self.cli_index(store)
        html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("第一次外部正文。", html)
        self.assertIn("第一次外部标题", html)
        self.assertFalse(store.dirty_path.exists())
        # 第二次外部编辑 → knowledgedock open 追赶
        doc_path.write_text(
            make_doc_text(
                k_uid="k-uid-doc-a", title="第二次外部标题", body="第二次外部正文。"
            ),
            encoding="utf-8",
        )
        payload = self.run_json(
            ["open", "doc-a", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(payload["status"], "OK")
        html2 = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("第二次外部正文。", html2)
        self.assertIn("第二次外部标题", html2)
        self.assertFalse(store.dirty_path.exists())

    def test_capture_flips_status_badge_and_consume_updates_page_shelf(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", status="curated", body="正文。")
        self.cli_index(store)
        capture_file = self.input_file(
            "capture.md", "## Core\n\n新素材\n\n## Examples\n\n例\n\n## Confusion\n\n惑\n"
        )
        self.run_json(
            [
                "capture",
                "doc-a",
                "--from-file",
                capture_file,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        shelf = self.shelf_payload(store)
        row = [item for item in shelf["docs"] if item[0] == "doc-a"][0]
        self.assertEqual(row[3], 1)  # raw bit 翻转
        self.assertEqual(row[4], 1)  # pending count
        html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("待整理 (+1 条新素材)", html)
        # consume 后恢复 curated
        draft = self.input_file(
            "draft-consume.md",
            make_doc_text(k_uid="k-uid-doc-a", status="curated", body="整理后正文。"),
        )
        self.cli_write(
            store,
            "doc-a",
            draft,
            "--base-sha",
            self.doc_sha(store, "doc-a"),
            "--consume",
            "all",
        )
        html2 = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("已整理", html2)
        self.assertEqual(
            [row for row in self.shelf_payload(store)["docs"] if row[0] == "doc-a"][0][4],
            0,
        )


# ---- 静态安全扫描（覆盖全部 `.kd/site/` HTML/JS/资产） ----


class TestStaticSecurityScan(KdSiteTestCase):
    _FORBIDDEN_TOKENS = ("fetch(", "sessionStorage", "localStorage", 'type="module"')
    _SCRIPT_SRC_RE = re.compile(
        r'^<script src="(?:\.\./|\./)?assets/(shelf|app)\.js"></script>$'
    )

    def _scan_site(self, store):
        site = store.site_dir
        files = [p for p in site.rglob("*") if p.is_file()]
        self.assertGreater(len(files), 0)
        html_files = [p for p in files if p.suffix == ".html"]
        js_files = [p for p in files if p.suffix == ".js"]
        for path in files:
            if path.suffix not in (".html", ".js", ".css"):
                continue
            text = path.read_text(encoding="utf-8")
            for token in self._FORBIDDEN_TOKENS:
                self.assertNotIn(
                    token, text, f"forbidden token {token!r} in {path}"
                )
            if path.suffix != ".html":
                self.assertNotIn("<script", text, f"raw <script in {path}")
                self.assertNotIn("javascript:", text, f"javascript: in {path}")
        for path in html_files:
            text = path.read_text(encoding="utf-8")
            script_tags = re.findall(r"<script\b[^>]*>.*?</script>", text)
            self.assertGreaterEqual(len(script_tags), 2, str(path))
            self.assertEqual(text.count("<script"), len(script_tags), str(path))
            self.assertEqual(text.count("</script>"), len(script_tags), str(path))
            for tag in script_tags:
                self.assertRegex(tag, self._SCRIPT_SRC_RE, f"unwhitelisted script {path}")
            tags = re.findall(r"<[^>]+>", text)
            for tag in tags:
                self.assertIsNone(
                    re.search(r"\son[a-z]+\s*=", tag, re.IGNORECASE),
                    f"inline handler in {path}: {tag!r}",
                )
                for attr_value in re.findall(
                    r"(?:href|src)\s*=\s*\"([^\"]*)\"", tag
                ):
                    lowered = attr_value.strip().lower()
                    self.assertFalse(
                        lowered.startswith(
                            ("javascript:", "data:", "vbscript:")
                        ),
                        f"blocked URL {attr_value!r} in {path}",
                    )

    def test_full_site_static_security_scan_with_xss_fixture(self):
        store = self.make_store()
        xss_body = (
            "普通正文 <script>alert(1)</script> 与 <img src=x onerror=alert(2)>。\n\n"
            "[危险](javascript:alert(3)) [数据](data:text/html,<script>alert(4)</script>)\n\n"
            "```html\n<script>alert('inside fence')</script>\n```\n\n"
            "```mermaid\nflowchart LR\n  n1[标签 <script>alert(5)</script>] --> n2(结束)\n```\n\n"
            "> [!卡点] 引用 [[doc-b]]\n"
        )
        self.write_doc(
            store,
            "doc-a",
            title="标题 <script>alert(9)</script>",
            summary="摘要 onmouseover=alert(8)",
            tags=("<b>tag</b>", "x\"y"),
            body=xss_body,
        )
        self.write_doc(
            store,
            "doc-b",
            category="database",
            title="贝",
            body="贝正文 <iframe src=\"https://evil.example\"></iframe>。",
        )
        self.write_capture(
            store, "doc-b", core="捕获 <script>alert(7)</script>"
        )
        self.write_book(
            store,
            "bk",
            entries=(("doc-a", "小节", "显示 <script>x</script>", "注释"),),
            intro="导言 <script>alert(6)</script> [[doc-b]]",
        )
        self.cli_index(store)
        self._scan_site(store)
        # 标题中的 <script> 文本在 HTML 与 JS 产物中均被转义
        html = self.site_file(store, "docs/doc-a.html").read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;alert(9)&lt;/script&gt;", html)
        shelf_text = self.site_file(store, "assets/shelf.js").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<script", shelf_text)
        self.assertIn("\\u003cscript\\u003e", shelf_text)


# ---- AC11：3,000 文档 CJK 夹具叶子写入性能与字节不变性 ----


class TestCjkHtmlPerformance3000(KdSiteTestCase):
    """3,000 文档 CJK fixture：avg 15 字标题、25 字符 ASCII slug、8 categories。"""

    fixture_root = None
    leaf_slug = None

    CATEGORIES = (
        "algorithms",
        "databases",
        "networks",
        "systems",
        "ml",
        "security",
        "tooling",
        "misc",
    )
    POOL = (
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
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture_root = Path(
            tempfile.mkdtemp(prefix="knowledgedock-kd-html-perf3000-")
        ).resolve()
        store, _created = kd.initialize_store(cls.fixture_root)
        rng = random.Random(20261221)
        for index in range(3000):
            title = "".join(
                rng.choice(cls.POOL) for _ in range(rng.randint(3, 4))
            )
            body = (
                "".join(rng.choice(cls.POOL) for _ in range(6))
                + "。\n\n> [!卡点] "
                + rng.choice(cls.POOL)
                + "\n\n"
                + "".join(rng.choice(cls.POOL) for _ in range(4))
            )
            slug = f"kb-doc-{index:05d}-base-{index % 97:02d}-refx"
            if index % 10 == 0:
                # 300 篇文档引用独立资产（覆盖 F3 资产复核的 3,000 文档规模开销）
                asset_dir = store.assets_dir / slug
                asset_dir.mkdir(parents=True, exist_ok=True)
                (asset_dir / "pic.png").write_bytes(
                    f"perf-asset-{index:05d}".encode("utf-8")
                )
                body += f"\n\n![示意图](assets/{slug}/pic.png)"
            text = (
                "---\n"
                f"k_uid: kd-{index:05d}\n"
                f"title: {title}\n"
                "tags:\n"
                f"  - {rng.choice(cls.POOL)[:2]}\n"
                f"  - {rng.choice(cls.POOL)[:2]}\n"
                f"category: {cls.CATEGORIES[index % 8]}\n"
                f"summary: {rng.choice(cls.POOL)}\n"
                "valid_for: 通用\n"
                "status: curated\n"
                "updated_at: 2026-12-22\n"
                "---\n\n"
                f"{body}\n"
            )
            (store.docs_dir / f"{slug}.md").write_text(text, encoding="utf-8")
        cls.leaf_slug = f"kb-doc-02999-base-{2999 % 97:02d}-refx"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = kd.main(
                ["index", "--store-dir", str(cls.fixture_root), "--json"]
            )
        if code != 0:
            raise AssertionError(f"fixture index failed: {buffer.getvalue()}")
        payload = json.loads(buffer.getvalue())
        if payload["site"]["docs_rendered"] != 3000:
            raise AssertionError(f"fixture site mismatch: {payload}")
        if payload["site"]["media_mirrored"] < 300:
            raise AssertionError(f"fixture asset mirrors missing: {payload}")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.fixture_root is not None:
            shutil.rmtree(cls.fixture_root, ignore_errors=True)

    def test_leaf_write_performance_and_byte_identity(self):
        store = kd.KdStore(root=self.fixture_root)
        site = store.site_dir
        doc_path = store.docs_dir / f"{self.leaf_slug}.md"
        base_sha = kd.file_sha256(doc_path)
        category = self.CATEGORIES[2999 % 8]
        draft = self.input_file(
            "leaf-draft.md",
            "---\n"
            "k_uid: kd-02999\n"
            "title: 新标题叶子文档\n"
            "tags:\n"
            "  - 测试\n"
            "  - 更新\n"
            f"category: {category}\n"
            "summary: 更新后的摘要\n"
            "valid_for: 通用\n"
            "status: curated\n"
            "updated_at: 2026-12-22\n"
            "---\n\n"
            "新的正文内容 explaining 更新 leaf write。\n\n"
            "> [!卡点] 注意\n\n"
            "结束段落。\n",
        )
        doc_pages = sorted((site / "docs").glob("*.html"))
        self.assertEqual(len(doc_pages), 3000)
        total_html = len(list(site.rglob("*.html")))
        self.assertGreaterEqual(total_html, 3000)

        before_mtimes = self.site_mtime_map(store)
        sample_pages = doc_pages[::12][:250]
        self.assertGreaterEqual(len(sample_pages), 200)
        before_hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sample_pages
        }
        before_shards = {
            path.name: (
                path.stat().st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            for path in (site / "assets").glob("search-*.js")
        }
        shelf_path = site / "assets" / "shelf.js"
        self.assertLessEqual(shelf_path.stat().st_size, 450 * 1024)
        before_shelf_mtime = shelf_path.stat().st_mtime_ns
        mirror_files = sorted((site / "assets" / "media").rglob("*.png"))
        self.assertEqual(len(mirror_files), 300)
        before_mirror_mtimes = {path: path.stat().st_mtime_ns for path in mirror_files}

        mirror_calls = []
        mirror_writes = []
        mirror_fs_writes = []
        real_mirror_asset = kd._kd_mirror_asset
        real_link = os.link
        real_copyfile = shutil.copyfile
        real_replace = os.replace
        media_marker = str(site / "assets" / "media")

        def counting_mirror_asset(store_arg, site_dir_arg, asset_relpath):
            wrote = real_mirror_asset(store_arg, site_dir_arg, asset_relpath)
            mirror_calls.append(asset_relpath)
            if wrote:
                mirror_writes.append(asset_relpath)
            return wrote

        def counting_link(src, dst, *args, **kwargs):
            if str(dst).startswith(media_marker):
                mirror_fs_writes.append(("link", str(dst)))
            return real_link(src, dst, *args, **kwargs)

        def counting_copyfile(src, dst, *args, **kwargs):
            if str(dst).startswith(media_marker):
                mirror_fs_writes.append(("copyfile", str(dst)))
            return real_copyfile(src, dst, *args, **kwargs)

        def counting_replace(src, dst, *args, **kwargs):
            if str(dst).startswith(media_marker):
                mirror_fs_writes.append(("replace", str(dst)))
            return real_replace(src, dst, *args, **kwargs)

        kd._kd_mirror_asset = counting_mirror_asset
        os.link = counting_link
        shutil.copyfile = counting_copyfile
        os.replace = counting_replace
        try:
            started = time.perf_counter()
            code, out = self.run_main(
                [
                    "write",
                    self.leaf_slug,
                    "--from-file",
                    draft,
                    "--base-sha",
                    base_sha,
                    "--store-dir",
                    str(self.fixture_root),
                    "--json",
                ]
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
        finally:
            kd._kd_mirror_asset = real_mirror_asset
            os.link = real_link
            shutil.copyfile = real_copyfile
            os.replace = real_replace
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "OK")
        budget_ms = 250.0 if sys.version_info[:2] >= (3, 10) else 500.0
        shelf_size = shelf_path.stat().st_size
        changed_html = [
            rel
            for rel, mtime in self.site_mtime_map(store).items()
            if before_mtimes.get(rel) != mtime
        ]
        changed_shards = [
            name
            for name, (mtime, digest) in (
                (
                    path.name,
                    (
                        path.stat().st_mtime_ns,
                        hashlib.sha256(path.read_bytes()).hexdigest(),
                    ),
                )
                for path in (site / "assets").glob("search-*.js")
            )
            if before_shards.get(name) != (mtime, digest)
        ]
        unchanged_sample = all(
            hashlib.sha256((site / "docs" / name).read_bytes()).hexdigest() == digest
            for name, digest in before_hashes.items()
        )
        print(
            f"KD AC11 leaf write [{sys.version.split()[0]}]: {elapsed_ms:.2f} ms "
            f"(budget < {budget_ms:.0f} ms); changed_html={len(changed_html)} "
            f"of {len(doc_pages)} docs ({total_html} html total); "
            f"sample_unchanged={unchanged_sample}/{len(before_hashes)}; "
            f"changed_shards={changed_shards}; shelf.js={shelf_size} bytes; "
            f"asset_refs={len(mirror_files)}"
        )
        self.assertLess(elapsed_ms, budget_ms)
        self.assertLessEqual(len(changed_html), 3, changed_html)
        self.assertIn("docs/" + self.leaf_slug + ".html", changed_html)
        self.assertTrue(unchanged_sample)
        self.assertTrue(
            all(path.is_file() for path in mirror_files), "mirrors vanished"
        )
        self.assertEqual(
            {path: path.stat().st_mtime_ns for path in mirror_files},
            before_mirror_mtimes,
        )
        # mtime 不变不足以证明未重写（硬链接重建/拷贝回退都会保留源 mtime）：
        # 刷新必须逐个复核全部 300 份镜像且实际镜像写入为零。
        self.assertGreaterEqual(len(mirror_calls), len(mirror_files))
        self.assertEqual(mirror_writes, [])
        self.assertEqual(mirror_fs_writes, [])
        self.assertEqual(changed_shards, [f"search-{category}.js"])
        self.assertLessEqual(shelf_size, 450 * 1024)
        self.assertNotEqual(shelf_path.stat().st_mtime_ns, before_shelf_mtime)
        self.assertEqual(
            len(list((site / "docs").glob("*.html"))), 3000
        )
        # 其余 2,997 个文档页保持字节一致（哈希抽样 250 个）
        self.assertIn(
            "新的正文内容 explaining 更新 leaf write。",
            (site / "docs" / f"{self.leaf_slug}.html").read_text(encoding="utf-8"),
        )


# ---- M2：C2 离线站点 v3（书籍导航 / 分类中文名 / 差分脏集 / 待整理预览） ----


class TestSiteV3BooksAndCategories(KdSiteTestCase):
    def _three_chapter_store(self, book_entries=None, displays=None):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="甲章", category="python", body="甲正文。")
        self.write_doc(store, "doc-b", title="乙章", category="python", body="乙正文。")
        self.write_doc(store, "doc-c", title="丙章", category="python", body="丙正文。")
        self.write_doc(store, "doc-d", title="丁文档", category="database", body="丁正文。")
        if book_entries is None:
            if displays is None:
                displays = ("", "", "")
            book_entries = (
                ("doc-a", "", displays[0] or "第一章", ""),
                ("doc-b", "", displays[1], ""),
                ("doc-c", "", displays[2] or "第三章", ""),
            )
        self.write_book(
            store,
            "bk",
            title="测试书",
            category="python",
            entries=book_entries,
        )
        self.cli_index(store)
        return store

    def test_ac4_multi_book_pager_alias_resolution_and_shelf_labels(self):
        store = self.make_store()
        self.write_doc(
            store, "doc-a", title="甲章", category="data-lifecycle", body="甲正文。"
        )
        self.write_doc(
            store, "doc-b", title="乙章", category="data-lifecycle", body="乙正文。"
        )
        self.write_doc(
            store, "doc-c", title="丙章", category="data-lifecycle", body="丙正文。"
        )
        self.write_doc(
            store,
            "canon-full",
            title="规范章",
            category="llm-engineering",
            legacy=["old-alias-chapter"],
            body="规范正文。",
        )
        self.write_book(
            store,
            "bk1",
            title="架构书",
            category="data-lifecycle",
            entries=(
                ("doc-a", "", "第一章", ""),
                ("doc-b", "", "", ""),
                ("doc-c", "", "第三章", ""),
            ),
        )
        self.write_book(
            store,
            "bk2",
            title="算法书",
            category="llm-engineering",
            entries=(
                ("doc-b", "", "共享乙章", ""),
                ("old-alias-chapter", "", "", ""),
            ),
        )
        self.cli_index(store)

        doc_b_html = self.site_file(store, "docs/doc-b.html").read_text(
            encoding="utf-8"
        )
        navs = re.findall(
            r'<nav class="kd-book-pager".*?</nav>', doc_b_html, re.DOTALL
        )
        self.assertEqual(len(navs), 2)
        self.assertIn('data-book-id="bk1"', navs[0])
        self.assertIn('href="../books/bk1.html">架构书</a>', navs[0])
        self.assertIn("2 / 3", navs[0])
        self.assertIn('href="../docs/doc-a.html">上一篇：第一章</a>', navs[0])
        self.assertIn('href="../docs/doc-c.html">下一篇：第三章</a>', navs[0])
        self.assertIn('data-book-id="bk2"', navs[1])
        self.assertIn('href="../books/bk2.html">算法书</a>', navs[1])
        self.assertIn("1 / 2", navs[1])
        self.assertNotIn("上一篇", navs[1])
        self.assertIn('href="../docs/canon-full.html">下一篇：规范章</a>', navs[1])
        # bk1 中 doc-b 的 display 为空 → 回退 titles[doc-b]；bk2 中为自定义显示名
        doc_a_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("1 / 3", doc_a_html)
        self.assertIn('href="../docs/doc-b.html">下一篇：乙章</a>', doc_a_html)
        doc_c_html = self.site_file(store, "docs/doc-c.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("3 / 3", doc_c_html)
        self.assertIn('href="../docs/doc-b.html">上一篇：乙章</a>', doc_c_html)
        canon_html = self.site_file(store, "docs/canon-full.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("2 / 2", canon_html)
        self.assertIn(
            'href="../docs/doc-b.html">上一篇：共享乙章</a>', canon_html
        )

        bk2_html = self.site_file(store, "books/bk2.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/doc-b.html"', bk2_html)
        self.assertIn('href="../docs/canon-full.html"', bk2_html)
        self.assertIn("共享乙章", bk2_html)
        self.assertIn("规范章", bk2_html)
        self.assertNotIn("old-alias-chapter", bk2_html)

        shelf = self.shelf_payload(store)
        self.assertEqual(
            shelf["categories"], ["data-lifecycle", "llm-engineering"]
        )
        self.assertEqual(
            shelf["category_labels"],
            {
                "data-lifecycle": "数据生命周期",
                "llm-engineering": "大模型与 Agent 工程",
            },
        )
        books = {row[0]: row for row in shelf["books"]}
        self.assertEqual(books["bk1"][3], ["doc-a", "doc-b", "doc-c"])
        self.assertEqual(books["bk2"][3], ["doc-b", "canon-full"])
        docs = {row[0]: row for row in shelf["docs"]}
        self.assertEqual(docs["canon-full"][1], "规范章")
        app_js = self.site_file(store, "assets/app.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("category_labels", app_js)
        self.assertIn("docTitleMap", app_js)

    def test_ac5_body_only_edit_rewrites_only_own_page(self):
        store = self._three_chapter_store()
        before = self.site_html_snapshot(store)
        draft = self.input_file(
            "draft-body.md",
            make_doc_text(
                k_uid="k-uid-doc-b",
                title="乙章",
                category="python",
                body="乙正文改（仅正文）。",
            ),
        )
        self.cli_write(
            store, "doc-b", draft, "--base-sha", self.doc_sha(store, "doc-b")
        )
        after = self.site_html_snapshot(store)
        changed = [
            rel
            for rel in sorted(set(before) | set(after))
            if before.get(rel) != after.get(rel)
        ]
        self.assertEqual(changed, ["docs/doc-b.html"])
        self.assertEqual(after["books/bk.html"], before["books/bk.html"])
        self.assertEqual(after["docs/doc-a.html"], before["docs/doc-a.html"])
        self.assertEqual(after["docs/doc-c.html"], before["docs/doc-c.html"])

    def test_ac5_title_edit_rewrites_doc_book_and_direct_neighbors(self):
        store = self._three_chapter_store()
        before = self.site_html_snapshot(store)
        draft = self.input_file(
            "draft-title.md",
            make_doc_text(
                k_uid="k-uid-doc-b",
                title="乙章新",
                category="python",
                body="乙正文。",
            ),
        )
        self.cli_write(
            store, "doc-b", draft, "--base-sha", self.doc_sha(store, "doc-b")
        )
        after = self.site_html_snapshot(store)
        changed = sorted(
            rel
            for rel in set(before) | set(after)
            if before.get(rel) != after.get(rel)
        )
        self.assertEqual(
            changed,
            sorted(
                [
                    "books/bk.html",
                    "docs/doc-a.html",
                    "docs/doc-b.html",
                    "docs/doc-c.html",
                ]
            ),
        )
        doc_a = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        doc_c = self.site_file(store, "docs/doc-c.html").read_text(
            encoding="utf-8"
        )
        bk_html = self.site_file(store, "books/bk.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/doc-b.html">下一篇：乙章新</a>', doc_a)
        self.assertIn('href="../docs/doc-b.html">上一篇：乙章新</a>', doc_c)
        self.assertIn("乙章新", bk_html)
        self.assertNotIn("乙章<", bk_html)
        self.assertEqual(after["docs/doc-d.html"], before["docs/doc-d.html"])

    def test_ac5_membership_differential_dangling_to_resolvable_and_removal(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="甲章", body="甲正文。")
        self.write_doc(store, "doc-b", title="乙章", body="乙正文。")
        self.write_book(
            store,
            "bk",
            title="差分书",
            entries=(
                ("doc-a", "", "甲章", ""),
                ("missing-c", "", "待补章", ""),
                ("doc-b", "", "乙章", ""),
            ),
        )
        self.cli_index(store)
        # 悬空条目被跳过：成员 [doc-a, doc-b]
        doc_a = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("1 / 2", doc_a)
        self.assertIn('href="../docs/doc-b.html">下一篇：乙章</a>', doc_a)
        # 悬空 → 可解析：old_members != new_members → 新旧成员全刷
        self.write_doc(store, "missing-c", title="补章", body="补正文。")
        self.cli_index(store)
        doc_a = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        doc_b = self.site_file(store, "docs/doc-b.html").read_text(
            encoding="utf-8"
        )
        missing_c = self.site_file(store, "docs/missing-c.html").read_text(
            encoding="utf-8"
        )
        bk_html = self.site_file(store, "books/bk.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("1 / 3", doc_a)
        self.assertNotIn("1 / 2", doc_a)
        self.assertIn(
            'href="../docs/missing-c.html">下一篇：待补章</a>', doc_a
        )
        self.assertIn("3 / 3", doc_b)
        self.assertNotIn("2 / 2", doc_b)
        self.assertIn(
            'href="../docs/missing-c.html">上一篇：待补章</a>', doc_b
        )
        self.assertIn("2 / 3", missing_c)
        self.assertIn('href="../docs/doc-a.html">上一篇：甲章</a>', missing_c)
        self.assertIn('href="../docs/doc-b.html">下一篇：乙章</a>', missing_c)
        self.assertIn('href="../docs/missing-c.html"', bk_html)
        self.assertIn("待补章", bk_html)

        # 书内章节移除：doc-b 页不再残留导航，其余成员刷新 i / N
        self.write_book(
            store,
            "bk",
            title="差分书",
            entries=(
                ("doc-a", "", "甲章", ""),
                ("missing-c", "", "待补章", ""),
            ),
        )
        self.cli_index(store)
        doc_b = self.site_file(store, "docs/doc-b.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("kd-book-pager", doc_b)
        self.assertNotIn('href="../books/bk.html"', doc_b)
        doc_a = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        missing_c = self.site_file(store, "docs/missing-c.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("1 / 2", doc_a)
        self.assertIn('href="../docs/missing-c.html">下一篇：待补章</a>', doc_a)
        self.assertIn("2 / 2", missing_c)
        self.assertIn('href="../docs/doc-a.html">上一篇：甲章</a>', missing_c)

    def test_ac5_book_delete_removes_nav_from_members(self):
        store = self._three_chapter_store()
        before = self.site_html_snapshot(store)
        book_sha = kd.file_sha256(store.books_dir / "bk.md")
        self.cli_book(store, "delete", "bk", "--base-sha", book_sha)
        self.assertFalse(self.site_file(store, "books/bk.html").exists())
        for slug in ("doc-a", "doc-b", "doc-c"):
            html = self.site_file(store, f"docs/{slug}.html").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("kd-book-pager", html)
            self.assertNotIn('href="../books/bk.html"', html)
        after = self.site_html_snapshot(store)
        self.assertEqual(after["docs/doc-d.html"], before["docs/doc-d.html"])

    def test_display_change_propagates_to_member_pages(self):
        store = self._three_chapter_store(displays=("甲显示", "旧乙显示", "丙显示"))
        before_mtimes = self.site_mtime_map(store)
        self.write_book(
            store,
            "bk",
            title="测试书",
            category="python",
            entries=(
                ("doc-a", "", "甲显示", ""),
                ("doc-b", "", "新乙显示", ""),
                ("doc-c", "", "丙显示", ""),
            ),
        )
        self.cli_index(store)
        after_mtimes = self.site_mtime_map(store)
        changed = sorted(
            rel
            for rel, mtime in after_mtimes.items()
            if before_mtimes.get(rel) != mtime
        )
        self.assertEqual(
            changed,
            sorted(
                [
                    "books/bk.html",
                    "docs/doc-a.html",
                    "docs/doc-b.html",
                    "docs/doc-c.html",
                ]
            ),
        )
        doc_a = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        doc_c = self.site_file(store, "docs/doc-c.html").read_text(
            encoding="utf-8"
        )
        bk_html = self.site_file(store, "books/bk.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/doc-b.html">下一篇：新乙显示</a>', doc_a)
        self.assertIn('href="../docs/doc-b.html">上一篇：新乙显示</a>', doc_c)
        self.assertIn("新乙显示", bk_html)
        for rel in ("books/bk.html", "docs/doc-a.html", "docs/doc-c.html"):
            self.assertNotIn(
                "旧乙显示",
                self.site_file(store, rel).read_text(encoding="utf-8"),
                rel,
            )

    def test_two_consecutive_site_refresh_are_idempotent(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="甲章",
            body="正文指向 [[doc-b]]。\n\n## 小节\n\n正文小节。",
        )
        self.write_doc(store, "doc-b", title="乙章", body="乙正文。")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.png").write_bytes(b"capture-pic-bytes")
        self.write_book(
            store,
            "bk",
            title="幂等书",
            entries=(
                ("doc-a", "", "甲章", ""),
                ("doc-b", "", "乙章", ""),
            ),
        )
        self.cli_index(store)
        self.write_capture(
            store,
            "doc-a",
            core="## 小节\n\n素材 [[doc-b]] ![图](assets/doc-a/pic.png)。",
        )
        with kd.FileLock(store.lock_path):
            kd._kd_sync_locked(store, rebuild=False)
            summary1 = kd._kd_refresh_site_locked(store)
            snap1 = self.site_html_snapshot(store)
            edges1 = self.site_edges_rows(store)
            refs1 = self.site_asset_ref_rows(store)
            summary2 = kd._kd_refresh_site_locked(store)
            snap2 = self.site_html_snapshot(store)
            edges2 = self.site_edges_rows(store)
            refs2 = self.site_asset_ref_rows(store)
        self.assertGreaterEqual(summary1["docs_rendered"], 1)
        self.assertEqual(summary2["docs_rendered"], 0)
        self.assertEqual(summary2["books_rendered"], 0)
        self.assertEqual(snap1, snap2)
        self.assertEqual(edges1, edges2)
        self.assertEqual(refs1, refs2)
        self.assertIn(("doc-b", "doc-a", "doc"), edges1)
        self.assertIn(("doc-b", "doc-a", "capture"), edges1)
        self.assertEqual(len(edges1), len(set(edges1)))
        conn = sqlite3.connect(str(store.db_path))
        try:
            count = conn.execute("SELECT COUNT(*) FROM site_edges").fetchone()[0]
            distinct = conn.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT target, source, kind FROM site_edges)"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, len(edges1))
        self.assertEqual(count, distinct)

    def test_ac2_single_category_label_change_rewrites_only_that_category(self):
        store = self.make_store()
        self.write_doc(
            store,
            "a1",
            title="甲",
            category="llm-engineering",
            body="A 正文。",
        )
        self.write_doc(
            store, "b1", title="乙", category="general", body="B 正文。"
        )
        self.write_book(
            store,
            "bk1",
            title="模型书",
            category="llm-engineering",
            entries=(("a1", "", "甲章", ""),),
        )
        self.write_book(
            store,
            "bk2",
            title="通用书",
            category="general",
            entries=(("b1", "", "乙章", ""),),
        )
        self.cli_index(store)
        before_mtimes = self.site_mtime_map(store)
        before_shards = self.shard_mtimes(store)
        before_shelf_mtime = (
            self.site_file(store, "assets/shelf.js").stat().st_mtime_ns
        )
        label = '信息 & "图" <算法>'
        payload = self.run_json(
            [
                "category",
                "set",
                "llm-engineering",
                label,
                "--store-dir",
                str(store.root),
                "--json",
            ]
        )
        self.assertEqual(payload["status"], "OK")
        after_mtimes = self.site_mtime_map(store)
        changed = sorted(
            rel
            for rel, mtime in after_mtimes.items()
            if before_mtimes.get(rel) != mtime
        )
        self.assertEqual(changed, ["books/bk1.html", "docs/a1.html"])
        self.assertEqual(self.shard_mtimes(store), before_shards)
        self.assertNotEqual(
            self.site_file(store, "assets/shelf.js").stat().st_mtime_ns,
            before_shelf_mtime,
        )
        escaped = kd.kd_escape_html(label)
        self.assertEqual(escaped, "信息 &amp; &quot;图&quot; &lt;算法&gt;")
        for rel in ("docs/a1.html", "books/bk1.html"):
            html = self.site_file(store, rel).read_text(encoding="utf-8")
            self.assertIn(escaped, html, rel)
            self.assertGreaterEqual(html.count(escaped), 2, rel)
            self.assertNotIn(label, html, rel)
            self.assertNotIn("<算法>", html, rel)
        self.assertIn(
            f"<title>甲 · {escaped} — KnowledgeDock</title>",
            self.site_file(store, "docs/a1.html").read_text(encoding="utf-8"),
        )
        shelf_path = self.site_file(store, "assets/shelf.js")
        shelf_raw = shelf_path.read_text(encoding="utf-8")
        shelf = self.shelf_payload(store)
        self.assertEqual(shelf["categories"], ["general", "llm-engineering"])
        self.assertEqual(
            shelf["category_labels"],
            {"general": "通用", "llm-engineering": label},
        )
        self.assertNotIn(label, shelf_raw)
        self.assertNotIn("<算法>", shelf_raw)

    def test_ac3_corrupt_categories_json_index_and_open_fail_soft(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="甲",
            category="llm-engineering",
            body="正文。",
        )
        store.categories_path.write_text("{broken json", encoding="utf-8")
        payload = self.cli_index(store)
        self.assertEqual(payload["status"], "OK")
        html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("大模型与 Agent 工程", html)
        open_payload = self.run_json(
            ["open", "doc-a", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(open_payload["status"], "OK")
        html2 = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("大模型与 Agent 工程", html2)

    def test_ac3_high_version_categories_json_index_and_open_fail_soft(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="甲",
            category="llm-engineering",
            body="正文。",
        )
        store.categories_path.write_text(
            '{"schema_version": 2, "labels": {"llm-engineering": "被拒覆盖"}}',
            encoding="utf-8",
        )
        payload = self.cli_index(store)
        self.assertEqual(payload["status"], "OK")
        html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("大模型与 Agent 工程", html)
        self.assertNotIn("被拒覆盖", html)
        open_payload = self.run_json(
            ["open", "doc-a", "--store-dir", str(store.root), "--json"]
        )
        self.assertEqual(open_payload["status"], "OK")
        html2 = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("大模型与 Agent 工程", html2)
        self.assertNotIn("被拒覆盖", html2)


class TestPendingCapturesPreviewV3(KdSiteTestCase):
    def test_ac6_capture_preview_isolation_edges_and_consume(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="主文档",
            body="主文档正文。\n\n## 小节\n\n正文小节。",
        )
        self.write_doc(store, "other", title="目标文档", body="目标正文。")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.png").write_bytes(b"capture-pic-bytes")
        self.write_capture(
            store,
            "doc-a",
            capture_id=CAPTURE_ID_1,
            captured_at="2026-12-22T10:15:00",
            source_hint="<b>聊天</b>",
            core=(
                "## 小节\n\n核心 <script>alert(1)</script>\n\n"
                "![图](assets/doc-a/pic.png)\n\n见 [[other]]。"
            ),
            examples="示例 [[other|外部页]]。",
            confusion="困惑点。",
        )
        self.cli_index(store)

        doc_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('<details class="kd-pending-captures">', doc_html)
        self.assertNotIn(
            '<details class="kd-pending-captures" open', doc_html
        )
        self.assertIn("待整理新素材（1 条）", doc_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", doc_html)
        self.assertNotIn("<script>alert(1)", doc_html)
        self.assertEqual(doc_html.count("<script"), 2)  # 仅两个 whitelisted <script src>
        self.assertIn("&lt;b&gt;聊天&lt;/b&gt;", doc_html)
        self.assertIn('src="../assets/media/doc-a/pic.png"', doc_html)
        mirror = self.site_file(store, "assets/media/doc-a/pic.png")
        self.assertTrue(mirror.is_file())
        self.assertEqual(mirror.read_bytes(), b"capture-pic-bytes")
        # 独立锚点前缀：正文标题 id="小节"，素材标题 id="cap-1-小节"
        self.assertIn('id="小节"', doc_html)
        self.assertIn('id="cap-1-小节"', doc_html)
        self.assertIn('href="../docs/other.html"', doc_html)

        edges = self.site_edges_rows(store)
        self.assertIn(("other", "doc-a", "capture"), edges)
        self.assertNotIn(("other", "doc-a", "doc"), edges)
        refs = self.site_asset_ref_rows(store)
        self.assertIn(("assets/doc-a/pic.png", "capture:doc-a"), refs)
        self.assertNotIn(("assets/doc-a/pic.png", "doc:doc-a"), refs)
        other_html = self.site_file(store, "docs/other.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn('href="../docs/doc-a.html"', other_html)
        self.assertNotIn("kd-backlinks", other_html)

        # 仅文档正文修改：不误删 kind='capture' 边，预览区块仍在
        self.write_doc(
            store,
            "doc-a",
            title="主文档",
            body="主文档正文更新。\n\n## 小节\n\n正文小节更新。",
        )
        self.cli_index(store)
        edges = self.site_edges_rows(store)
        self.assertIn(("other", "doc-a", "capture"), edges)
        self.assertNotIn(("other", "doc-a", "doc"), edges)
        doc_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('<details class="kd-pending-captures">', doc_html)
        self.assertIn("主文档正文更新。", doc_html)

        # 删除 other：捕获边使本文档页标脏，预览链接回落悬空
        before_delete = doc_html
        (store.docs_dir / "other.md").unlink()
        self.cli_index(store)
        self.assertFalse(self.site_file(store, "docs/other.html").exists())
        doc_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertNotEqual(doc_html, before_delete)
        self.assertIn("kd-dangling", doc_html)
        self.assertNotIn('href="../docs/other.html"', doc_html)
        # 再创建 other：预览页重新标脏并恢复可点击链接
        self.write_doc(store, "other", title="目标文档", body="目标正文。")
        self.cli_index(store)
        doc_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('href="../docs/other.html"', doc_html)
        self.assertNotIn('href="../docs/other.html" class="kd-dangling"', doc_html)

        # --consume all：折叠区块与独占捕获图片镜像清除
        draft = self.input_file(
            "draft-consume.md",
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="主文档",
                category="python",
                body="整理后正文。\n\n## 小节\n\n最终小节。",
            ),
        )
        self.cli_write(
            store,
            "doc-a",
            draft,
            "--base-sha",
            self.doc_sha(store, "doc-a"),
            "--consume",
            "all",
        )
        doc_html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("kd-pending-captures", doc_html)
        self.assertNotIn("待整理新素材", doc_html)
        self.assertFalse(mirror.exists())
        edges = self.site_edges_rows(store)
        self.assertFalse(
            [row for row in edges if row[1] == "doc-a" and row[2] == "capture"]
        )
        refs = self.site_asset_ref_rows(store)
        self.assertFalse([row for row in refs if row[1] == "capture:doc-a"])

    def test_doc_delete_with_capture_dir_remaining_cleans_edges_and_refs(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="主文档", body="正文。")
        self.write_doc(store, "other", title="其它", body="其它正文。")
        asset_dir = store.assets_dir / "doc-a"
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "pic.png").write_bytes(b"capture-pic")
        self.write_capture(
            store,
            "doc-a",
            core="素材 ![图](assets/doc-a/pic.png) 与 [[other]]。",
        )
        self.cli_index(store)
        self.assertIn(("other", "doc-a", "capture"), self.site_edges_rows(store))
        self.assertIn(
            ("assets/doc-a/pic.png", "capture:doc-a"),
            self.site_asset_ref_rows(store),
        )
        capture_file = (
            store.captures_dir / "doc-a" / f"{CAPTURE_ID_1}.md"
        )
        self.assertTrue(capture_file.is_file())
        # 文档源被外部移除，captures/<slug>/ 与资产仍留在磁盘
        (store.docs_dir / "doc-a.md").unlink()
        self.cli_index(store)
        self.assertTrue(capture_file.is_file())
        self.assertFalse(self.site_file(store, "docs/doc-a.html").exists())
        edges = self.site_edges_rows(store)
        self.assertFalse([row for row in edges if row[1] == "doc-a"])
        refs = self.site_asset_ref_rows(store)
        self.assertFalse(
            [row for row in refs if row[1] in ("capture:doc-a", "doc:doc-a")]
        )
        self.assertFalse(
            self.site_file(store, "assets/media/doc-a/pic.png").exists()
        )


class TestRendererV3Contracts(KdSiteTestCase):
    def test_render_markdown_anchor_prefix_uses_independent_namespace(self):
        plain = kd.kd_render_markdown("## 小节", page_prefix="../")
        prefixed = kd.kd_render_markdown(
            "## 小节\n\n## 小节", page_prefix="../", anchor_prefix="cap-1-"
        )
        self.assertIn('id="小节"', plain)
        self.assertIn('id="cap-1-小节"', prefixed)
        self.assertIn('id="cap-1-小节-2"', prefixed)
        self.assertNotIn('id="小节"', prefixed)

    def test_doc_page_include_captures_false_strips_only_pending_details(self):
        doc = kd.parse_doc_text(
            make_doc_text(
                k_uid="k-uid-doc-a",
                title="主文档",
                category="llm-engineering",
                body="## 小节\n\n正文。",
            ),
            slug="doc-a",
        )
        kwargs = dict(
            pending=1,
            backlinks=["doc-b"],
            titles={"doc-a": "主文档", "doc-b": "目标"},
            known={"doc-a", "doc-b"},
            aliases={},
            category_label="标签",
            pagers=[
                {
                    "book_id": "bk",
                    "book_title": "测试书",
                    "position": 1,
                    "total": 2,
                    "prev": None,
                    "next": {"slug": "doc-b", "display": "目标"},
                }
            ],
            captures=[
                {
                    "capture_id": CAPTURE_ID_1,
                    "captured_at": "2026-12-22T10:15:00",
                    "source_hint": "聊天",
                    "core": "核心 [[doc-b]]。",
                    "examples": "",
                    "confusion": "",
                }
            ],
        )
        full = kd._kd_site_render_doc_page(doc, include_captures=True, **kwargs)
        stripped = kd._kd_site_render_doc_page(
            doc, include_captures=False, **kwargs
        )
        self.assertIn('<details class="kd-pending-captures">', full)
        self.assertNotIn("kd-pending-captures", stripped)
        self.assertNotIn("待整理新素材", stripped)
        start = full.index('<details class="kd-pending-captures">')
        end = full.index("</details>") + len("</details>")
        self.assertEqual(stripped, full[:start] + full[end:])

    def test_capture_anchor_ids_unique_across_sections_and_items(self):
        store = self.make_store()
        self.write_doc(
            store,
            "doc-a",
            title="锚点文档",
            body="## 总结\n\n正文总结。",
        )
        self.write_capture(
            store,
            "doc-a",
            capture_id=CAPTURE_ID_1,
            core="## 总结\n\n核心一。",
            examples="## 总结\n\n例子一。",
            confusion="## 总结\n\n困惑一。",
        )
        self.write_capture(
            store,
            "doc-a",
            capture_id="20261221-101600-cd34",
            core="## 总结\n\n核心二。",
            examples="例子二。",
            confusion="困惑二。",
        )
        self.cli_index(store)
        html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        ids = re.findall(r'\bid="([^"]*)"', html)
        self.assertEqual(len(ids), len(set(ids)), ids)
        for expected in (
            "总结",
            "cap-1-总结",
            "cap-1-总结-2",
            "cap-1-总结-3",
            "cap-2-总结",
        ):
            self.assertIn(expected, ids)
        # 正文与素材、素材各段与各条之间均不冲突
        self.assertEqual(html.count('id="cap-1-总结"'), 1)
        self.assertEqual(html.count('id="cap-1-总结-2"'), 1)
        self.assertEqual(html.count('id="cap-1-总结-3"'), 1)
        self.assertEqual(html.count('id="cap-2-总结"'), 1)

    def test_render_markdown_shared_used_anchors_across_calls(self):
        shared = set()
        first = kd.kd_render_markdown(
            "## 总结",
            page_prefix="../",
            anchor_prefix="cap-1-",
            used_anchors=shared,
        )
        second = kd.kd_render_markdown(
            "## 总结",
            page_prefix="../",
            anchor_prefix="cap-1-",
            used_anchors=shared,
        )
        independent = kd.kd_render_markdown(
            "## 总结", page_prefix="../", anchor_prefix="cap-1-"
        )
        self.assertIn('id="cap-1-总结"', first)
        self.assertIn('id="cap-1-总结-2"', second)
        self.assertIn('id="cap-1-总结"', independent)
        self.assertEqual(shared, {"cap-1-总结", "cap-1-总结-2"})

    def test_app_js_lookup_maps_prototype_safe_for_constructor_slug(self):
        store = self.make_store()
        self.write_doc(
            store,
            "constructor",
            title="构造器文档",
            category="constructor",
            body="正文。",
        )
        self.cli_index(store)
        shelf = self.shelf_payload(store)
        self.assertIn("constructor", [row[0] for row in shelf["docs"]])
        self.assertEqual(shelf["categories"], ["constructor"])
        self.assertEqual(
            shelf["category_labels"], {"constructor": "constructor"}
        )
        app_js = self.site_file(store, "assets/app.js").read_text(
            encoding="utf-8"
        )
        # 标题/分类映射：null-prototype 构建 + hasOwnProperty 守卫读取
        self.assertIn("var map = Object.create(null);", app_js)
        self.assertIn(
            "return Object.prototype.hasOwnProperty.call(map, slug) ? map[slug] : slug;",
            app_js,
        )
        self.assertIn(
            "return Object.prototype.hasOwnProperty.call(labels, cat) ? labels[cat] : cat;",
            app_js,
        )
        self.assertIn("labelFor(labels, cats[c])", app_js)
        self.assertIn("titleFor(titles, entries[e])", app_js)
        self.assertIn("titleFor(titles, hops[i].slug)", app_js)
        self.assertNotIn("map[slug] || slug", app_js)
        self.assertNotIn("labels[cats[c]] || cats[c]", app_js)
        # 分片缓存/全局分片表同样不读原型链继承属性
        self.assertIn("var loadedShards = Object.create(null);", app_js)
        self.assertIn(
            "Object.prototype.hasOwnProperty.call(loadedShards, cat)", app_js
        )
        self.assertIn(
            "Object.prototype.hasOwnProperty.call(window.KD_SEARCH_SHARDS, cat)",
            app_js,
        )
        self.assertIn(
            "Object.prototype.hasOwnProperty.call(window.KD_SEARCH_SHARDS, cats[c])",
            app_js,
        )
        shard_js = self.site_file(
            store, "assets/search-constructor.js"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "window.KD_SEARCH_SHARDS = window.KD_SEARCH_SHARDS || Object.create(null);",
            shard_js,
        )

    def test_pending_capture_long_body_truncated_with_notice(self):
        store = self.make_store()
        self.write_doc(store, "doc-a", title="长素材", body="正文。")
        self.write_capture(
            store,
            "doc-a",
            core="A" * 9000,
            examples="",
            confusion="",
        )
        self.cli_index(store)
        html = self.site_file(store, "docs/doc-a.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("待整理新素材（1 条）", html)
        self.assertIn("8,000", html)
        self.assertIn("kd-capture-truncated", html)
        self.assertIn("A" * 8000, html)
        self.assertNotIn("A" * 8001, html)


if __name__ == "__main__":
    unittest.main()
