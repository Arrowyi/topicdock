# ===================== knowledgedock L3: 派生 SQLite FTS5 索引与读同步策略（D3/D5/C2） =====================

import sqlite3  # 标准库；共享 00_prolog 已在产物顶部引入 from __future__

# `.kd/.dirty` 语义钉死：
# - 存在 = 派生状态（本站点的 SQLite 索引，以及后续 HTML site）可能已过期；
# - 外部编辑（docs/books/captures 或 capture 目录）被读同步或 `knowledgedock index` 检出时写入；
# - 只有 `knowledgedock index` 成功完成同步后才清除（unlink），同步失败则保留；
# - init 创建的空 `.dirty` 占位在首次成功 `knowledgedock index` 时随清除而消失，且 DB 未建
#   本身也会触发一次完整同步（空占位文件不破坏判定）。
KD_DIRTY_MARKER_TEXT = "derived-index-stale\n"

KD_INDEX_SCHEMA_VERSION = 1
KD_INDEX_META_KIND = "knowledgedock-index"
KD_INDEX_FTS_TABLE = "kd_fts"
KD_INDEX_TABLE_NAMES = (
    "meta",
    "docs",
    "books",
    "captures",
    "invalid_sources",
    KD_INDEX_FTS_TABLE,
)

# FTS5 索引契约（QS6/AC13）：
# - `title + tags + summary` 类元数据字段同时索引 CJK 单字（一元）与共享分词
#   产物（ASCII 词 + CJK 二元组 / len<=2 整词）；
# - 所有字段（含 body / 书籍目录 / capture 三小节）索引共享 `tokenize_terms()`
#   产物（ASCII 词 + CJK 二元组 / len<=2 整词）；
# - 查询侧统一用共享 `tokenize()` 生成词元集，逐词 `_fts_quote()` 后走 FTS5 MATCH，
#   1 字/多字 CJK 与混合查询均 0 次 LIKE 全表体扫描。
# `category` 作为 UNINDEXED 列存入同一条 FTS 行，用于 `--category` 纯 SQL 过滤。
_KD_INDEX_DDL = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE docs (
        slug TEXT PRIMARY KEY,
        k_uid TEXT NOT NULL,
        title TEXT NOT NULL,
        category TEXT NOT NULL,
        tags TEXT NOT NULL,
        summary TEXT NOT NULL,
        valid_for TEXT NOT NULL,
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        legacy_slugs TEXT NOT NULL,
        pending_captures INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE books (
        book_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        category TEXT NOT NULL,
        summary TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        entries TEXT NOT NULL,
        intro TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE captures (
        slug TEXT NOT NULL,
        capture_id TEXT NOT NULL,
        captured_at TEXT NOT NULL,
        target_slug TEXT NOT NULL,
        target_k_uid TEXT NOT NULL,
        source_hint TEXT NOT NULL,
        core TEXT NOT NULL,
        examples TEXT NOT NULL,
        confusion TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        PRIMARY KEY (slug, capture_id)
    )""",
    """CREATE TABLE invalid_sources (
        kind TEXT NOT NULL,
        key TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        PRIMARY KEY (kind, key)
    )""",
    """CREATE VIRTUAL TABLE kd_fts USING fts5(
        kind UNINDEXED,
        ref UNINDEXED,
        category UNINDEXED,
        text
    )""",
)


# ---- 索引连接与 schema 健康判定 ----


def _kd_index_ready(conn) -> bool:
    """派生表齐全且 meta schema_version/kind 与当前契约一致 ⇔ 可直接增量/读取。"""
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not set(KD_INDEX_TABLE_NAMES).issubset(names):
            return False
        schema = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        kind = conn.execute("SELECT value FROM meta WHERE key = 'kind'").fetchone()
    except sqlite3.DatabaseError:
        return False
    if schema is None or kind is None:
        return False
    return (
        str(schema[0]) == str(KD_INDEX_SCHEMA_VERSION)
        and str(kind[0]) == KD_INDEX_META_KIND
    )


def _kd_meta_get(conn, key: str, default=None):
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.DatabaseError:
        return default
    return row[0] if row is not None else default


def _kd_open_index_write(store: KdStore):
    """打开可写派生 DB（WAL 提升读写并发）；损坏/非数据库文件重置后重建。"""
    store.state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(store.db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.DatabaseError:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(store.db_path) + suffix).unlink()
            except OSError:
                pass
        conn = sqlite3.connect(str(store.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _kd_open_index_read(store: KdStore):
    """非阻塞只读打开派生 DB（短 busy timeout，只读快照）；不可用返回 None。

    连接以 autocommit 模式打开后立即 `BEGIN` 开启一个显式只读事务：schema 检查、
    FTS 召回/排序、卡片主表加载、shelf 行与 book neighbors 都读取同一个 WAL
    快照（首次读取时钉死），调用方保持连接存活直至既有 `close()` 路径，避免
    SELECT 跨提交混用新旧快照。连接不持有也不等待任何 FileLock。
    """
    db_path = store.db_path
    conn = None
    try:
        if not db_path.is_file() or db_path.stat().st_size == 0:
            return None
        conn = sqlite3.connect(
            db_path.as_uri() + "?mode=ro",
            uri=True,
            timeout=0.05,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
    except (OSError, sqlite3.Error):
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return None
    try:
        if not _kd_index_ready(conn):
            conn.close()
            return None
    except sqlite3.Error:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return None
    return conn


def _kd_drop_index_tables(conn) -> None:
    for name in (
        KD_INDEX_FTS_TABLE,
        "docs",
        "books",
        "captures",
        "invalid_sources",
        "meta",
    ):
        conn.execute(f"DROP TABLE IF EXISTS {name}")


def _kd_create_index_schema(conn) -> None:
    for statement in _KD_INDEX_DDL:
        conn.execute(statement)


# ---- 文件系统快照（仅 stat，不读正文；漂移检测与增量同步共用） ----


def _kd_scan_doc_stats(store: KdStore) -> dict:
    """docs/<slug>.md（合法 slug 文件名）→ (mtime_ns, size)。"""
    stats = {}
    if not store.docs_dir.is_dir():
        return stats
    try:
        with os.scandir(store.docs_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".md"):
                    continue
                slug = name[:-3]
                if not KD_SLUG_RE.fullmatch(slug):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    info = entry.stat()
                except OSError:
                    continue
                stats[slug] = (info.st_mtime_ns, info.st_size)
    except OSError:
        return stats
    return stats


def _kd_scan_book_stats(store: KdStore) -> dict:
    """books/<book-id>.md（合法 slug 文件名）→ (mtime_ns, size)。"""
    stats = {}
    if not store.books_dir.is_dir():
        return stats
    try:
        with os.scandir(store.books_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".md"):
                    continue
                book_id = name[:-3]
                if not KD_SLUG_RE.fullmatch(book_id):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    info = entry.stat()
                except OSError:
                    continue
                stats[book_id] = (info.st_mtime_ns, info.st_size)
    except OSError:
        return stats
    return stats


def _kd_scan_capture_snapshot(store: KdStore):
    """captures/ 快照：((slug, capture_id)->(mtime_ns,size), 目录名列表, 每 slug 的 .md 计数)。

    计数口径与 `count_pending_captures()` 一致（该 slug 目录下所有 `*.md`，
    不论 stem 是否合法），用于检出 capture 目录变化引发的 pending/状态翻转。
    """
    captures = {}
    dir_names = []
    pending = {}
    if not store.captures_dir.is_dir():
        return captures, dir_names, pending
    try:
        with os.scandir(store.captures_dir) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                slug = entry.name
                dir_names.append(slug)
                slug_valid = bool(KD_SLUG_RE.fullmatch(slug))
                try:
                    with os.scandir(entry.path) as files:
                        for item in files:
                            name = item.name
                            if not name.endswith(".md"):
                                continue
                            try:
                                if not item.is_file():
                                    continue
                            except OSError:
                                continue
                            if slug_valid:
                                pending[slug] = pending.get(slug, 0) + 1
                            if not slug_valid:
                                continue
                            stem = name[:-3]
                            if not KD_CAPTURE_STEM_RE.fullmatch(stem):
                                continue
                            try:
                                info = item.stat()
                            except OSError:
                                continue
                            captures[(slug, stem)] = (
                                info.st_mtime_ns,
                                info.st_size,
                            )
                except OSError:
                    continue
    except OSError:
        pass
    dir_names.sort()
    return captures, dir_names, pending


def _kd_detect_drift(store: KdStore) -> bool:
    """按 (mtime_ns, size)、无效源签名与 capture 目录/pending 计数判定索引是否过期。

    `invalid_sources` 账本记录合法文件名但内容不可解析的源文件签名（keep-out of
    searchable tables），与其他候选源共同参与漂移比较，避免已跳过无效文件被永久
    误判为漂移（不读正文）。"""
    conn = _kd_open_index_read(store)
    if conn is None:
        return True
    try:
        db_docs = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT slug, mtime_ns, size FROM docs")
        }
        for row in conn.execute(
            "SELECT key, mtime_ns, size FROM invalid_sources WHERE kind = 'doc'"
        ):
            db_docs.setdefault(row[0], (row[1], row[2]))
        if db_docs != _kd_scan_doc_stats(store):
            return True
        db_books = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT book_id, mtime_ns, size FROM books")
        }
        for row in conn.execute(
            "SELECT key, mtime_ns, size FROM invalid_sources WHERE kind = 'book'"
        ):
            db_books.setdefault(row[0], (row[1], row[2]))
        if db_books != _kd_scan_book_stats(store):
            return True
        cap_stats, cap_dirs, pending_counts = _kd_scan_capture_snapshot(store)
        db_caps = {
            (row[0], row[1]): (row[2], row[3])
            for row in conn.execute(
                "SELECT slug, capture_id, mtime_ns, size FROM captures"
            )
        }
        for row in conn.execute(
            "SELECT key, mtime_ns, size FROM invalid_sources WHERE kind = 'capture'"
        ):
            slug, sep, capture_id = str(row[0]).partition("/")
            if sep:
                db_caps.setdefault((slug, capture_id), (row[1], row[2]))
        if db_caps != cap_stats:
            return True
        try:
            stored_dirs = json.loads(_kd_meta_get(conn, "capture_dirs", "[]") or "[]")
        except ValueError:
            return True
        if stored_dirs != cap_dirs:
            return True
        db_pending = {
            row[0]: int(row[1])
            for row in conn.execute("SELECT slug, pending_captures FROM docs")
        }
        for slug, pending in db_pending.items():
            if pending != pending_counts.get(slug, 0):
                return True
        return False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


# ---- FTS5 文本构造与写入 ----


_KD_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _kd_cjk_unigrams(text) -> list:
    units = []
    for run in _KD_CJK_RUN_RE.findall(str(text)):
        units.extend(run)
    return units


def _kd_fts_document_text(all_text: str, core_text: str) -> str:
    """FTS5 文档文本：全字段共享分词 + 元数据字段 CJK 一元补强。"""
    terms = tokenize_terms(all_text)
    terms.extend(_kd_cjk_unigrams(core_text))
    return " ".join(terms)


def _kd_doc_fts_text(doc: KdDoc) -> str:
    core = "\n".join([doc.title, *[str(tag) for tag in doc.tags], doc.summary])
    all_text = "\n".join([core, doc.body])
    return _kd_fts_document_text(all_text, core)


def _kd_book_entries_json(book: KdBook) -> str:
    rows = []
    for part_title, entries in book.parts:
        for ordinal, entry in enumerate(entries, 1):
            rows.append(
                {
                    "target_slug": entry.target_slug,
                    "heading": entry.heading,
                    "display": entry.display,
                    "gloss": entry.gloss,
                    "part": part_title or "",
                    "ordinal": ordinal,
                }
            )
    return json.dumps(rows, ensure_ascii=False, sort_keys=True)


def _kd_book_fts_text(book: KdBook) -> str:
    core = "\n".join([book.title, book.category, book.summary])
    chunks = [core, book.intro]
    for part_title, entries in book.parts:
        if part_title:
            chunks.append(part_title)
        for entry in entries:
            chunks.append(
                "\n".join(
                    [entry.target_slug, entry.heading, entry.display, entry.gloss]
                )
            )
    return _kd_fts_document_text("\n".join(chunks), core)


def _kd_capture_fts_text(capture: KdCapture) -> str:
    """capture 仅用共享分词（ASCII + CJK 二元组 / len<=2 整词），无 CJK 一元补强。"""
    all_text = "\n".join(
        [
            capture.source_hint,
            capture.target_slug,
            capture.captured_at,
            capture.core,
            capture.examples,
            capture.confusion,
        ]
    )
    return _kd_fts_document_text(all_text, "")


def _kd_insert_fts(conn, kind: str, ref: str, category: str, text: str) -> None:
    conn.execute(
        "INSERT INTO kd_fts (kind, ref, category, text) VALUES (?, ?, ?, ?)",
        (kind, ref, category, text),
    )


def _kd_delete_fts(conn, kind: str, ref: str) -> None:
    conn.execute("DELETE FROM kd_fts WHERE kind = ? AND ref = ?", (kind, ref))


# ---- 全量/增量同步（仅在已持排他 FileLock 时调用） ----


def _kd_sync_locked(store: KdStore, rebuild: bool = False) -> dict:
    """同步派生 SQLite + FTS5：按 (mtime_ns, size) 只更新新增/变更/删除项。

    `rebuild=True` 或 DB 缺少当前 schema 时丢弃并重建全部表；否则增量只解析
    变更文件并仅替换受影响行与 FTS 条目。整个同步在单事务内提交，读侧看到
    的始终是上一个或新的完整提交快照。

    无效源（`invalid_sources` 账本）在同一次实际同步中被重新解析校验（不跳过
    同 stat 的无效文件）：修复为合法内容即正常入索引并删除账本行；仍无效则
    重写同签名账本行。读路径仍因账本参与漂移比较而对未变无效文件 0 同步。
    """
    doc_stats = _kd_scan_doc_stats(store)
    book_stats = _kd_scan_book_stats(store)
    cap_stats, cap_dirs, pending_counts = _kd_scan_capture_snapshot(store)
    conn = _kd_open_index_write(store)
    counts = {
        "mode": "incremental",
        "docs": {"added": 0, "updated": 0, "removed": 0, "pending_updated": 0, "skipped_invalid": 0},
        "books": {"added": 0, "updated": 0, "removed": 0, "skipped_invalid": 0},
        "captures": {"added": 0, "updated": 0, "removed": 0, "skipped_invalid": 0},
    }
    try:
        conn.execute("BEGIN IMMEDIATE")
        ready = _kd_index_ready(conn)
        if rebuild or not ready:
            counts["mode"] = "rebuild"
            _kd_drop_index_tables(conn)
            _kd_create_index_schema(conn)
            db_docs = {}
            db_books = {}
            db_caps = {}
            db_invalid = {}
        else:
            db_docs = {
                row["slug"]: (row["mtime_ns"], row["size"])
                for row in conn.execute("SELECT slug, mtime_ns, size FROM docs")
            }
            db_books = {
                row["book_id"]: (row["mtime_ns"], row["size"])
                for row in conn.execute(
                    "SELECT book_id, mtime_ns, size FROM books"
                )
            }
            db_caps = {
                (row["slug"], row["capture_id"]): (
                    row["mtime_ns"],
                    row["size"],
                )
                for row in conn.execute(
                    "SELECT slug, capture_id, mtime_ns, size FROM captures"
                )
            }
            db_invalid = {
                (row["kind"], row["key"]): (row["mtime_ns"], row["size"])
                for row in conn.execute(
                    "SELECT kind, key, mtime_ns, size FROM invalid_sources"
                )
            }
        invalid_doc_map = {
            key: stat
            for (kind, key), stat in db_invalid.items()
            if kind == "doc"
        }
        invalid_book_map = {
            key: stat
            for (kind, key), stat in db_invalid.items()
            if kind == "book"
        }
        invalid_cap_map = {
            key: stat
            for (kind, key), stat in db_invalid.items()
            if kind == "capture"
        }

        changed_doc_slugs = set()
        for slug in sorted(doc_stats):
            stat_key = doc_stats[slug]
            existed = slug in db_docs
            if existed and db_docs[slug] == stat_key:
                continue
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
                counts["docs"]["skipped_invalid"] += 1
                conn.execute(
                    "INSERT OR REPLACE INTO invalid_sources"
                    " (kind, key, mtime_ns, size) VALUES ('doc', ?, ?, ?)",
                    (slug, stat_key[0], stat_key[1]),
                )
                if existed:
                    conn.execute("DELETE FROM docs WHERE slug = ?", (slug,))
                    _kd_delete_fts(conn, "doc", slug)
                    counts["docs"]["removed"] += 1
                    changed_doc_slugs.add(slug)
                continue
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'doc' AND key = ?",
                (slug,),
            )
            sha = hashlib.sha256(raw).hexdigest()
            pending = pending_counts.get(slug, 0)
            conn.execute(
                "INSERT OR REPLACE INTO docs ("
                "slug, k_uid, title, category, tags, summary, valid_for, status,"
                " updated_at, legacy_slugs, pending_captures, mtime_ns, size, sha256"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    slug,
                    doc.k_uid,
                    doc.title,
                    doc.category,
                    json.dumps(doc.tags, ensure_ascii=False),
                    doc.summary,
                    doc.valid_for,
                    doc.status,
                    doc.updated_at,
                    json.dumps(doc.legacy_slugs, ensure_ascii=False),
                    pending,
                    stat_key[0],
                    stat_key[1],
                    sha,
                ),
            )
            if existed:
                _kd_delete_fts(conn, "doc", slug)
                counts["docs"]["updated"] += 1
            else:
                counts["docs"]["added"] += 1
            _kd_insert_fts(conn, "doc", slug, doc.category, _kd_doc_fts_text(doc))
            changed_doc_slugs.add(slug)
        for slug in sorted(set(db_docs) - set(doc_stats)):
            conn.execute("DELETE FROM docs WHERE slug = ?", (slug,))
            _kd_delete_fts(conn, "doc", slug)
            counts["docs"]["removed"] += 1
            changed_doc_slugs.add(slug)
        for slug in sorted(set(invalid_doc_map) - set(doc_stats)):
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'doc' AND key = ?",
                (slug,),
            )

        current_pending = {
            row[0]: int(row[1])
            for row in conn.execute("SELECT slug, pending_captures FROM docs")
        }
        for slug in sorted(current_pending):
            if slug in changed_doc_slugs:
                continue
            new_pending = pending_counts.get(slug, 0)
            if current_pending[slug] != new_pending:
                conn.execute(
                    "UPDATE docs SET pending_captures = ? WHERE slug = ?",
                    (new_pending, slug),
                )
                counts["docs"]["pending_updated"] += 1

        for book_id in sorted(book_stats):
            stat_key = book_stats[book_id]
            existed = book_id in db_books
            if existed and db_books[book_id] == stat_key:
                continue
            path = store.books_dir / f"{book_id}.md"
            try:
                raw = path.read_bytes()
                book = parse_book_text(raw.decode("utf-8"), book_id=book_id)
            except (
                KdYamlError,
                KdInvalidInputError,
                UnicodeDecodeError,
                OSError,
            ):
                counts["books"]["skipped_invalid"] += 1
                conn.execute(
                    "INSERT OR REPLACE INTO invalid_sources"
                    " (kind, key, mtime_ns, size) VALUES ('book', ?, ?, ?)",
                    (book_id, stat_key[0], stat_key[1]),
                )
                if existed:
                    conn.execute("DELETE FROM books WHERE book_id = ?", (book_id,))
                    _kd_delete_fts(conn, "book", book_id)
                    counts["books"]["removed"] += 1
                continue
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'book' AND key = ?",
                (book_id,),
            )
            sha = hashlib.sha256(raw).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO books ("
                "book_id, title, category, summary, updated_at, entries, intro,"
                " mtime_ns, size, sha256"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    book_id,
                    book.title,
                    book.category,
                    book.summary,
                    book.updated_at,
                    _kd_book_entries_json(book),
                    book.intro,
                    stat_key[0],
                    stat_key[1],
                    sha,
                ),
            )
            if existed:
                _kd_delete_fts(conn, "book", book_id)
                counts["books"]["updated"] += 1
            else:
                counts["books"]["added"] += 1
            _kd_insert_fts(
                conn, "book", book_id, book.category, _kd_book_fts_text(book)
            )
        for book_id in sorted(set(db_books) - set(book_stats)):
            conn.execute("DELETE FROM books WHERE book_id = ?", (book_id,))
            _kd_delete_fts(conn, "book", book_id)
            counts["books"]["removed"] += 1
        for book_id in sorted(set(invalid_book_map) - set(book_stats)):
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'book' AND key = ?",
                (book_id,),
            )

        affected_slugs = set(changed_doc_slugs)
        removed_capture_refs = []
        for key in sorted(cap_stats):
            slug, capture_id = key
            stat_key = cap_stats[key]
            existed = key in db_caps
            if existed and db_caps[key] == stat_key:
                continue
            capture_key = f"{slug}/{capture_id}"
            path = store.captures_dir / slug / f"{capture_id}.md"
            try:
                raw = path.read_bytes()
                capture = parse_capture_text(
                    raw.decode("utf-8"), capture_id=capture_id
                )
            except (
                KdYamlError,
                KdInvalidInputError,
                UnicodeDecodeError,
                OSError,
            ):
                counts["captures"]["skipped_invalid"] += 1
                conn.execute(
                    "INSERT OR REPLACE INTO invalid_sources"
                    " (kind, key, mtime_ns, size) VALUES ('capture', ?, ?, ?)",
                    (capture_key, stat_key[0], stat_key[1]),
                )
                if existed:
                    conn.execute(
                        "DELETE FROM captures WHERE slug = ? AND capture_id = ?",
                        (slug, capture_id),
                    )
                    removed_capture_refs.append((slug, capture_id))
                    counts["captures"]["removed"] += 1
                    affected_slugs.add(slug)
                continue
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'capture' AND key = ?",
                (capture_key,),
            )
            sha = hashlib.sha256(raw).hexdigest()
            conn.execute(
                "INSERT OR REPLACE INTO captures ("
                "slug, capture_id, captured_at, target_slug, target_k_uid,"
                " source_hint, core, examples, confusion, mtime_ns, size, sha256"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    slug,
                    capture_id,
                    capture.captured_at,
                    capture.target_slug,
                    capture.target_k_uid,
                    capture.source_hint,
                    capture.core,
                    capture.examples,
                    capture.confusion,
                    stat_key[0],
                    stat_key[1],
                    sha,
                ),
            )
            if existed:
                counts["captures"]["updated"] += 1
            else:
                counts["captures"]["added"] += 1
            affected_slugs.add(slug)
            affected_slugs.add(capture.target_slug)
        for key in sorted(set(db_caps) - set(cap_stats)):
            slug, capture_id = key
            conn.execute(
                "DELETE FROM captures WHERE slug = ? AND capture_id = ?",
                (slug, capture_id),
            )
            removed_capture_refs.append((slug, capture_id))
            counts["captures"]["removed"] += 1
            affected_slugs.add(slug)
        current_capture_keys = {
            f"{slug}/{capture_id}" for slug, capture_id in cap_stats
        }
        for key_str in sorted(set(invalid_cap_map) - current_capture_keys):
            conn.execute(
                "DELETE FROM invalid_sources WHERE kind = 'capture' AND key = ?",
                (key_str,),
            )

        for slug, capture_id in removed_capture_refs:
            _kd_delete_fts(conn, "capture", f"{slug}/{capture_id}")

        if affected_slugs:
            doc_categories = {
                row[0]: row[1]
                for row in conn.execute("SELECT slug, category FROM docs")
            }
            capture_rows = {}
            for slug in sorted(affected_slugs):
                for row in conn.execute(
                    "SELECT slug, capture_id, captured_at, target_slug,"
                    " source_hint, core, examples, confusion FROM captures"
                    " WHERE slug = ? OR target_slug = ?",
                    (slug, slug),
                ):
                    capture_rows[(row["slug"], row["capture_id"])] = row
            for key in sorted(capture_rows):
                row = capture_rows[key]
                ref = f"{row['slug']}/{row['capture_id']}"
                category = doc_categories.get(
                    row["target_slug"], doc_categories.get(row["slug"], "")
                )
                capture = KdCapture(
                    capture_id=row["capture_id"],
                    captured_at=row["captured_at"],
                    target_slug=row["target_slug"],
                    target_k_uid="",
                    source_hint=row["source_hint"],
                    core=row["core"],
                    examples=row["examples"],
                    confusion=row["confusion"],
                    raw_blocks=[],
                )
                _kd_delete_fts(conn, "capture", ref)
                _kd_insert_fts(
                    conn,
                    "capture",
                    ref,
                    category,
                    _kd_capture_fts_text(capture),
                )

        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(KD_INDEX_SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('kind', ?)",
            (KD_INDEX_META_KIND,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('capture_dirs', ?)",
            (json.dumps(cap_dirs, ensure_ascii=False),),
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return counts


# ---- `.dirty` 标记与非阻塞读同步策略（D3） ----


def _kd_mark_dirty(store: KdStore) -> None:
    try:
        store.state_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(store.dirty_path, KD_DIRTY_MARKER_TEXT)
    except OSError:
        pass


def _kd_clear_dirty(store: KdStore) -> None:
    try:
        store.dirty_path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _kd_read_sync(store: KdStore):
    """读路径的非阻塞锁与同步策略（D3 精确语义）。

    返回 `(index_sync_deferred, synced)`：
    1. 先 `try_shared()`（非阻塞）：排他写者持锁 → 立即返回 `True`（走上次提交快照）；
    2. 持共享锁时做纯 stat 漂移检测；无漂移 → 释放并返回 `False`；
    3. 有漂移：写 `.dirty`，释放共享锁，再 `try_exclusive(timeout_ms=200)`：
       - 取得排他锁 → 同步 SQLite，保留 `.dirty`（供 `knowledgedock index`/HTML 刷新收尾），
         返回 `(False, True)`；
       - 200ms 内争用失败或同步失败 → 保留 `.dirty`，返回 `(True, False)`。
    任何路径都不阻塞等待排他写者。
    """
    shared = FileLock(store.lock_path)
    if not shared.try_shared():
        return True, False
    try:
        drift = _kd_detect_drift(store)
    except OSError:
        drift = True
    finally:
        shared.release()
    if not drift:
        return False, False
    _kd_mark_dirty(store)
    writer = FileLock(store.lock_path)
    if not writer.try_exclusive(timeout_ms=200):
        return True, False
    try:
        _kd_sync_locked(store, rebuild=False)
    except (sqlite3.Error, OSError, KdError):
        return True, False
    finally:
        writer.release()
    return False, True


def _kd_resolve_cli_store(args) -> KdStore:
    """按 D5 解析优先级定位已初始化 store；未初始化 → UNINITIALIZED_STORE (3)。"""
    store = resolve_store(explicit_dir=getattr(args, "store_dir", None))
    if store is None or not store.is_initialized():
        raise KdUninitializedStoreError(
            "store 未初始化或不存在；运行 knowledgedock init --scope global|local，"
            "或用 --store-dir 指定已初始化的 store 根目录"
        )
    return store


# ---- FTS5 检索：共享词元 + all/partial/any 分层模型 ----


def _kd_search_ranked(conn, keywords, category=None, tier="all"):
    """纯 FTS5 召回并按 `all/partial/any` 分层（适配 TopicDock 的累计最低层模型）。

    词元集 T = ∪ tokenize(kw)；每条候选按命中词元数分层：
    - all: matched == |T|
    - partial: ceil(|T|/2) <= matched < |T|
    - any: 1 <= matched < ceil(|T|/2)
    `--tier` 为累计最低层过滤（all→{all}；partial→{all,partial}；
    any→{all,partial,any}）；层内用 bm25（越负越好）相对归一到 1..100。
    返回 `(entries, recall)`，entries 为
    `(bucket, key, bm25, score, matched_terms)` 按层序与层内得分排序。
    """
    tokens = set()
    for keyword in keywords:
        tokens |= tokenize(keyword)
    token_list = sorted(tokens)
    if not token_list:
        return [], {
            "token_count": 0,
            "all_terms": 0,
            "partial": 0,
            "any_term": 0,
        }
    cat_sql = " AND category = ?" if category is not None else ""
    cat_params = (category,) if category is not None else ()
    if len(token_list) == 1:
        rank_rows = conn.execute(
            "SELECT kind, ref, bm25(kd_fts) AS rank FROM kd_fts"
            " WHERE kd_fts MATCH ?" + cat_sql,
            (_fts_quote(token_list[0]),) + cat_params,
        ).fetchall()
        counts = {(row[0], row[1]): 1 for row in rank_rows}
        ranks = {(row[0], row[1]): float(row[2]) for row in rank_rows}
    else:
        counts = {}
        for token in token_list:
            rows = conn.execute(
                "SELECT kind, ref FROM kd_fts WHERE kd_fts MATCH ?" + cat_sql,
                (_fts_quote(token),) + cat_params,
            ).fetchall()
            for row in rows:
                key = (row[0], row[1])
                counts[key] = counts.get(key, 0) + 1
        ranks = {}
        if counts:
            expression = " OR ".join(_fts_quote(token) for token in token_list)
            rank_rows = conn.execute(
                "SELECT kind, ref, bm25(kd_fts) AS rank FROM kd_fts"
                " WHERE kd_fts MATCH ?" + cat_sql,
                (expression,) + cat_params,
            ).fetchall()
            for row in rank_rows:
                key = (row[0], row[1])
                if key in counts:
                    ranks[key] = float(row[2])
    token_count = len(token_list)
    half = (token_count + 1) // 2
    buckets = {"all": [], "partial": [], "any": []}
    for key, matched in counts.items():
        bm25 = ranks.get(key, 0.0)
        if matched >= token_count:
            bucket = "all"
        elif matched >= half:
            bucket = "partial"
        else:
            bucket = "any"
        buckets[bucket].append((key, bm25, matched))
    recall = {
        "token_count": token_count,
        "all_terms": len(buckets["all"]),
        "partial": len(buckets["partial"]),
        "any_term": len(buckets["any"]),
    }
    allowed = {
        "all": ("all",),
        "partial": ("all", "partial"),
        "any": ("all", "partial", "any"),
    }.get(tier or "all", ("all",))
    entries = []
    for bucket_name in allowed:
        bucket = buckets[bucket_name]
        if not bucket:
            continue
        values = [item[1] for item in bucket]
        best, worst = min(values), max(values)
        degenerate = len(bucket) == 1 or (worst - best) < 1e-12
        scored = []
        for key, bm25, matched in bucket:
            if degenerate:
                score = 100
            else:
                score = round(1 + 99 * (worst - bm25) / (worst - best))
            scored.append((bucket_name, key, bm25, score, matched))
        scored.sort(key=lambda item: (-item[3], item[2], item[1][0], item[1][1]))
        entries.extend(scored)
    return entries, recall


def _kd_card_for_key(conn, kind: str, ref: str):
    """按 FTS 行键取卡片元数据；候选不在主表中（幽灵行）返回 None。"""
    if kind == "doc":
        row = conn.execute(
            "SELECT slug, title, category, tags, summary, valid_for, status,"
            " updated_at, pending_captures FROM docs WHERE slug = ?",
            (ref,),
        ).fetchone()
        if row is None:
            return None
        pending = int(row["pending_captures"])
        return {
            "kind": "doc",
            "slug": row["slug"],
            "title": row["title"],
            "category": row["category"],
            "tags": json.loads(row["tags"]),
            "summary": row["summary"],
            "updated_at": row["updated_at"],
            "valid_for": row["valid_for"],
            "status": derive_effective_status(row["status"], pending),
            "pending_captures": pending,
        }
    if kind == "book":
        row = conn.execute(
            "SELECT book_id, title, category, summary, updated_at"
            " FROM books WHERE book_id = ?",
            (ref,),
        ).fetchone()
        if row is None:
            return None
        return {
            "kind": "book",
            "slug": row["book_id"],
            "book_id": row["book_id"],
            "title": row["title"],
            "category": row["category"],
            "summary": row["summary"],
            "updated_at": row["updated_at"],
            "valid_for": "",
            "status": KD_STATUS_CURATED,
            "pending_captures": 0,
        }
    if kind == "capture":
        if "/" not in ref:
            return None
        slug, capture_id = ref.split("/", 1)
        row = conn.execute(
            "SELECT slug, capture_id, captured_at, target_slug, source_hint"
            " FROM captures WHERE slug = ? AND capture_id = ?",
            (slug, capture_id),
        ).fetchone()
        if row is None:
            return None
        doc_row = conn.execute(
            "SELECT slug, title, category, valid_for, status, pending_captures"
            " FROM docs WHERE slug = ?",
            (row["target_slug"],),
        ).fetchone()
        if doc_row is None and row["slug"] != row["target_slug"]:
            doc_row = conn.execute(
                "SELECT slug, title, category, valid_for, status, pending_captures"
                " FROM docs WHERE slug = ?",
                (row["slug"],),
            ).fetchone()
        if doc_row is not None:
            doc_slug = doc_row["slug"]
            pending = int(doc_row["pending_captures"])
            return {
                "kind": "capture",
                "slug": doc_slug,
                "capture_id": row["capture_id"],
                "title": doc_row["title"],
                "category": doc_row["category"],
                "updated_at": row["captured_at"],
                "valid_for": doc_row["valid_for"],
                "status": derive_effective_status(doc_row["status"], pending),
                "pending_captures": pending,
                "source_hint": row["source_hint"],
                "target_slug": row["target_slug"],
            }
        fts_row = conn.execute(
            "SELECT category FROM kd_fts WHERE kind = 'capture' AND ref = ? LIMIT 1",
            (ref,),
        ).fetchone()
        return {
            "kind": "capture",
            "slug": row["target_slug"],
            "capture_id": row["capture_id"],
            "title": row["target_slug"],
            "category": fts_row[0] if fts_row is not None else "",
            "updated_at": row["captured_at"],
            "valid_for": "",
            "status": KD_STATUS_RAW,
            "pending_captures": 0,
            "source_hint": row["source_hint"],
            "target_slug": row["target_slug"],
        }
    return None


def _kd_search_payload(store, conn, keywords, category, tier, deferred):
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "epistemic_role": "reference_only",
        "query": list(keywords),
        "tier": tier,
        "category": category,
        "index_sync_deferred": bool(deferred),
        "results": [],
        "count": 0,
        "recall": {
            "token_count": 0,
            "all_terms": 0,
            "partial": 0,
            "any_term": 0,
        },
    }
    if conn is None:
        return payload
    scored, recall = _kd_search_ranked(
        conn, keywords, category=category, tier=tier
    )
    results = []
    for bucket_name, key, _bm25, score, matched in scored:
        if len(results) >= 5:
            break
        card = _kd_card_for_key(conn, key[0], key[1])
        if card is None:
            continue
        card["tier"] = bucket_name
        card["matched_terms"] = matched
        card["score"] = score
        results.append(card)
    payload["results"] = results
    payload["count"] = len(results)
    payload["recall"] = recall
    return payload


# ---- shelf / read 数据面 ----


def _kd_shelf_payload(store, conn, category=None, status=None, deferred=False):
    items = []
    books = []
    if conn is not None:
        sql = (
            "SELECT slug, title, category, tags, summary, valid_for, status,"
            " updated_at, pending_captures FROM docs"
        )
        params = ()
        if category is not None:
            sql += " WHERE category = ?"
            params = (category,)
        sql += " ORDER BY category ASC, slug ASC"
        for row in conn.execute(sql, params):
            pending = int(row["pending_captures"])
            effective = derive_effective_status(row["status"], pending)
            if status is not None and effective != status:
                continue
            items.append(
                {
                    "slug": row["slug"],
                    "title": row["title"],
                    "category": row["category"],
                    "tags": json.loads(row["tags"]),
                    "summary": row["summary"],
                    "valid_for": row["valid_for"],
                    "status": effective,
                    "pending_captures": pending,
                    "updated_at": row["updated_at"],
                }
            )
        book_sql = (
            "SELECT book_id, title, category, summary, updated_at FROM books"
        )
        book_params = ()
        if category is not None:
            book_sql += " WHERE category = ?"
            book_params = (category,)
        book_sql += " ORDER BY category ASC, book_id ASC"
        for row in conn.execute(book_sql, book_params):
            books.append(
                {
                    "book_id": row["book_id"],
                    "title": row["title"],
                    "category": row["category"],
                    "summary": row["summary"],
                    "updated_at": row["updated_at"],
                }
            )
    else:
        docs, _invalid_docs = scan_docs(store)
        for doc in docs:
            if category is not None and doc.category != category:
                continue
            pending = count_pending_captures(store, doc.slug)
            effective = derive_effective_status(doc.status, pending)
            if status is not None and effective != status:
                continue
            items.append(
                {
                    "slug": doc.slug,
                    "title": doc.title,
                    "category": doc.category,
                    "tags": list(doc.tags),
                    "summary": doc.summary,
                    "valid_for": doc.valid_for,
                    "status": effective,
                    "pending_captures": pending,
                    "updated_at": doc.updated_at,
                }
            )
        items.sort(key=lambda item: (item["category"], item["slug"]))
        scanned_books, _invalid_books = scan_books(store)
        for book in scanned_books:
            if category is not None and book.category != category:
                continue
            books.append(
                {
                    "book_id": book.book_id,
                    "title": book.title,
                    "category": book.category,
                    "summary": book.summary,
                    "updated_at": book.updated_at,
                }
            )
        books.sort(key=lambda item: (item["category"], item["book_id"]))
    return {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "category": category,
        "status_filter": status,
        "index_sync_deferred": bool(deferred),
        "items": items,
        "books": books,
        "total": len(items),
    }


_KD_ATX_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")


def _kd_extract_section(body: str, heading: str):
    """按标题文本提取小节（含标题行；围栏代码块内的 # 行不算标题）。

    匹配首个文本等于 heading（可带前导 #）的 ATX 标题，收集到下一个层级 <=
    该标题的标题前为止。找不到返回 None。
    """
    target = str(heading).strip()
    while target.startswith("#"):
        target = target[1:].strip()
    if not target:
        return None
    lines = body.split("\n")
    fence = None
    in_section = False
    start_level = 0
    section_lines = []
    for line in lines:
        if fence is not None:
            if in_section:
                section_lines.append(line)
            ch, run = fence
            if _capture_fence_closer_run(line, ch) >= run:
                fence = None
            continue
        opener = _capture_fence_open(line)
        if opener is not None:
            if in_section:
                section_lines.append(line)
            fence = opener
            continue
        match = _KD_ATX_HEADING_RE.match(line)
        if match is not None:
            level = len(match.group(1))
            text = match.group(2).strip()
            if in_section:
                if level <= start_level:
                    break
                section_lines.append(line)
            elif text == target:
                in_section = True
                start_level = level
                section_lines.append(line)
            continue
        if in_section:
            section_lines.append(line)
    if not in_section:
        return None
    return "\n".join(section_lines).rstrip()


def _kd_book_neighbors(conn, slug: str, legacy_slugs=()):
    if conn is None:
        return []
    targets = {slug, *[str(s) for s in legacy_slugs]}
    neighbors = []
    try:
        rows = conn.execute(
            "SELECT book_id, title, entries FROM books ORDER BY book_id ASC"
        ).fetchall()
    except sqlite3.Error:
        return []
    for row in rows:
        try:
            entries = json.loads(row["entries"])
        except (TypeError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("target_slug") not in targets:
                continue
            neighbors.append(
                {
                    "book_id": row["book_id"],
                    "book_title": row["title"],
                    "target_slug": entry.get("target_slug", ""),
                    "part": entry.get("part", ""),
                    "ordinal": entry.get("ordinal", 0),
                    "heading": entry.get("heading", ""),
                    "display": entry.get("display", ""),
                    "gloss": entry.get("gloss", ""),
                }
            )
    return neighbors


def _kd_read_captures(store: KdStore, slug: str) -> list:
    """读取 captures/<slug>/*.md 有效 capture（fail-soft 跳过无效文件）。"""
    captures = []
    slug_dir = store.captures_dir / slug
    if not slug_dir.is_dir():
        return captures
    for path in sorted(slug_dir.glob("*.md")):
        stem = path.name[:-3]
        if not KD_CAPTURE_STEM_RE.fullmatch(stem):
            continue
        try:
            raw = path.read_bytes()
            capture = parse_capture_text(raw.decode("utf-8"), capture_id=stem)
        except (
            KdYamlError,
            KdInvalidInputError,
            UnicodeDecodeError,
            OSError,
        ):
            continue
        captures.append(
            {
                "capture_id": capture.capture_id,
                "captured_at": capture.captured_at,
                "target_slug": capture.target_slug,
                "target_k_uid": capture.target_k_uid,
                "source_hint": capture.source_hint,
                "core": capture.core,
                "examples": capture.examples,
                "confusion": capture.confusion,
                "relpath": f"captures/{slug}/{path.name}",
            }
        )
    return captures


# ---- 子命令实现：index / search / shelf / read ----


def cmd_index(args):
    """`knowledgedock index [--rebuild]`：派生 DB + E2 站点同步/重建的唯一所有者
    （站点刷新失败 fail-soft：保留 `.dirty` 并返回 derived_sync_warning）。"""
    store = _kd_resolve_cli_store(args)
    rebuild = bool(getattr(args, "rebuild", False))
    site_summary = None
    site_warning = None
    lock = FileLock(store.lock_path).exclusive()
    try:
        _kd_mark_dirty(store)
        counts = _kd_sync_locked(store, rebuild=rebuild)
        try:
            site_summary = _kd_refresh_site_locked(store, rebuild=rebuild)
        except Exception as exc:  # 派生站点刷新 fail-soft：`.dirty` 保留待下次追赶
            _kd_mark_dirty(store)
            site_warning = f"derived_sync_warning: {type(exc).__name__}: {exc}"
        if site_warning is None:
            _kd_clear_dirty(store)
    finally:
        lock.release()
    payload = {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "mode": counts["mode"],
        "docs": counts["docs"],
        "books": counts["books"],
        "captures": counts["captures"],
        "dirty_cleared": site_warning is None,
    }
    if site_summary is not None:
        payload["site"] = _kd_site_public_summary(site_summary)
    if site_warning:
        payload["derived_sync_warning"] = site_warning
    return payload, KD_EXIT_OK


def cmd_search(args):
    """`knowledgedock search <kw...> [--category <c>] [--tier all|partial|any]`：纯 FTS5 卡片检索。"""
    store = _kd_resolve_cli_store(args)
    category = getattr(args, "category", None)
    if category is not None:
        validate_category(category)
    keywords = [str(keyword) for keyword in (getattr(args, "keywords", None) or [])]
    if not keywords:
        raise KdUsageError("search 至少需要一个关键词")
    tier = getattr(args, "tier", None) or "all"
    deferred, _synced = _kd_read_sync(store)
    conn = _kd_open_index_read(store)
    try:
        payload = _kd_search_payload(
            store,
            conn,
            keywords,
            category,
            tier,
            deferred or conn is None,
        )
    finally:
        if conn is not None:
            conn.close()
    return payload, KD_EXIT_OK


def cmd_shelf(args):
    """`knowledgedock shelf [--category <c>] [--status raw|curated]`：DB 列表（无 DB 时冷扫描兜底）。"""
    store = _kd_resolve_cli_store(args)
    category = getattr(args, "category", None)
    if category is not None:
        validate_category(category)
    status_filter = getattr(args, "status", None)
    if status_filter is not None and status_filter not in (
        KD_STATUS_RAW,
        KD_STATUS_CURATED,
    ):
        raise KdInvalidInputError(
            f"--status 只允许 {KD_STATUS_RAW}/{KD_STATUS_CURATED}: {status_filter!r}"
        )
    deferred, _synced = _kd_read_sync(store)
    conn = _kd_open_index_read(store)
    try:
        if conn is None:
            deferred = True
        payload = _kd_shelf_payload(
            store,
            conn,
            category=category,
            status=status_filter,
            deferred=deferred,
        )
    finally:
        if conn is not None:
            conn.close()
    return payload, KD_EXIT_OK


def cmd_read(args):
    """`knowledgedock read <slug|index> [--section <heading>] [--with-captures]`。

    Markdown 是唯一事实源：正文从 `docs/<slug>.md` 现读现渲染；pending captures
    与 `file_sha256` 同步反映磁盘现状；book neighbors 取自派生 DB。
    """
    store = _kd_resolve_cli_store(args)
    deferred, _synced = _kd_read_sync(store)
    slug = str(getattr(args, "slug", ""))
    conn = _kd_open_index_read(store)
    try:
        if slug == "index":
            payload = _kd_shelf_payload(
                store, conn, deferred=deferred or conn is None
            )
            payload["slug"] = "index"
            payload["is_index"] = True
            return payload, KD_EXIT_OK
        validate_slug(slug)
        doc_path = store.docs_dir / f"{slug}.md"
        if not doc_path.is_file():
            raise KdNotFoundError(f"文档不存在: {slug}")
        raw = doc_path.read_bytes()
        doc = parse_doc_text(raw.decode("utf-8"), slug=slug)
        file_sha = hashlib.sha256(raw).hexdigest()
        pending = count_pending_captures(store, slug)
        effective = derive_effective_status(doc.status, pending)
        body_text = doc.body
        section_name = getattr(args, "section", None)
        if section_name is not None:
            extracted = _kd_extract_section(doc.body, section_name)
            if extracted is None:
                raise KdNotFoundError(f"小节不存在: {section_name}（{slug}）")
            body_text = extracted
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "OK",
            "store_root": str(store.root),
            "slug": slug,
            "k_uid": doc.k_uid,
            "title": doc.title,
            "category": doc.category,
            "tags": list(doc.tags),
            "summary": doc.summary,
            "valid_for": doc.valid_for,
            "doc_status": doc.status,
            "effective_status": effective,
            "pending_captures": pending,
            "updated_at": doc.updated_at,
            "file_sha256": file_sha,
            "index_sync_deferred": bool(deferred or conn is None),
            "body": body_text,
            "book_neighbors": _kd_book_neighbors(conn, slug, doc.legacy_slugs),
        }
        if section_name is not None:
            payload["section"] = section_name
        if getattr(args, "with_captures", False):
            payload["captures"] = _kd_read_captures(store, slug)
        return payload, KD_EXIT_OK
    finally:
        if conn is not None:
            conn.close()


# ---- `knowledgedock doctor` 支撑钩子（不注册命令；doctor 命令属后续里程碑） ----


def detect_coarse_mtime_content_changes(store: KdStore) -> dict:
    """全内容 SHA-256 复核 `(mtime_ns, size)` 未变但内容可能已变的源文件。

    捕捉粗粒度 mtime 的同尺寸外部编辑（stat 漂移无法发现）。只读、fail-soft：
    DB 缺失/损坏返回 `{"checked": 0, "changed": [], "unavailable": True}`。
    """
    result = {"checked": 0, "changed": [], "unavailable": False}
    conn = _kd_open_index_read(store)
    if conn is None:
        result["unavailable"] = True
        return result
    try:
        targets = []
        for row in conn.execute(
            "SELECT slug, sha256, mtime_ns, size FROM docs ORDER BY slug"
        ):
            slug = row["slug"]
            targets.append(
                (
                    "doc",
                    slug,
                    f"docs/{slug}.md",
                    store.docs_dir / f"{slug}.md",
                    row["sha256"],
                    row["mtime_ns"],
                    row["size"],
                )
            )
        for row in conn.execute(
            "SELECT book_id, sha256, mtime_ns, size FROM books ORDER BY book_id"
        ):
            book_id = row["book_id"]
            targets.append(
                (
                    "book",
                    book_id,
                    f"books/{book_id}.md",
                    store.books_dir / f"{book_id}.md",
                    row["sha256"],
                    row["mtime_ns"],
                    row["size"],
                )
            )
        for row in conn.execute(
            "SELECT slug, capture_id, sha256, mtime_ns, size FROM captures"
            " ORDER BY slug, capture_id"
        ):
            slug = row["slug"]
            capture_id = row["capture_id"]
            targets.append(
                (
                    "capture",
                    f"{slug}/{capture_id}",
                    f"captures/{slug}/{capture_id}.md",
                    store.captures_dir / slug / f"{capture_id}.md",
                    row["sha256"],
                    row["mtime_ns"],
                    row["size"],
                )
            )
        for kind, ident, relpath, path, recorded, mtime_ns, size in targets:
            try:
                if not path.is_file():
                    continue
                info = path.stat()
            except OSError:
                continue
            if info.st_mtime_ns != mtime_ns or info.st_size != size:
                continue
            result["checked"] += 1
            try:
                live = file_sha256(path)
            except OSError:
                continue
            if live != recorded:
                result["changed"].append(
                    {
                        "relpath": relpath,
                        "kind": kind,
                        "id": ident,
                        "recorded_sha256": recorded,
                        "live_sha256": live,
                    }
                )
        return result
    except sqlite3.Error:
        result["unavailable"] = True
        return result
    finally:
        conn.close()
