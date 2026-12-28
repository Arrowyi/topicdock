# ===================== knowledgedock L8: E2 增量多页静态站 + `knowledgedock open`（D4/C5/QS1/QS4） =====================
# 站点根 `<store>/.kd/site/`：index.html、books/<book-id>.html、docs/<slug>.html、
# assets/{shelf.js, style.css, app.js}、assets/search-<category>.js、
# assets/media/<slug>/*。全部为纯派生缓存：Markdown 是唯一事实源。
# 脏集 = changed_docs ∪ backlink_delta_docs ∪ inbound_linkers(created ∪ deleted ∪
# renamed) ∪ 书籍成员差分（old_members ∪ new_members）∪ 标题变更直接邻章 ∪
# 分类中文名变化 ∪ captures_sig 变化 + affected_books + shelf.js + affected
# search-<cat>.js。
# 经典脚本，0 fetch()/0 storage/0 ESM；状态记录在派生 SQLite 的 site_* 表。

import shutil  # 标准库：站点重置/资产复制回退
import webbrowser  # 标准库：knowledgedock open 调用默认浏览器

KD_SITE_SCHEMA_VERSION = 3
KD_SITE_MEDIA_PREFIX = "assets/media/"
KD_PENDING_CAPTURE_CHAR_LIMIT = 8000
_KD_SITE_EDGE_KIND_DOC = "doc"
_KD_SITE_EDGE_KIND_CAPTURE = "capture"

_KD_SITE_DDL = (
    "CREATE TABLE IF NOT EXISTS site_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS site_docs (
        slug TEXT PRIMARY KEY,
        k_uid TEXT NOT NULL,
        source_sha TEXT NOT NULL,
        category TEXT NOT NULL,
        category_label TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        status_bit INTEGER NOT NULL,
        pending INTEGER NOT NULL,
        legacy TEXT NOT NULL,
        links TEXT NOT NULL,
        assets TEXT NOT NULL,
        captures_sig TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS site_books (
        book_id TEXT PRIMARY KEY,
        source_sha TEXT NOT NULL,
        category TEXT NOT NULL,
        category_label TEXT NOT NULL DEFAULT '',
        members TEXT NOT NULL DEFAULT '[]'
    )""",
    """CREATE TABLE IF NOT EXISTS site_edges (
        target TEXT NOT NULL,
        source TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('doc', 'capture')),
        PRIMARY KEY (target, source, kind)
    )""",
    """CREATE TABLE IF NOT EXISTS site_asset_refs (
        asset TEXT NOT NULL,
        owner TEXT NOT NULL,
        PRIMARY KEY (asset, owner)
    )""",
)

_KD_SITE_CSS = """\
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; line-height: 1.7; color: #1f2328; background: #ffffff; }
.kd-topbar { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; padding: 10px 16px; border-bottom: 1px solid #d0d7de; background: #f6f8fa; }
.kd-breadcrumb { flex: 1 1 240px; font-size: 13px; min-height: 1.4em; }
.kd-trail-link { color: #0969da; text-decoration: none; }
.kd-trail-link:hover { text-decoration: underline; }
.kd-trail-sep { color: #57606a; }
.kd-searchbox { position: relative; flex: 0 1 280px; }
.kd-searchbox input { width: 100%; padding: 6px 10px; border: 1px solid #d0d7de; border-radius: 6px; font-size: 14px; }
.kd-search-results { position: absolute; z-index: 5; left: 0; right: 0; top: 100%; background: #ffffff; border: 1px solid #d0d7de; border-radius: 6px; max-height: 60vh; overflow: auto; }
.kd-search-row { padding: 6px 10px; border-bottom: 1px solid #eaeef2; font-size: 13px; }
.kd-search-row:last-child { border-bottom: 0; }
.kd-search-meta { color: #57606a; font-size: 12px; }
.kd-layout { display: flex; align-items: flex-start; }
.kd-shelf { flex: 0 0 260px; max-height: calc(100vh - 56px); overflow: auto; padding: 12px; border-right: 1px solid #d0d7de; font-size: 14px; }
.kd-shelf-title { font-size: 15px; margin: 0 0 8px; }
.kd-shelf-heading { font-size: 13px; margin: 14px 0 6px; color: #57606a; }
.kd-shelf-list { list-style: none; margin: 0; padding: 0; }
.kd-shelf-item { margin: 2px 0; }
.kd-shelf-book { margin: 6px 0 10px; }
.kd-shelf-book-title { font-weight: 600; color: #1f2328; text-decoration: none; }
.kd-badge { display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 8px; font-size: 11px; background: #ddf4ff; color: #0969da; }
.kd-badge-raw { background: #fff8c5; color: #9a6700; }
.kd-content { flex: 1 1 auto; min-width: 0; padding: 20px 28px 60px; max-width: 900px; }
.kd-doc-header h1, .kd-book h1 { margin: 0 0 8px; font-size: 26px; line-height: 1.3; }
.kd-doc-meta { color: #57606a; font-size: 13px; margin-bottom: 18px; }
.kd-doc-meta span { margin-right: 10px; }
.kd-link { color: #0969da; text-decoration: none; }
.kd-link:hover { text-decoration: underline; }
.kd-dangling { color: #9a6700; border-bottom: 1px dashed #9a6700; }
.kd-blocked-url { color: #57606a; text-decoration: line-through; }
.kd-code { background: #f6f8fa; padding: 10px 12px; border-radius: 6px; overflow: auto; font-size: 13px; }
.kd-callout { border-left: 4px solid #0969da; background: #f0f6ff; padding: 8px 12px; border-radius: 0 6px 6px 0; margin: 12px 0; }
.kd-callout-title { font-weight: 600; font-size: 13px; margin-bottom: 4px; }
.kd-callout-pitfall { border-left-color: #cf222e; background: #ffebe9; }
.kd-callout-supplement { border-left-color: #0969da; background: #f0f6ff; }
.kd-callout-boundary { border-left-color: #9a6700; background: #fff8c5; }
.kd-quote { border-left: 4px solid #d0d7de; margin: 12px 0; padding: 4px 12px; color: #57606a; }
.kd-table { border-collapse: collapse; margin: 12px 0; }
.kd-table th, .kd-table td { border: 1px solid #d0d7de; padding: 4px 8px; text-align: left; }
.kd-mermaid { margin: 16px 0; overflow: auto; }
.kd-mermaid-svg { max-width: 100%; height: auto; }
.kd-mermaid-cluster-label { font-family: inherit; }
.kd-mermaid-label { font-family: inherit; }
.kd-backlinks { margin-top: 32px; border-top: 1px solid #d0d7de; padding-top: 12px; }
.kd-book-pager { margin: 12px 0 18px; padding: 8px 12px; border: 1px solid #d0d7de; border-radius: 6px; font-size: 13px; background: #f6f8fa; }
.kd-pager-book { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; }
.kd-book-link { color: #0969da; text-decoration: none; font-weight: 600; }
.kd-pager-position { color: #57606a; }
.kd-pager-links { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 6px; }
.kd-pager-prev, .kd-pager-next { color: #0969da; text-decoration: none; }
.kd-pending-captures { margin-top: 24px; border: 1px dashed #9a6700; border-radius: 6px; padding: 8px 12px; background: #fff8c5; }
.kd-pending-captures summary { cursor: pointer; font-weight: 600; }
.kd-pending-capture-list { list-style: decimal; padding-left: 22px; }
.kd-pending-capture { margin: 12px 0; }
.kd-capture-meta { color: #57606a; font-size: 12px; }
.kd-capture-meta span { margin-right: 10px; }
.kd-capture-section-title { margin: 8px 0 4px; font-size: 13px; }
.kd-capture-truncated { color: #9a6700; font-size: 12px; }
.kd-book-toc { list-style: decimal; }
.kd-book-part { font-weight: 600; margin-top: 16px; }
.kd-book-gloss { color: #57606a; font-size: 13px; }
@media (max-width: 720px) { .kd-layout { display: block; } .kd-shelf { max-height: none; border-right: 0; border-bottom: 1px solid #d0d7de; } .kd-content { padding: 16px; } }
"""

_KD_SITE_APP_JS = """\
(function () {
  "use strict";
  var body = document.body;
  function attr(el, name, fallback) {
    var value = el ? el.getAttribute(name) : null;
    return value === null || value === "" ? fallback : value;
  }
  var root = attr(body, "data-kd-root", ".");
  var currentSlug = attr(body, "data-kd-slug", "");
  var currentCat = attr(body, "data-kd-cat", "");
  function make(tag, cls, text) {
    var el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== null && text !== undefined) el.textContent = String(text);
    return el;
  }
  function clearNode(el) { while (el.firstChild) el.removeChild(el.firstChild); }
  function slugOk(value) { return /^[a-z0-9][a-z0-9-]{0,63}$/.test(value); }
  function docHref(slug, anchor) {
    var href = root + "/docs/" + slug + ".html";
    if (anchor) href += "#" + anchor;
    return href;
  }
  function bookHref(bookId) { return root + "/books/" + bookId + ".html"; }
  function shelfData() { return window.KD_SHELF || null; }
  function docTitleMap(data) {
    var map = Object.create(null);
    var docs = (data && data.docs) || [];
    for (var i = 0; i < docs.length; i++) map[docs[i][0]] = docs[i][1];
    return map;
  }
  function titleFor(map, slug) {
    return Object.prototype.hasOwnProperty.call(map, slug) ? map[slug] : slug;
  }
  function labelFor(labels, cat) {
    return Object.prototype.hasOwnProperty.call(labels, cat) ? labels[cat] : cat;
  }
  function renderShelf() {
    var host = document.getElementById("kd-shelf");
    var data = shelfData();
    if (!host || !data) return;
    clearNode(host);
    host.appendChild(make("h2", "kd-shelf-title", "书架"));
    var cats = data.categories || [];
    var docs = data.docs || [];
    var books = data.books || [];
    var titles = docTitleMap(data);
    var labels = data.category_labels || Object.create(null);
    if (books.length) {
      var bookSection = make("section", "kd-shelf-books", null);
      bookSection.appendChild(make("h3", "kd-shelf-heading", "书籍"));
      for (var b = 0; b < books.length; b++) {
        var book = books[b];
        var bookWrap = make("div", "kd-shelf-book", null);
        var bookLink = make("a", "kd-shelf-book-title", book[1]);
        bookLink.setAttribute("href", bookHref(book[0]));
        bookLink.setAttribute("data-kd-book", book[0]);
        bookWrap.appendChild(bookLink);
        var entries = book[3] || [];
        if (entries.length) {
          var list = make("ul", "kd-shelf-list", null);
          for (var e = 0; e < entries.length; e++) {
            var entry = make("li", "kd-shelf-item", null);
            var entryLink = make("a", "kd-link", titleFor(titles, entries[e]));
            entryLink.setAttribute("href", docHref(entries[e], ""));
            entryLink.setAttribute("data-kd-doc", entries[e]);
            entry.appendChild(entryLink);
            list.appendChild(entry);
          }
          bookWrap.appendChild(list);
        }
        bookSection.appendChild(bookWrap);
      }
      host.appendChild(bookSection);
    }
    for (var c = 0; c < cats.length; c++) {
      var rows = [];
      for (var d = 0; d < docs.length; d++) {
        if (docs[d][2] === c) rows.push(docs[d]);
      }
      if (!rows.length) continue;
      var section = make("section", "kd-shelf-category", null);
      section.appendChild(make("h3", "kd-shelf-heading", labelFor(labels, cats[c])));
      var ul = make("ul", "kd-shelf-list", null);
      for (var r = 0; r < rows.length; r++) {
        var row = rows[r];
        var li = make("li", "kd-shelf-item", null);
        var link = make("a", row[0] === currentSlug ? "kd-link kd-current" : "kd-link", row[1]);
        link.setAttribute("href", docHref(row[0], ""));
        link.setAttribute("data-kd-doc", row[0]);
        li.appendChild(link);
        if (row[3] === 1) {
          var label = row[4] > 0 ? "待整理 +" + row[4] : "待整理";
          li.appendChild(make("span", "kd-badge kd-badge-raw", label));
        }
        ul.appendChild(li);
      }
      section.appendChild(ul);
      host.appendChild(section);
    }
  }
  var loadedShards = Object.create(null);
  function loadShard(cat, done) {
    if (
      Object.prototype.hasOwnProperty.call(loadedShards, cat) ||
      (window.KD_SEARCH_SHARDS &&
        Object.prototype.hasOwnProperty.call(window.KD_SEARCH_SHARDS, cat))
    ) {
      loadedShards[cat] = true;
      done();
      return;
    }
    var tag = document.createElement("script");
    tag.setAttribute("src", root + "/assets/search-" + cat + ".js");
    tag.setAttribute("charset", "utf-8");
    var finished = false;
    function finish() {
      if (finished) return;
      finished = true;
      loadedShards[cat] = true;
      done();
    }
    tag.addEventListener("load", finish);
    tag.addEventListener("error", finish);
    document.head.appendChild(tag);
  }
  function loadShards(cats, done) {
    var remaining = cats.length;
    if (!remaining) { done(); return; }
    for (var i = 0; i < cats.length; i++) {
      (function (cat) {
        loadShard(cat, function () {
          remaining -= 1;
          if (remaining === 0) done();
        });
      })(cats[i]);
    }
  }
  function renderSearchResults(items, query) {
    var host = document.getElementById("kd-search-results");
    if (!host) return;
    clearNode(host);
    var needle = query.toLowerCase();
    var shown = 0;
    for (var i = 0; i < items.length && shown < 20; i++) {
      var item = items[i];
      var hay = (item.slug + " " + item.title + " " + (item.tags || []).join(" ") + " " + item.summary).toLowerCase();
      if (needle && hay.indexOf(needle) === -1) continue;
      var row = make("div", "kd-search-row", null);
      var link = make("a", "kd-search-hit", item.title || item.slug);
      link.setAttribute("href", docHref(item.slug, ""));
      link.setAttribute("data-kd-doc", item.slug);
      row.appendChild(link);
      row.appendChild(make("span", "kd-search-meta", " " + item.slug));
      host.appendChild(row);
      shown += 1;
    }
  }
  function runSearch(query) {
    var data = shelfData();
    var cats = [];
    if (currentCat) {
      cats = [currentCat];
    } else if (data && data.categories) {
      cats = data.categories.slice(0);
    }
    loadShards(cats, function () {
      var items = [];
      for (var c = 0; c < cats.length; c++) {
        var shard = (window.KD_SEARCH_SHARDS &&
          Object.prototype.hasOwnProperty.call(window.KD_SEARCH_SHARDS, cats[c]))
          ? window.KD_SEARCH_SHARDS[cats[c]]
          : [];
        for (var i = 0; i < shard.length; i++) items.push(shard[i]);
      }
      renderSearchResults(items, query);
    });
  }
  function safeAnchor(value) {
    return String(value || "").replace(/[^0-9A-Za-z\\u4e00-\\u9fff_-]/g, "");
  }
  function parseTrail() {
    var query = window.location.search || "";
    if (query.charAt(0) === "?") query = query.slice(1);
    var parts = query.split("&");
    var raw = "";
    for (var i = 0; i < parts.length; i++) {
      var eq = parts[i].indexOf("=");
      var key = eq === -1 ? parts[i] : parts[i].slice(0, eq);
      var decodedKey = key;
      try { decodedKey = decodeURIComponent(key); } catch (err) { decodedKey = key; }
      if (decodedKey !== "trail") continue;
      raw = eq === -1 ? "" : parts[i].slice(eq + 1);
      try { raw = decodeURIComponent(raw); } catch (err2) { raw = ""; }
      break;
    }
    var hops = [];
    if (!raw) return hops;
    var segments = raw.split(",");
    for (var s = 0; s < segments.length; s++) {
      if (!segments[s]) continue;
      var pair = segments[s].split("~");
      var slug = pair[0];
      var anchor = safeAnchor(pair.length > 1 ? pair[1] : "");
      if (slugOk(slug)) hops.push({ slug: slug, anchor: anchor });
    }
    if (hops.length > 10) hops = hops.slice(hops.length - 10);
    return hops;
  }
  function trailQueryFor() {
    var list = parseTrail();
    if (currentSlug) {
      var anchor = safeAnchor((window.location.hash || "").replace(/^#/, ""));
      list.push({ slug: currentSlug, anchor: anchor });
    }
    if (list.length > 10) list = list.slice(list.length - 10);
    var pairs = [];
    for (var i = 0; i < list.length; i++) pairs.push(list[i].slug + "~" + list[i].anchor);
    return "?trail=" + encodeURIComponent(pairs.join(","));
  }
  function renderTrail() {
    var host = document.getElementById("kd-breadcrumb");
    if (!host) return;
    clearNode(host);
    var hops = parseTrail();
    var titles = docTitleMap(shelfData());
    for (var i = 0; i < hops.length; i++) {
      var link = make("a", "kd-trail-link", titleFor(titles, hops[i].slug));
      link.setAttribute("href", docHref(hops[i].slug, hops[i].anchor));
      host.appendChild(link);
      if (i < hops.length - 1) host.appendChild(make("span", "kd-trail-sep", " / "));
    }
  }
  document.addEventListener("click", function (event) {
    var target = event.target;
    while (target && target !== document) {
      if (target.tagName === "A") break;
      target = target.parentNode;
    }
    if (!target || target.tagName !== "A") return;
    var href = target.getAttribute("href") || "";
    if (href.indexOf("?") !== -1) return;
    if (href.indexOf("/docs/") === -1) return;
    var hash = "";
    var hashAt = href.indexOf("#");
    var base = href;
    if (hashAt !== -1) {
      hash = href.slice(hashAt);
      base = href.slice(0, hashAt);
    }
    target.setAttribute("href", base + trailQueryFor() + hash);
  });
  renderShelf();
  renderTrail();
  var input = document.getElementById("kd-search-input");
  if (input) {
    input.addEventListener("input", function () {
      var value = String(input.value || "").trim();
      var host = document.getElementById("kd-search-results");
      if (!value) {
        if (host) clearNode(host);
        return;
      }
      runSearch(value);
    });
  }
})();
"""

_KD_SITE_PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="__PREFIX__assets/style.css">
</head>
<body data-kd-root="__ROOT__" data-kd-slug="__SLUG__" data-kd-cat="__CAT__">
<header class="kd-topbar">
<nav id="kd-breadcrumb" class="kd-breadcrumb" aria-label="面包屑"></nav>
<div class="kd-searchbox"><input id="kd-search-input" type="search" placeholder="搜索当前分类" autocomplete="off"><div id="kd-search-results" class="kd-search-results"></div></div>
</header>
<div class="kd-layout">
<aside id="kd-shelf" class="kd-shelf" aria-label="书架"></aside>
<main class="kd-content">
__CONTENT__
</main>
</div>
<script src="__PREFIX__assets/shelf.js"></script>
<script src="__PREFIX__assets/app.js"></script>
</body>
</html>
"""


# ---- 基础写盘 / JSON-for-JS 转义 ----


def _kd_site_write_text(path: Path, text: str, force: bool = False) -> None:
    """写站点派生文件（临时名 + os.replace；派生缓存不做 fsync）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    if not force and path.is_file():
        try:
            if path.read_bytes() == data:
                return
        except OSError:
            pass
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def _kd_json_for_js(obj) -> str:
    """JSON 序列化为可安全嵌入经典 JS 的字面量（`<`/`>`/`&` 转 \\uXXXX）。"""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _kd_site_page(title: str, root: str, slug: str, cat: str, content: str) -> str:
    prefix = root + "/" if root else ""
    return (
        _KD_SITE_PAGE_HTML.replace("__TITLE__", kd_escape_html(title))
        .replace("__PREFIX__", kd_escape_html(prefix))
        .replace("__ROOT__", kd_escape_html(root))
        .replace("__SLUG__", kd_escape_html(slug))
        .replace("__CAT__", kd_escape_html(cat))
        .replace("__CONTENT__", content)
    )


# ---- 站点表初始化与状态读取 ----


def _kd_site_meta_get(conn, key: str, default=None):
    try:
        row = conn.execute(
            "SELECT value FROM site_meta WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error:
        return default
    return row[0] if row is not None else default


def _kd_site_ensure_schema(conn) -> None:
    for statement in _KD_SITE_DDL:
        conn.execute(statement)


def _kd_site_drop_tables(conn) -> None:
    """丢弃旧站点 schema 表（schema 版本升级/冷重建前由 DDL 重建）。"""
    for name in (
        "site_asset_refs",
        "site_edges",
        "site_books",
        "site_docs",
        "site_meta",
    ):
        conn.execute(f"DROP TABLE IF EXISTS {name}")


def _kd_site_reset(conn, site_dir: Path) -> None:
    if site_dir.exists():
        shutil.rmtree(site_dir, ignore_errors=True)
    for name in (
        "site_docs",
        "site_books",
        "site_edges",
        "site_asset_refs",
        "site_meta",
    ):
        conn.execute(f"DELETE FROM {name}")
    for sub in ("docs", "books", "assets"):
        (site_dir / sub).mkdir(parents=True, exist_ok=True)


def _kd_site_owner_doc(slug: str) -> str:
    return "doc:" + slug


def _kd_site_owner_book(book_id: str) -> str:
    return "book:" + book_id


def _kd_site_owner_capture(slug: str) -> str:
    return "capture:" + slug


# 独占媒体判定（M3 `export --site` 默认剥离复用此规则）：一个资产仅当其在
# `site_asset_refs` 中的全部 owner 均以 `capture:` 为前缀时，才视为仅由待整理
# 素材独占引用（不由正式文档/书籍页面引用）；默认导出据此跳过复制/删除。


def _kd_site_load_current_docs(conn) -> dict:
    current = {}
    for row in conn.execute(
        "SELECT slug, k_uid, title, category, status, pending_captures,"
        " sha256, legacy_slugs FROM docs ORDER BY slug"
    ):
        pending = int(row["pending_captures"])
        status_bit = (
            1
            if derive_effective_status(row["status"], pending) == KD_STATUS_RAW
            else 0
        )
        try:
            legacy = json.loads(row["legacy_slugs"])
        except (TypeError, ValueError):
            legacy = []
        if not isinstance(legacy, list):
            legacy = []
        current[row["slug"]] = {
            "k_uid": row["k_uid"],
            "title": row["title"],
            "category": row["category"],
            "status_bit": status_bit,
            "pending": pending,
            "sha": row["sha256"],
            "legacy": [str(item) for item in legacy],
        }
    return current


def _kd_site_load_current_books(conn) -> dict:
    books = {}
    for row in conn.execute(
        "SELECT book_id, title, category, summary, sha256, entries, intro"
        " FROM books ORDER BY book_id"
    ):
        try:
            entries = json.loads(row["entries"])
        except (TypeError, ValueError):
            entries = []
        books[row["book_id"]] = {
            "title": row["title"],
            "category": row["category"],
            "summary": row["summary"],
            "sha": row["sha256"],
            "entries": entries if isinstance(entries, list) else [],
            "intro": row["intro"],
        }
    return books


def _kd_site_load_prev_docs(conn) -> dict:
    prev = {}
    for row in conn.execute(
        "SELECT slug, k_uid, source_sha, category, category_label, title,"
        " status_bit, pending, legacy, captures_sig FROM site_docs"
    ):
        try:
            legacy = json.loads(row["legacy"])
        except (TypeError, ValueError):
            legacy = []
        prev[row["slug"]] = {
            "k_uid": row["k_uid"],
            "source_sha": row["source_sha"],
            "category": row["category"],
            "category_label": row["category_label"],
            "title": row["title"],
            "status_bit": int(row["status_bit"]),
            "pending": int(row["pending"]),
            "legacy": legacy if isinstance(legacy, list) else [],
            "captures_sig": row["captures_sig"],
        }
    return prev


def _kd_site_load_prev_books(conn) -> dict:
    prev = {}
    for row in conn.execute(
        "SELECT book_id, source_sha, category, category_label, members"
        " FROM site_books"
    ):
        try:
            members = json.loads(row["members"])
        except (TypeError, ValueError):
            members = []
        prev[row["book_id"]] = {
            "source_sha": row["source_sha"],
            "category": row["category"],
            "category_label": row["category_label"],
            "members": [str(item) for item in members]
            if isinstance(members, list)
            else [],
        }
    return prev


def _kd_site_load_captures(conn) -> dict:
    """按目录 slug 读取 SQLite `captures` 有效记录（capture_id ASC 归组）。"""
    grouped = {}
    for row in conn.execute(
        "SELECT slug, capture_id, captured_at, source_hint, core, examples,"
        " confusion, sha256 FROM captures ORDER BY slug, capture_id ASC"
    ):
        grouped.setdefault(row["slug"], []).append(
            {
                "capture_id": row["capture_id"],
                "captured_at": row["captured_at"],
                "source_hint": row["source_hint"],
                "core": row["core"],
                "examples": row["examples"],
                "confusion": row["confusion"],
                "sha256": row["sha256"],
            }
        )
    return grouped


def _kd_site_captures_sig(rows) -> str:
    """目录 slug 有效 capture 的 `(capture_id, sha256)` 序列 → SHA-256；无记录为 ''。"""
    if not rows:
        return ""
    payload = [[row["capture_id"], row["sha256"]] for row in rows]
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _kd_site_doc_detail(conn, slug: str):
    """读取 site_docs 的 links/assets JSON（仅对变化/删除文档查询）。"""
    row = conn.execute(
        "SELECT links, assets FROM site_docs WHERE slug = ?", (slug,)
    ).fetchone()
    if row is None:
        return [], []
    try:
        links = json.loads(row["links"])
    except (TypeError, ValueError):
        links = []
    try:
        assets = json.loads(row["assets"])
    except (TypeError, ValueError):
        assets = []
    return (
        links if isinstance(links, list) else [],
        assets if isinstance(assets, list) else [],
    )


# ---- 资产引用 / 站点媒体镜像 ----


_KD_SITE_ASSET_REF_RE = re.compile(r"assets/[A-Za-z0-9._\-/]+")


def _kd_extract_asset_refs(body: str) -> list:
    """兼容别名：目的地感知资产引用提取（与渲染器共用 URL 接受逻辑）。"""
    return kd_extract_asset_refs(body)


def _kd_site_owner_assets(conn, owner: str) -> list:
    return [
        row[0]
        for row in conn.execute(
            "SELECT asset FROM site_asset_refs WHERE owner = ? ORDER BY asset",
            (owner,),
        )
    ]


def _kd_recheck_referenced_assets(store: KdStore, site_dir: Path, conn):
    """按 `(mtime_ns, size)` 复核全部被引用资产的镜像状态（不触碰任何 HTML）。

    外部编辑器原子替换已引用图片（Markdown 所有者未变）时，此步在增量刷新中
    重镜像；源文件缺失时移除陈旧镜像。返回 `(mirrored, removed)` 计数。
    """
    mirrored = 0
    removed = 0
    assets = [
        row[0]
        for row in conn.execute("SELECT DISTINCT asset FROM site_asset_refs")
    ]
    for asset in sorted(assets):
        if (store.root / asset).is_file():
            if _kd_mirror_asset(store, site_dir, asset):
                mirrored += 1
        else:
            if _kd_remove_mirror(site_dir, asset):
                removed += 1
    return mirrored, removed


def _kd_mirror_asset(store: KdStore, site_dir: Path, asset_relpath: str) -> bool:
    """镜像 `assets/<slug>/<file>` → `.kd/site/assets/media/<slug>/<file>`。

    优先硬链接；跨设备/失败回退为复制并回填 mtime；目标已同步返回 False。
    """
    if not asset_relpath.startswith("assets/"):
        return False
    rest = asset_relpath[len("assets/"):]
    if not _kd_asset_relpath_ok(rest):
        return False
    src = store.root / asset_relpath
    if not src.is_file():
        return False
    dst = site_dir / "assets" / "media" / rest
    try:
        src_stat = src.stat()
    except OSError:
        return False
    try:
        dst_stat = dst.stat()
        if (
            dst_stat.st_mtime_ns == src_stat.st_mtime_ns
            and dst_stat.st_size == src_stat.st_size
        ):
            return False
    except OSError:
        pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst.unlink()
    except OSError:
        pass
    try:
        os.link(src, dst)
        return True
    except OSError:
        pass
    shutil.copyfile(src, dst)
    try:
        os.utime(dst, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    except OSError:
        pass
    return True


def _kd_remove_mirror(site_dir: Path, asset_relpath: str) -> bool:
    if not asset_relpath.startswith("assets/"):
        return False
    rest = asset_relpath[len("assets/"):]
    if not _kd_asset_relpath_ok(rest):
        return False
    dst = site_dir / "assets" / "media" / rest
    try:
        dst.unlink()
        return True
    except OSError:
        return False


def _kd_prune_empty_site_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass


# ---- 渲染：文档页 / 书籍页 / shelf.js / search shard ----


def _kd_site_book_refs(book: dict) -> set:
    refs = set()
    for entry in book.get("entries") or []:
        if isinstance(entry, dict):
            target = entry.get("target_slug")
            if isinstance(target, str) and KD_SLUG_RE.fullmatch(target):
                refs.add(target)
    refs.update(_kd_extract_wikilinks(book.get("intro") or ""))
    return refs


def _kd_site_resolve_book_entries(
    book: dict, *, known: set, aliases: dict, titles: dict
) -> list:
    """统一书籍条目解析（书架 / 书籍页 / 文档上下章导航共享）。

    条目 target 按 `known` → `aliases`（`legacy_slugs`）解析为规范 slug；
    无法解析的悬空目标跳过；按首次出现去重；显示名取
    `entry.display or titles[resolved_slug]`。
    """
    resolved = []
    seen = set()
    for entry in book.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        raw_target = entry.get("target_slug")
        if not isinstance(raw_target, str) or not raw_target:
            continue
        if raw_target in known:
            slug = raw_target
        else:
            candidate = aliases.get(raw_target)
            slug = candidate if candidate in known else None
        if slug is None or slug in seen:
            continue
        seen.add(slug)
        display = entry.get("display") or titles.get(slug) or slug
        resolved.append(
            {
                "slug": slug,
                "display": str(display),
                "heading": str(entry.get("heading") or ""),
                "gloss": str(entry.get("gloss") or ""),
                "part": str(entry.get("part") or ""),
                "ordinal": entry.get("ordinal", 0),
            }
        )
    return resolved


def _kd_site_book_pagers(books: dict, resolved_books: dict) -> dict:
    """slug → 所属书籍上下文列表（book_id ASC 顺序，含 prev/next 解析后条目）。"""
    pagers = {}
    for book_id in sorted(books):
        entries = resolved_books.get(book_id) or []
        total = len(entries)
        for index, entry in enumerate(entries):
            ctx = {
                "book_id": book_id,
                "book_title": str(books[book_id].get("title") or ""),
                "position": index + 1,
                "total": total,
                "prev": entries[index - 1] if index > 0 else None,
                "next": entries[index + 1] if index + 1 < total else None,
            }
            pagers.setdefault(entry["slug"], []).append(ctx)
    return pagers


def _kd_site_render_book_pagers(pagers) -> str:
    parts = []
    for ctx in pagers or ():
        book_id = ctx["book_id"]
        parts.append(
            '<nav class="kd-book-pager" data-book-id="'
            + kd_escape_html(book_id)
            + '">'
        )
        parts.append(
            '<div class="kd-pager-book"><a class="kd-book-link" href="../books/'
            + kd_escape_html(book_id + ".html")
            + '">'
            + kd_escape_html(ctx.get("book_title") or "")
            + '</a> <span class="kd-pager-position">'
            + f'{ctx["position"]} / {ctx["total"]}'
            + "</span></div>"
        )
        links = []
        prev_entry = ctx.get("prev")
        if prev_entry is not None:
            links.append(
                '<a class="kd-pager-prev" href="../docs/'
                + kd_escape_html(prev_entry["slug"] + ".html")
                + '">上一篇：'
                + kd_escape_html(prev_entry["display"])
                + "</a>"
            )
        next_entry = ctx.get("next")
        if next_entry is not None:
            links.append(
                '<a class="kd-pager-next" href="../docs/'
                + kd_escape_html(next_entry["slug"] + ".html")
                + '">下一篇：'
                + kd_escape_html(next_entry["display"])
                + "</a>"
            )
        if links:
            parts.append('<div class="kd-pager-links">' + "".join(links) + "</div>")
        parts.append("</nav>")
    return "".join(parts)


def _kd_site_render_pending_captures(
    captures: list, *, known: set, aliases: dict
) -> str:
    """文末默认折叠的待整理素材安全预览（M2 本地预览块；M3 默认导出剥离）。"""
    if not captures:
        return ""
    parts = [
        '<details class="kd-pending-captures">',
        f"<summary>待整理新素材（{len(captures)} 条）</summary>",
        '<ol class="kd-pending-capture-list">',
    ]
    for index, capture in enumerate(captures, 1):
        anchor_prefix = f"cap-{index}-"
        used_anchors = set()
        parts.append(
            '<li class="kd-pending-capture" data-capture-id="'
            + kd_escape_html(capture.get("capture_id") or "")
            + '">'
        )
        parts.append(
            '<div class="kd-capture-meta"><span class="kd-capture-time">'
            + kd_escape_html(capture.get("captured_at") or "")
            + '</span><span class="kd-capture-hint">'
            + kd_escape_html(capture.get("source_hint") or "")
            + "</span></div>"
        )
        remaining = KD_PENDING_CAPTURE_CHAR_LIMIT
        truncated = False
        for label, key in (
            ("Core", "core"),
            ("Examples", "examples"),
            ("Confusion", "confusion"),
        ):
            raw = capture.get(key)
            text = raw if isinstance(raw, str) else ""
            if not text.strip():
                continue
            if remaining <= 0:
                truncated = True
                continue
            if len(text) > remaining:
                text = text[:remaining]
                truncated = True
            remaining -= len(text)
            section_html = kd_render_markdown(
                text,
                page_prefix="../",
                known_slugs=known,
                slug_aliases=aliases,
                anchor_prefix=anchor_prefix,
                used_anchors=used_anchors,
            )
            parts.append(
                f'<section class="kd-capture-section" data-section="{key}">'
                f'<h4 class="kd-capture-section-title">{label}</h4>'
                f'<div class="kd-capture-body">{section_html}</div>'
                "</section>"
            )
        if truncated:
            parts.append(
                '<p class="kd-capture-truncated">内容较长，单条仅展示前 '
                f"{KD_PENDING_CAPTURE_CHAR_LIMIT:,} 字符（已截断）。</p>"
            )
        parts.append("</li>")
    parts.append("</ol></details>")
    return "".join(parts)


def _kd_site_render_doc_page(
    doc: KdDoc,
    *,
    pending: int,
    backlinks: list,
    titles: dict,
    known: set,
    aliases: dict,
    category_label: str = "",
    pagers: list = (),
    captures: list = (),
    include_captures: bool = True,
) -> str:
    """渲染文档页。

    `include_captures=False` 时仅省略文末 `<details class="kd-pending-captures">`
    区块，导航/元信息/反链与 `True` 版本逐字节一致（M3 默认导出剥离复用）。
    """
    effective = derive_effective_status(doc.status, pending)
    pending_label = (
        f"待整理 (+{pending} 条新素材)" if pending > 0 else ("待整理" if effective == KD_STATUS_RAW else "已整理")
    )
    shown_category = category_label or doc.category
    body_html = kd_render_markdown(
        doc.body,
        page_prefix="../",
        known_slugs=known,
        slug_aliases=aliases,
    )
    pager_html = _kd_site_render_book_pagers(pagers)
    backlinks_html = ""
    if backlinks:
        parts = ['<section class="kd-backlinks"><h2>被引用</h2><ul>']
        for source in backlinks:
            parts.append(
                '<li><a class="kd-link" href="../docs/'
                + kd_escape_html(source)
                + '.html">'
                + kd_escape_html(titles.get(source, source))
                + "</a></li>"
            )
        parts.append("</ul></section>")
        backlinks_html = "".join(parts)
    captures_html = ""
    if include_captures:
        captures_html = _kd_site_render_pending_captures(
            captures, known=known, aliases=aliases
        )
    meta = (
        '<div class="kd-doc-meta">'
        f'<span class="kd-category">{kd_escape_html(shown_category)}</span>'
        f'<span class="kd-status">{kd_escape_html(pending_label)}</span>'
        f'<span class="kd-updated">更新于 {kd_escape_html(doc.updated_at)}</span>'
        "</div>"
    )
    content = (
        f'<article class="kd-doc" data-slug="{kd_escape_html(doc.slug)}">'
        f"<header class=\"kd-doc-header\"><h1>{kd_escape_html(doc.title)}</h1>{meta}</header>"
        f"{pager_html}"
        f'<div class="kd-doc-body">{body_html}</div>'
        f"{backlinks_html}"
        f"{captures_html}</article>"
    )
    return _kd_site_page(
        f"{doc.title} · {shown_category} — KnowledgeDock",
        "..",
        doc.slug,
        doc.category,
        content,
    )


def _kd_site_render_book_page(
    book_id: str,
    book: dict,
    *,
    titles: dict,
    known: set,
    aliases: dict,
    category_label: str = "",
    resolved_entries: list = None,
) -> str:
    intro_html = kd_render_markdown(
        book.get("intro") or "",
        page_prefix="../",
        known_slugs=known,
        slug_aliases=aliases,
    )
    shown_category = category_label or book["category"]
    if resolved_entries is None:
        resolved_entries = _kd_site_resolve_book_entries(
            book, known=known, aliases=aliases, titles=titles
        )
    toc_parts = []
    current_part = None
    open_list = False
    for entry in resolved_entries:
        part = entry["part"]
        if part != current_part:
            if open_list:
                toc_parts.append("</ol>")
                open_list = False
            if part:
                toc_parts.append(
                    '<div class="kd-book-part">' + kd_escape_html(part) + "</div>"
                )
            toc_parts.append('<ol class="kd-book-toc">')
            open_list = True
            current_part = part
        target = entry["slug"]
        heading = entry["heading"]
        display = entry["display"]
        gloss = entry["gloss"]
        anchor = ("#" + kd_anchor_slug(heading)) if heading else ""
        link = (
            '<a class="kd-link" href="../docs/'
            + kd_escape_html(target + ".html" + anchor)
            + '">'
            + kd_escape_html(display)
            + "</a>"
        )
        gloss_html = (
            ' <span class="kd-book-gloss">— ' + kd_escape_html(gloss) + "</span>"
            if gloss
            else ""
        )
        toc_parts.append("<li>" + link + gloss_html + "</li>")
    if open_list:
        toc_parts.append("</ol>")
    summary_html = (
        '<p class="kd-book-summary">' + kd_escape_html(book.get("summary") or "") + "</p>"
        if book.get("summary")
        else ""
    )
    content = (
        f'<article class="kd-book" data-book-id="{kd_escape_html(book_id)}">'
        f'<header><h1>{kd_escape_html(book["title"])}</h1>'
        '<div class="kd-doc-meta">'
        f'<span class="kd-category">{kd_escape_html(shown_category)}</span>'
        "</div></header>"
        + summary_html
        + f'<div class="kd-book-intro">{intro_html}</div>'
        '<nav class="kd-book-nav"><h2>阅读目录</h2>'
        + "".join(toc_parts)
        + "</nav></article>"
    )
    return _kd_site_page(
        f"{book['title']} · {shown_category} — KnowledgeDock",
        "..",
        "",
        book["category"],
        content,
    )


def _kd_site_build_shelf_js(
    conn, *, category_labels: dict, book_members: dict
) -> str:
    """紧凑拆分索引：分类表 + 分类中文映射 + 书籍树 + 紧凑位置数组
    [slug,title,cat,status,pending]。"""
    doc_rows = conn.execute(
        "SELECT slug, title, category, status, pending_captures"
        " FROM docs ORDER BY category, slug"
    ).fetchall()
    book_rows = conn.execute(
        "SELECT book_id, title, category, entries FROM books"
        " ORDER BY category, book_id"
    ).fetchall()
    categories = sorted(
        {row["category"] for row in doc_rows}
        | {row["category"] for row in book_rows}
    )
    cat_idx = {cat: index for index, cat in enumerate(categories)}
    docs_array = []
    for row in doc_rows:
        pending = int(row["pending_captures"])
        status_bit = (
            1
            if derive_effective_status(row["status"], pending) == KD_STATUS_RAW
            else 0
        )
        docs_array.append(
            [row["slug"], row["title"], cat_idx[row["category"]], status_bit, pending]
        )
    books_array = []
    for row in book_rows:
        books_array.append(
            [
                row["book_id"],
                row["title"],
                cat_idx[row["category"]],
                list(book_members.get(row["book_id"], [])),
            ]
        )
    payload = {
        "v": 1,
        "categories": categories,
        "category_labels": {
            cat: kd_category_label(category_labels, cat) for cat in categories
        },
        "books": books_array,
        "docs": docs_array,
    }
    return "window.KD_SHELF = " + _kd_json_for_js(payload) + ";\n"


def _kd_site_build_search_shard_js(conn, category: str) -> str:
    rows = conn.execute(
        "SELECT slug, title, tags, summary FROM docs WHERE category = ?"
        " ORDER BY slug",
        (category,),
    ).fetchall()
    items = []
    for row in rows:
        try:
            tags = json.loads(row["tags"])
        except (TypeError, ValueError):
            tags = []
        items.append(
            {
                "slug": row["slug"],
                "title": row["title"],
                "tags": tags if isinstance(tags, list) else [],
                "summary": row["summary"],
            }
        )
    return (
        "window.KD_SEARCH_SHARDS = window.KD_SEARCH_SHARDS || Object.create(null);\n"
        f"window.KD_SEARCH_SHARDS[{json.dumps(category)}] = "
        + _kd_json_for_js(items)
        + ";\n"
    )


_KD_SITE_INDEX_CONTENT = (
    '<section class="kd-home">'
    "<h1>KnowledgeDock</h1>"
    "<p>从左侧书架选择文档，或在搜索框输入关键词检索当前分类（按分类分片懒加载）。</p>"
    "<p>本页面为纯离线静态站点，可由 <code>knowledgedock index</code> / <code>knowledgedock open</code> 增量刷新。</p>"
    "</section>"
)


# ---- 增量站点刷新主流程（调用方持排他 FileLock） ----


def _kd_refresh_site_locked(store: KdStore, rebuild: bool = False) -> dict:
    """按脏集增量刷新 `.kd/site/`（调用方已持排他 FileLock；`rebuild` 冷重建）。"""
    site_dir = store.site_dir
    conn = _kd_open_index_write(store)
    summary = {
        "mode": "incremental",
        "docs_rendered": 0,
        "docs_removed": 0,
        "books_rendered": 0,
        "books_removed": 0,
        "dirty_docs": [],
        "dirty_books": [],
        "dirty_categories": [],
        "deleted_docs": [],
        "deleted_books": [],
        "search_shards": [],
        "media_mirrored": 0,
        "media_removed": 0,
        "shelf_bytes": 0,
    }
    try:
        conn.execute("BEGIN IMMEDIATE")
        site_schema_ok = (
            _kd_site_meta_get(conn, "site_schema", "")
            == str(KD_SITE_SCHEMA_VERSION)
        )
        full = bool(
            rebuild
            or not site_schema_ok
            or not site_dir.is_dir()
            or not (site_dir / "index.html").is_file()
            or not (site_dir / "assets" / "shelf.js").is_file()
        )
        if full:
            _kd_site_drop_tables(conn)
        _kd_site_ensure_schema(conn)
        if full:
            _kd_site_reset(conn, site_dir)
            summary["mode"] = "rebuild"
        current = _kd_site_load_current_docs(conn)
        books = _kd_site_load_current_books(conn)
        prev = {} if full else _kd_site_load_prev_docs(conn)
        prev_books = {} if full else _kd_site_load_prev_books(conn)

        category_labels, _category_invalid = kd_load_category_labels(store)

        def label_for(category):
            return kd_category_label(category_labels, category)

        captures_by_slug = _kd_site_load_captures(conn)
        captures_sig = {
            slug: _kd_site_captures_sig(rows)
            for slug, rows in captures_by_slug.items()
        }

        titles = {slug: row["title"] for slug, row in current.items()}
        known = set(current)
        aliases = {}
        for slug in sorted(current):
            for alias in current[slug]["legacy"]:
                if alias not in known and alias not in aliases:
                    aliases[alias] = slug

        resolved_books = {}
        book_members = {}
        for book_id in sorted(books):
            resolved = _kd_site_resolve_book_entries(
                books[book_id], known=known, aliases=aliases, titles=titles
            )
            resolved_books[book_id] = resolved
            book_members[book_id] = [entry["slug"] for entry in resolved]
        book_pagers = _kd_site_book_pagers(books, resolved_books)

        if full:
            created = set(current)
            deleted = set()
            changed = set()
            created_books = set(books)
            deleted_books = set()
            changed_books = set()
        else:
            created = set(current) - set(prev)
            deleted = set(prev) - set(current)
            changed = set()
            for slug, cur in current.items():
                old = prev.get(slug)
                if old is None:
                    continue
                if (
                    cur["sha"] != old["source_sha"]
                    or cur["k_uid"] != old["k_uid"]
                    or cur["category"] != old["category"]
                    or cur["title"] != old["title"]
                    or cur["status_bit"] != old["status_bit"]
                    or cur["pending"] != old["pending"]
                    or cur["legacy"] != old["legacy"]
                ):
                    changed.add(slug)
            created_books = set(books) - set(prev_books)
            deleted_books = set(prev_books) - set(books)
            changed_books = {
                book_id
                for book_id, cur in books.items()
                if book_id in prev_books
                and (
                    cur["sha"] != prev_books[book_id]["source_sha"]
                    or cur["category"] != prev_books[book_id]["category"]
                )
            }

        # 状态差分：标题变更 / captures_sig 变更 / 分类中文名变更
        title_changed = {
            slug
            for slug in changed
            if slug in prev and prev[slug]["title"] != current[slug]["title"]
        }
        captures_changed = {
            slug
            for slug in current
            if slug in prev
            and captures_sig.get(slug, "") != prev[slug]["captures_sig"]
        }
        label_changed_docs = {
            slug
            for slug in current
            if slug in prev
            and label_for(current[slug]["category"]) != prev[slug]["category_label"]
        }
        label_changed_books = {
            book_id
            for book_id in books
            if book_id in prev_books
            and label_for(books[book_id]["category"])
            != prev_books[book_id]["category_label"]
        }

        # 解析变化/新建文档（提取外链与资产引用）；解析失败的文件暂缓到下轮
        parsed = {}
        new_links = {}
        new_assets = {}
        unparsed = set()
        for slug in sorted(changed | created):
            path = store.docs_dir / f"{slug}.md"
            try:
                raw = path.read_bytes()
                doc = parse_doc_text(raw.decode("utf-8"), slug=slug)
            except (
                KdYamlError,
                KdInvalidInputError,
                UnicodeDecodeError,
                OSError,
            ):
                unparsed.add(slug)
                continue
            parsed[slug] = doc
            new_links[slug] = sorted(set(_kd_extract_wikilinks(doc.body)))
            new_assets[slug] = _kd_extract_asset_refs(doc.body)
        changed -= unparsed
        created -= unparsed

        # 重命名检测（k_uid 匹配的 deleted→created 对）
        deleted_by_uid = {
            prev[slug]["k_uid"]: slug
            for slug in deleted
            if slug in prev and prev[slug]["k_uid"]
        }
        renamed_pairs = {}
        for slug in sorted(created):
            uid = current[slug]["k_uid"]
            if uid and uid in deleted_by_uid:
                renamed_pairs[deleted_by_uid[uid]] = slug

        # 入链/别名解析键
        inbound_keys = set(created) | set(deleted) | set(renamed_pairs.values())
        for slug in created | changed:
            inbound_keys.update(current[slug]["legacy"])
        for slug in deleted | changed:
            if slug in prev:
                inbound_keys.update(prev[slug]["legacy"])

        # backlink_delta：变化/新建/删除文档的外链增减 + 标题变化影响的入链目标页
        backlink_delta = set()
        for slug in changed | created:
            old_links = set(_kd_site_doc_detail(conn, slug)[0]) if slug in prev else set()
            new_targets = set(new_links.get(slug, ()))
            backlink_delta.update(old_links ^ new_targets)
            if (
                slug in changed
                and slug in prev
                and prev[slug]["title"] != current[slug]["title"]
            ):
                backlink_delta.update(new_targets)
        for slug in sorted(deleted):
            backlink_delta.update(_kd_site_doc_detail(conn, slug)[0])

        inbound_linkers = set()
        if inbound_keys:
            keys = sorted(inbound_keys)
            for offset in range(0, len(keys), 400):
                chunk = keys[offset:offset + 400]
                placeholders = ",".join("?" * len(chunk))
                for row in conn.execute(
                    "SELECT DISTINCT source FROM site_edges"
                    f" WHERE target IN ({placeholders})",
                    chunk,
                ):
                    inbound_linkers.add(row[0])

        # 书籍脏集：自身变化 + 引用了 新建/删除/重命名/标题或分类/别名解析变化 的键
        # （书籍 intro/条目按原始写入文本保存；新建/删除/别名增删都改变 `[[alias]]`
        # 的解析态，因此解析键必须同时包含当前与先前的 legacy 别名，而非仅规范 slug）
        changed_for_books = set()
        for slug in created:
            changed_for_books.add(slug)
            changed_for_books.update(current[slug]["legacy"])
        for slug in deleted:
            changed_for_books.add(slug)
            if slug in prev:
                changed_for_books.update(prev[slug]["legacy"])
        for slug in changed:
            cur = current[slug]
            old = prev.get(slug)
            if old is None:
                changed_for_books.add(slug)
                changed_for_books.update(cur["legacy"])
                continue
            if (
                old["title"] != cur["title"]
                or old["category"] != cur["category"]
                or old["legacy"] != cur["legacy"]
            ):
                changed_for_books.add(slug)
                changed_for_books.update(cur["legacy"])
                changed_for_books.update(old["legacy"])

        # 书籍成员状态差分：`old_members != new_members` / 书新建删除 / source_sha
        # （标题、display、序号、Part、intro 等任何书文件改写）或分类变更 → 一律
        # 标脏 `old_members ∪ new_members`（保守超集，0 过期导航/`i / N`）。
        member_dirty_docs = set()
        book_dirty_by_members = set()
        for book_id in sorted(set(books) | set(prev_books)):
            old_members = list(
                (prev_books.get(book_id) or {}).get("members") or []
            )
            new_members = book_members.get(book_id, [])
            if (
                book_id in created_books
                or book_id in deleted_books
                or book_id in changed_books
                or old_members != new_members
            ):
                member_dirty_docs.update(old_members)
                member_dirty_docs.update(new_members)
                if book_id in books:
                    book_dirty_by_members.add(book_id)

        # 仅文档标题变更：标脏该章在所属各书中的直接前/后邻章（每书 <= 2）+ 书页
        neighbor_dirty_docs = set()
        dirty_books = (
            set(created_books)
            | set(changed_books)
            | set(label_changed_books)
            | book_dirty_by_members
        )
        for slug in sorted(title_changed):
            for ctx in book_pagers.get(slug, ()):
                dirty_books.add(ctx["book_id"])
                prev_entry = ctx.get("prev")
                if prev_entry is not None:
                    neighbor_dirty_docs.add(prev_entry["slug"])
                next_entry = ctx.get("next")
                if next_entry is not None:
                    neighbor_dirty_docs.add(next_entry["slug"])
        for book_id in sorted(books):
            if book_id in dirty_books:
                continue
            if _kd_site_book_refs(books[book_id]) & changed_for_books:
                dirty_books.add(book_id)

        dirty_docs = (
            changed
            | created
            | backlink_delta
            | inbound_linkers
            | member_dirty_docs
            | neighbor_dirty_docs
            | captures_changed
            | label_changed_docs
        ) & (set(current) - unparsed)

        # 分类搜索分片脏集（仅搜索元数据可能变化者）
        dirty_categories = set()
        for slug in changed | created:
            dirty_categories.add(current[slug]["category"])
        for slug in changed:
            if slug in prev:
                dirty_categories.add(prev[slug]["category"])
        for slug in deleted:
            if slug in prev:
                dirty_categories.add(prev[slug]["category"])
        if full:
            dirty_categories = {row["category"] for row in current.values()} | {
                row["category"] for row in books.values()
            }

        # 更新出边表（变化/新建/删除文档；文档边仅 kind='doc' 作用域）
        for slug in sorted(deleted):
            conn.execute("DELETE FROM site_edges WHERE source = ?", (slug,))
        for slug in sorted(changed | created):
            old_links = set(_kd_site_doc_detail(conn, slug)[0]) if slug in prev else set()
            new_targets = set(new_links.get(slug, ()))
            if slug in created or old_links != new_targets:
                conn.execute(
                    "DELETE FROM site_edges WHERE source = ? AND kind = ?",
                    (slug, _KD_SITE_EDGE_KIND_DOC),
                )
                for target in sorted(new_targets):
                    conn.execute(
                        "INSERT OR IGNORE INTO site_edges (target, source, kind)"
                        " VALUES (?, ?, ?)",
                        (target, slug, _KD_SITE_EDGE_KIND_DOC),
                    )

        # 捕获预览边（kind='capture'）：captures_sig 变化 / 新建文档 / 全量重建时
        # 从 SQLite captures 表按目录 slug 重算并替换，与正式 doc 边严格隔离。
        capture_edge_sources = set(created) | set(captures_changed)
        if full:
            capture_edge_sources |= set(current)
        for slug in sorted(capture_edge_sources & set(current)):
            if not full:
                conn.execute(
                    "DELETE FROM site_edges WHERE source = ? AND kind = ?",
                    (slug, _KD_SITE_EDGE_KIND_CAPTURE),
                )
            capture_targets = []
            seen_capture_targets = set()
            for row in captures_by_slug.get(slug, ()):
                for key in ("core", "examples", "confusion"):
                    for target in _kd_extract_wikilinks(row.get(key) or ""):
                        if target not in seen_capture_targets:
                            seen_capture_targets.add(target)
                            capture_targets.append(target)
            for target in capture_targets:
                conn.execute(
                    "INSERT OR IGNORE INTO site_edges (target, source, kind)"
                    " VALUES (?, ?, ?)",
                    (target, slug, _KD_SITE_EDGE_KIND_CAPTURE),
                )

        def backlinks_for(slug: str) -> list:
            targets = [slug, *[
                alias
                for alias in current[slug]["legacy"]
                if alias not in known
            ]]
            placeholders = ",".join("?" * len(targets))
            rows = conn.execute(
                "SELECT DISTINCT source FROM site_edges"
                f" WHERE kind = ? AND target IN ({placeholders})"
                " ORDER BY source",
                (_KD_SITE_EDGE_KIND_DOC, *targets),
            ).fetchall()
            return [
                row["source"]
                for row in rows
                if row["source"] in current and row["source"] != slug
            ]

        removed_assets = []  # [(asset_relpath, from_deleted_doc)]
        media_mirrored = 0
        media_removed = 0

        # 渲染脏文档页 + 更新站点状态
        rendered_docs = 0
        for slug in sorted(dirty_docs):
            doc = parsed.get(slug)
            if doc is None:
                path = store.docs_dir / f"{slug}.md"
                try:
                    raw = path.read_bytes()
                    doc = parse_doc_text(raw.decode("utf-8"), slug=slug)
                except (
                    KdYamlError,
                    KdInvalidInputError,
                    UnicodeDecodeError,
                    OSError,
                ):
                    dirty_docs.discard(slug)
                    continue
                parsed[slug] = doc
            page = _kd_site_render_doc_page(
                doc,
                pending=current[slug]["pending"],
                backlinks=backlinks_for(slug),
                titles=titles,
                known=known,
                aliases=aliases,
                category_label=label_for(current[slug]["category"]),
                pagers=book_pagers.get(slug, ()),
                captures=captures_by_slug.get(slug, ()),
                include_captures=True,
            )
            _kd_site_write_text(
                site_dir / "docs" / f"{slug}.html", page, force=True
            )
            rendered_docs += 1

            if slug in new_links:
                links_list = new_links[slug]
                assets_list = new_assets[slug]
            else:
                links_list, assets_list = _kd_site_doc_detail(conn, slug)
            old_assets = _kd_site_doc_detail(conn, slug)[1] if slug in prev else []
            conn.execute(
                "INSERT OR REPLACE INTO site_docs ("
                "slug, k_uid, source_sha, category, category_label, title,"
                " status_bit, pending, legacy, links, assets, captures_sig"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    slug,
                    current[slug]["k_uid"],
                    current[slug]["sha"],
                    current[slug]["category"],
                    label_for(current[slug]["category"]),
                    current[slug]["title"],
                    current[slug]["status_bit"],
                    current[slug]["pending"],
                    json.dumps(current[slug]["legacy"], ensure_ascii=False),
                    json.dumps(links_list, ensure_ascii=False),
                    json.dumps(assets_list, ensure_ascii=False),
                    captures_sig.get(slug, ""),
                ),
            )
            if slug in changed or slug in created:
                owner = _kd_site_owner_doc(slug)
                conn.execute(
                    "DELETE FROM site_asset_refs WHERE owner = ?", (owner,)
                )
                for asset in assets_list:
                    conn.execute(
                        "INSERT OR IGNORE INTO site_asset_refs (asset, owner)"
                        " VALUES (?, ?)",
                        (asset, owner),
                    )
                    if _kd_mirror_asset(store, site_dir, asset):
                        media_mirrored += 1
                for asset in set(old_assets) - set(assets_list):
                    removed_assets.append((asset, False))
            else:
                for asset in assets_list:
                    if _kd_mirror_asset(store, site_dir, asset):
                        media_mirrored += 1

        # 待整理素材内资产引用（owner='capture:<slug>'，复用镜像/refcount 清理）
        capture_asset_sources = (set(created) | set(captures_changed)) & (
            set(current) - unparsed
        )
        for slug in sorted(capture_asset_sources):
            owner = _kd_site_owner_capture(slug)
            old_capture_assets = _kd_site_owner_assets(conn, owner)
            capture_assets = set()
            for row in captures_by_slug.get(slug, ()):
                for key in ("core", "examples", "confusion"):
                    capture_assets.update(
                        kd_extract_asset_refs(row.get(key) or "")
                    )
            capture_assets_sorted = sorted(capture_assets)
            conn.execute(
                "DELETE FROM site_asset_refs WHERE owner = ?", (owner,)
            )
            for asset in capture_assets_sorted:
                conn.execute(
                    "INSERT OR IGNORE INTO site_asset_refs (asset, owner)"
                    " VALUES (?, ?)",
                    (asset, owner),
                )
                if _kd_mirror_asset(store, site_dir, asset):
                    media_mirrored += 1
            for asset in set(old_capture_assets) - set(capture_assets_sorted):
                removed_assets.append((asset, False))

        # 删除文档的页面/状态/边/资产引用（含残留 captures 目录的 capture 持有者）
        for slug in sorted(deleted):
            try:
                (site_dir / "docs" / f"{slug}.html").unlink()
            except OSError:
                pass
            _links, old_assets = _kd_site_doc_detail(conn, slug)
            conn.execute("DELETE FROM site_docs WHERE slug = ?", (slug,))
            conn.execute(
                "DELETE FROM site_asset_refs WHERE owner = ?",
                (_kd_site_owner_doc(slug),),
            )
            for asset in old_assets:
                removed_assets.append((asset, True))
            capture_owner = _kd_site_owner_capture(slug)
            old_capture_assets = _kd_site_owner_assets(conn, capture_owner)
            conn.execute(
                "DELETE FROM site_asset_refs WHERE owner = ?", (capture_owner,)
            )
            for asset in old_capture_assets:
                removed_assets.append((asset, False))

        # 渲染脏书籍页 + 书籍 intro 资产引用（owner 独立于同名 doc slug）
        rendered_books = 0
        for book_id in sorted(dirty_books):
            book = books.get(book_id)
            if book is None:
                continue
            page = _kd_site_render_book_page(
                book_id,
                book,
                titles=titles,
                known=known,
                aliases=aliases,
                category_label=label_for(book["category"]),
                resolved_entries=resolved_books.get(book_id, ()),
            )
            _kd_site_write_text(
                site_dir / "books" / f"{book_id}.html", page, force=True
            )
            conn.execute(
                "INSERT OR REPLACE INTO site_books ("
                "book_id, source_sha, category, category_label, members"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    book_id,
                    book["sha"],
                    book["category"],
                    label_for(book["category"]),
                    json.dumps(
                        book_members.get(book_id, []), ensure_ascii=False
                    ),
                ),
            )
            owner = _kd_site_owner_book(book_id)
            old_book_assets = _kd_site_owner_assets(conn, owner)
            book_assets = kd_extract_asset_refs(book.get("intro") or "")
            conn.execute("DELETE FROM site_asset_refs WHERE owner = ?", (owner,))
            for asset in book_assets:
                conn.execute(
                    "INSERT OR IGNORE INTO site_asset_refs (asset, owner)"
                    " VALUES (?, ?)",
                    (asset, owner),
                )
                if _kd_mirror_asset(store, site_dir, asset):
                    media_mirrored += 1
            for asset in set(old_book_assets) - set(book_assets):
                removed_assets.append((asset, False))
            rendered_books += 1
        for book_id in sorted(deleted_books):
            try:
                (site_dir / "books" / f"{book_id}.html").unlink()
            except OSError:
                pass
            owner = _kd_site_owner_book(book_id)
            for asset in _kd_site_owner_assets(conn, owner):
                removed_assets.append((asset, False))
            conn.execute("DELETE FROM site_asset_refs WHERE owner = ?", (owner,))
            conn.execute("DELETE FROM site_books WHERE book_id = ?", (book_id,))

        # 资产镜像清理（消费 M6 生存者集合结果：deleted 文档残留于 store 的 left_assets 保留镜像）
        seen_removed = set()
        for asset, from_deleted in removed_assets:
            if (asset, from_deleted) in seen_removed:
                continue
            seen_removed.add((asset, from_deleted))
            count = conn.execute(
                "SELECT COUNT(*) FROM site_asset_refs WHERE asset = ?", (asset,)
            ).fetchone()[0]
            if from_deleted:
                if (store.root / asset).is_file():
                    continue
            elif count > 0:
                continue
            if _kd_remove_mirror(site_dir, asset):
                media_removed += 1
        if removed_assets:
            _kd_prune_empty_site_dirs(site_dir / "assets" / "media")

        # F3：资产-only 外部编辑（Markdown 所有者未变）按 (mtime_ns, size) 复核
        # 全部被引用资产并重镜像；不触碰任何 HTML。
        recheck_mirrored, recheck_removed = _kd_recheck_referenced_assets(
            store, site_dir, conn
        )
        media_mirrored += recheck_mirrored
        media_removed += recheck_removed

        # shelf.js（每次刷新重写）+ 受影响分类搜索分片
        shelf_js = _kd_site_build_shelf_js(
            conn,
            category_labels=category_labels,
            book_members=book_members,
        )
        _kd_site_write_text(
            site_dir / "assets" / "shelf.js", shelf_js, force=True
        )
        summary["shelf_bytes"] = len(shelf_js.encode("utf-8"))
        search_shards = []
        for category in sorted(dirty_categories):
            if not KD_CATEGORY_RE.fullmatch(category):
                continue
            shard_js = _kd_site_build_search_shard_js(conn, category)
            _kd_site_write_text(
                site_dir / "assets" / f"search-{category}.js",
                shard_js,
                force=True,
            )
            search_shards.append(category)

        # 静态资产与首页（仅在缺失/内容变化/冷重建时落盘）
        _kd_site_write_text(
            site_dir / "assets" / "style.css", _KD_SITE_CSS, force=False
        )
        _kd_site_write_text(
            site_dir / "assets" / "app.js", _KD_SITE_APP_JS, force=False
        )
        index_html = _kd_site_page(
            "书架 — KnowledgeDock", ".", "", "", _KD_SITE_INDEX_CONTENT
        )
        _kd_site_write_text(site_dir / "index.html", index_html, force=False)
        conn.execute(
            "INSERT OR REPLACE INTO site_meta (key, value) VALUES (?, ?)",
            ("site_schema", str(KD_SITE_SCHEMA_VERSION)),
        )
        conn.execute("COMMIT")

        summary.update(
            {
                "docs_rendered": rendered_docs,
                "docs_removed": len(deleted),
                "books_rendered": rendered_books,
                "books_removed": len(deleted_books),
                "dirty_docs": sorted(dirty_docs),
                "dirty_books": sorted(dirty_books),
                "dirty_categories": search_shards,
                "deleted_docs": sorted(deleted),
                "deleted_books": sorted(deleted_books),
                "search_shards": search_shards,
                "media_mirrored": media_mirrored,
                "media_removed": media_removed,
            }
        )
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return summary


def _kd_site_public_summary(summary: dict) -> dict:
    return {
        key: summary.get(key)
        for key in (
            "mode",
            "docs_rendered",
            "docs_removed",
            "books_rendered",
            "books_removed",
            "search_shards",
            "shelf_bytes",
            "media_mirrored",
            "media_removed",
        )
    }


def kd_refresh_site(store: KdStore, rebuild: bool = False) -> dict:
    """library 入口：持排他 FileLock 增量刷新站点并返回摘要（失败向上抛）。"""
    lock = FileLock(store.lock_path).exclusive()
    try:
        return _kd_refresh_site_locked(store, rebuild=rebuild)
    finally:
        lock.release()


# ---- `knowledgedock open [slug]`：先增量 flush 索引/站点，再用默认浏览器打开 file:// ----


def cmd_open(args):
    """`knowledgedock open [slug] [--store-dir <dir>] [--json]`。"""
    store = _kd_resolve_cli_store(args)
    slug = getattr(args, "slug", None)
    if slug is not None:
        slug = validate_slug(slug)
        if not (store.docs_dir / f"{slug}.md").is_file():
            raise KdNotFoundError(f"文档不存在: {slug}")
    warning = None
    site_summary = None
    lock = FileLock(store.lock_path).exclusive()
    try:
        _kd_mark_dirty(store)
        try:
            _kd_sync_locked(store, rebuild=False)
            site_summary = _kd_refresh_site_locked(store, rebuild=False)
            _kd_clear_dirty(store)
        except Exception as exc:  # 派生刷新 fail-soft：保留 .dirty 并照常打开旧页面
            _kd_mark_dirty(store)
            warning = f"derived_sync_warning: {type(exc).__name__}: {exc}"
    finally:
        lock.release()
    target = (
        store.site_dir / "docs" / f"{slug}.html"
        if slug
        else store.site_dir / "index.html"
    )
    if not target.is_file():
        raise KdError(f"站点页面不存在（派生刷新可能失败）: {target}")
    url = target.resolve().as_uri()
    try:
        opened = bool(webbrowser.open(url))
    except Exception:
        opened = False
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "path": str(target.resolve()),
        "url": url,
        "opened": opened,
        "dirty_cleared": warning is None,
    }
    if slug is not None:
        payload["slug"] = slug
    if site_summary is not None:
        payload["site"] = _kd_site_public_summary(site_summary)
    if warning:
        payload["derived_sync_warning"] = warning
    return payload, KD_EXIT_OK
