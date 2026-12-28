# ===================== ed L3: 派生 SQLite 索引、漂移追赶与读前同步（C3） =====================
# `.ed/experiencedock.db` 是纯派生状态：可随时删除并冷重建；schema 版本写在 meta 表
# （并同步 PRAGMA user_version）。版本不符 → EdSchemaVersionError（exit 6），0 写盘。
# 表：meta / docs（(kind, doc_id) 的 (mtime_ns, size, sha256) 缓存 + 元数据）/
#     triggers（每个可匹配单元一行）/ ed_fts（FTS5：title + aliases + keys + body）。
# 读前漂移追赶：按 (mtime_ns, size) 对比 docs 缓存；有漂移 → 升级排他锁同步并调用
# 2B 地图刷新 seam；锁忙 → fail-soft 在内存解析所有漂移文件作为 overlay 覆盖缓存视图。

import sqlite3  # 标准库；shared prolog 已在产物顶部引入 from __future__

ED_INDEX_SCHEMA_VERSION = 1
ED_INDEX_META_KIND = "experiencedock-index"
ED_INDEX_FTS_TABLE = "ed_fts"
ED_INDEX_TABLE_NAMES = ("meta", "docs", "triggers", ED_INDEX_FTS_TABLE)
# 排他锁目标复用 init_store 已保证存在的 `.ed/store.json`（flock 只读打开写入 0 字节；
# 绝不在未初始化目录创建锁文件伪造标记）。目录常量仅为文档可读性保留。
ED_LOCK_TARGET_NAME = ED_MARKER_NAME

# 2B 地图刷新 seam：默认接线到 map_sync 分片延迟解析的真实同步器；测试可注入替换。
def _ed_default_map_refresh_hook(store: EdStore, reason: str):
    syncer = globals().get("ed_refresh_bound_maps")
    if syncer is None:
        return None
    return syncer(store, reason)


ED_MAP_REFRESH_HOOK = _ed_default_map_refresh_hook
_ED_MAP_REFRESH_IN_FLIGHT = False

_ED_INDEX_DDL = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE docs (
        kind TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        mtime_ns INTEGER NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        title TEXT NOT NULL,
        status TEXT NOT NULL,
        sensitivity TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        aliases TEXT NOT NULL,
        scopes TEXT NOT NULL,
        domain TEXT NOT NULL,
        freshness TEXT NOT NULL,
        review_days INTEGER,
        valid_until TEXT,
        PRIMARY KEY (kind, doc_id)
    )""",
    """CREATE TABLE triggers (
        kind TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        key TEXT NOT NULL,
        when_cond TEXT NOT NULL,
        domain TEXT NOT NULL,
        doc_status TEXT NOT NULL,
        status TEXT NOT NULL,
        sensitivity TEXT NOT NULL,
        freshness TEXT NOT NULL,
        review_days INTEGER,
        valid_until TEXT,
        updated_at TEXT NOT NULL,
        title TEXT NOT NULL,
        aliases TEXT NOT NULL,
        scopes TEXT NOT NULL,
        PRIMARY KEY (kind, doc_id, key, when_cond)
    )""",
    """CREATE VIRTUAL TABLE ed_fts USING fts5(
        kind UNINDEXED,
        ref UNINDEXED,
        text
    )""",
)

_ED_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

_ED_DOC_INSERT_SQL = (
    "INSERT OR REPLACE INTO docs ("
    "kind, doc_id, mtime_ns, size, sha256, title, status, sensitivity,"
    " updated_at, aliases, scopes, domain, freshness, review_days, valid_until"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_ED_TRIGGER_INSERT_SQL = (
    "INSERT OR REPLACE INTO triggers ("
    "kind, doc_id, key, when_cond, domain, doc_status, status, sensitivity, freshness,"
    " review_days, valid_until, updated_at, title, aliases, scopes"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


# ---- 锁路径与 2B 地图 seam ----


def ed_lock_path(store: EdStore) -> Path:
    """store 排他锁路径统一绑定 `.ed/store.json`（init_store 已保证存在）。"""
    return store.marker_path


def ed_call_map_refresh(store: EdStore, reason: str):
    """调用 2B 地图刷新 seam（默认绑定真实同步器）；统一签名 `hook(store, reason)`。"""
    global _ED_MAP_REFRESH_IN_FLIGHT
    hook = ED_MAP_REFRESH_HOOK
    if hook is None:
        return None
    previous = _ED_MAP_REFRESH_IN_FLIGHT
    _ED_MAP_REFRESH_IN_FLIGHT = True
    try:
        return hook(store, reason)
    finally:
        _ED_MAP_REFRESH_IN_FLIGHT = previous


# ---- schema 版本检查（只读零写盘） ----


def ed_existing_schema_status(db_path: Path) -> str:
    """只读检查派生 DB 的 schema：返回 EMPTY / OK；版本或 kind 不符抛 EdSchemaVersionError。

    使用 `mode=ro&immutable=1` 打开，绝不创建 -wal/-shm 或触碰磁盘字节。
    """
    db_path = Path(db_path)
    try:
        if not db_path.is_file() or db_path.stat().st_size == 0:
            return "EMPTY"
    except OSError:
        return "EMPTY"
    try:
        conn = sqlite3.connect(
            db_path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0.05
        )
    except sqlite3.Error as exc:
        raise EdSchemaVersionError(f"无法打开派生索引 {db_path}: {exc}") from exc
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not tables:
            return "EMPTY"
        if "meta" not in tables:
            raise EdSchemaVersionError(
                f"派生索引缺少 meta 表（未知 schema）: {db_path}"
            )
        rows = dict(conn.execute("SELECT key, value FROM meta"))
        version = rows.get("schema_version")
        kind = rows.get("kind")
        if (
            str(version) != str(ED_INDEX_SCHEMA_VERSION)
            or str(kind) != ED_INDEX_META_KIND
        ):
            raise EdSchemaVersionError(
                f"派生索引 schema_version={version!r} kind={kind!r} 不受支持"
                f"（仅支持 {ED_INDEX_SCHEMA_VERSION}/{ED_INDEX_META_KIND}）: {db_path}"
            )
        return "OK"
    except sqlite3.DatabaseError as exc:
        raise EdSchemaVersionError(f"派生索引无法解析 {db_path}: {exc}") from exc
    finally:
        conn.close()


def _ed_index_ready(conn) -> bool:
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not set(ED_INDEX_TABLE_NAMES).issubset(names):
            return False
        rows = dict(conn.execute("SELECT key, value FROM meta"))
    except sqlite3.DatabaseError:
        return False
    return (
        str(rows.get("schema_version")) == str(ED_INDEX_SCHEMA_VERSION)
        and str(rows.get("kind")) == ED_INDEX_META_KIND
    )


def _ed_open_index_write(store: EdStore):
    """打开可写派生 DB（先只读校验 schema；版本不符 0 写盘直接抛错）。"""
    ed_existing_schema_status(store.db_path)
    store.state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(store.db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ed_open_index_read(store: EdStore):
    """只读快照打开派生 DB（immutable，不创建 -wal/-shm）；不可用返回 None。"""
    ed_existing_schema_status(store.db_path)
    db_path = store.db_path
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return None
    try:
        conn = sqlite3.connect(
            db_path.as_uri() + "?mode=ro&immutable=1",
            uri=True,
            timeout=0.05,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        if not _ed_index_ready(conn):
            conn.close()
            return None
    except sqlite3.Error:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        return None
    return conn


def _ed_drop_index_tables(conn) -> None:
    for name in (ED_INDEX_FTS_TABLE, "triggers", "docs", "meta"):
        conn.execute(f"DROP TABLE IF EXISTS {name}")


def _ed_create_index_schema(conn) -> None:
    for ddl in _ED_INDEX_DDL:
        conn.execute(ddl)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (str(ED_INDEX_SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('kind', ?)",
        (ED_INDEX_META_KIND,),
    )
    conn.execute(f"PRAGMA user_version = {ED_INDEX_SCHEMA_VERSION}")


# ---- 磁盘扫描与漂移检测 ----


def ed_scan_doc_stats(store: EdStore) -> dict:
    """扫描 `entities/*.md` 与 `lessons/*.md`，返回 `{(kind, doc_id): (mtime_ns, size)}`。"""
    result = {}
    for kind, directory in (
        ("entity", store.entities_dir),
        ("lesson", store.lessons_dir),
    ):
        if not directory.is_dir():
            continue
        try:
            children = sorted(directory.glob("*.md"))
        except OSError:
            continue
        for path in children:
            doc_id = path.name[:-3]
            if not DOC_ID_RE.fullmatch(doc_id):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            result[(kind, doc_id)] = (stat.st_mtime_ns, stat.st_size)
    return result


def _ed_cached_doc_stats(conn) -> dict:
    return {
        (row["kind"], row["doc_id"]): (row["mtime_ns"], row["size"])
        for row in conn.execute("SELECT kind, doc_id, mtime_ns, size FROM docs")
    }


def ed_detect_doc_drift(store: EdStore) -> list:
    """只读对比磁盘与 docs 缓存，返回漂移文档列表 `[{"kind","doc_id"}, ...]`。"""
    ed_existing_schema_status(store.db_path)
    disk = ed_scan_doc_stats(store)
    conn = _ed_open_index_read(store)
    if conn is None:
        cached = {}
    else:
        try:
            cached = _ed_cached_doc_stats(conn)
        except sqlite3.Error:
            cached = {}
        finally:
            conn.close()
    drift = []
    for key in sorted(set(disk) | set(cached)):
        if disk.get(key) != cached.get(key):
            drift.append({"kind": key[0], "doc_id": key[1]})
    return drift


# ---- FTS 文本构造 ----


def _ed_cjk_unigrams(text) -> list:
    units = []
    for run in _ED_CJK_RUN_RE.findall(str(text)):
        units.extend(run)
    return units


def _ed_fts_document_text(all_text: str, core_text: str) -> str:
    """FTS5 文档文本：全字段共享分词 + 元数据字段 CJK 一元补强。"""
    terms = tokenize_terms(all_text)
    terms.extend(_ed_cjk_unigrams(core_text))
    return " ".join(terms)


def _ed_entity_fts_text(doc: EdEntityDoc) -> str:
    core_parts = [doc.title, *[str(a) for a in doc.aliases]]
    core_parts.extend(entry.key for entry in doc.active)
    all_parts = list(core_parts)
    all_parts.extend(entry.body for entry in doc.active)
    return _ed_fts_document_text("\n".join(all_parts), "\n".join(core_parts))


def _ed_lesson_fts_text(doc: EdLesson) -> str:
    core_parts = [doc.title, *[str(a) for a in doc.aliases]]
    all_parts = list(core_parts) + [doc.applies_when, doc.lesson]
    return _ed_fts_document_text("\n".join(all_parts), "\n".join(core_parts))


# ---- 行构造与写入 ----


def _ed_parse_review_days(freshness):
    if isinstance(freshness, str):
        match = _ED_FRESHNESS_RE.fullmatch(freshness)
        if match is not None:
            return int(match.group(1))
    return None


def _ed_doc_row(kind: str, doc, mtime_ns: int, size: int, sha: str) -> tuple:
    if kind == "lesson":
        domain = doc.domain
        freshness = doc.freshness
        review_days = _ed_parse_review_days(doc.freshness)
        valid_until = None if doc.valid_until == "none" else doc.valid_until
    else:
        domain = ""
        freshness = ""
        review_days = None
        valid_until = None
    return (
        kind,
        doc.id,
        mtime_ns,
        size,
        sha,
        doc.title,
        doc.status,
        doc.sensitivity,
        doc.updated_at,
        json.dumps(doc.aliases, ensure_ascii=False),
        json.dumps(doc.scopes, ensure_ascii=False),
        domain,
        freshness,
        review_days,
        valid_until,
    )


def _ed_trigger_row_dict(kind: str, doc, entry=None) -> dict:
    if kind == "entity":
        return {
            "kind": "entity",
            "doc_id": doc.id,
            "key": entry.key,
            "when": entry.when,
            "domain": "",
            "doc_status": doc.status,
            "status": entry.status,
            "sensitivity": entry.sensitivity,
            "freshness": entry.freshness,
            "review_days": _ed_parse_review_days(entry.freshness),
            "valid_until": None if entry.valid_until == "none" else entry.valid_until,
            "updated_at": entry.updated_at,
            "title": doc.title,
            "aliases": list(doc.aliases),
            "scopes": list(doc.scopes),
        }
    return {
        "kind": "lesson",
        "doc_id": doc.id,
        "key": "",
        "when": "",
        "domain": doc.domain,
        "doc_status": doc.status,
        "status": doc.status,
        "sensitivity": doc.sensitivity,
        "freshness": doc.freshness,
        "review_days": _ed_parse_review_days(doc.freshness),
        "valid_until": None if doc.valid_until == "none" else doc.valid_until,
        "updated_at": doc.updated_at,
        "title": doc.title,
        "aliases": list(doc.aliases),
        "scopes": list(doc.scopes),
    }


def ed_entity_is_private(doc) -> bool:
    """实体是否按私密处理（单一事实源：索引触发器与全部读路径共用）。

    条件：实体级 `sensitivity: private`，或没有任何 normal 活跃条目（全部活跃
    条目为 private）。活跃条目数为 0 时同样按私密保守处理——此时没有公开条目
    可界定实体公开面，默认遮蔽标题/别名避免未声明文本经触发器/列表泄漏。
    """
    if doc.sensitivity == "private":
        return True
    return all(entry.sensitivity == "private" for entry in doc.active)


def _ed_trigger_rows_for_doc(kind: str, doc) -> list:
    """由解析后的文档派生 triggers 行（全私密文档/实体绝不产出任何行）。"""
    if kind == "entity":
        if ed_entity_is_private(doc):
            return []
        return [_ed_trigger_row_dict("entity", doc, entry) for entry in doc.active]
    if doc.sensitivity == "private":
        return []
    return [_ed_trigger_row_dict("lesson", doc)]


def _ed_insert_trigger_rows(conn, rows) -> None:
    for row in rows:
        conn.execute(
            _ED_TRIGGER_INSERT_SQL,
            (
                row["kind"],
                row["doc_id"],
                row["key"],
                row["when"],
                row["domain"],
                row["doc_status"],
                row["status"],
                row["sensitivity"],
                row["freshness"],
                row["review_days"],
                row["valid_until"],
                row["updated_at"],
                row["title"],
                json.dumps(row["aliases"], ensure_ascii=False),
                json.dumps(row["scopes"], ensure_ascii=False),
            ),
        )


def _ed_delete_doc_rows(conn, kind: str, doc_id: str) -> None:
    conn.execute("DELETE FROM docs WHERE kind = ? AND doc_id = ?", (kind, doc_id))
    conn.execute("DELETE FROM triggers WHERE kind = ? AND doc_id = ?", (kind, doc_id))
    conn.execute("DELETE FROM ed_fts WHERE kind = ? AND ref = ?", (kind, doc_id))


def _ed_insert_doc_rows(conn, kind: str, doc, mtime_ns: int, size: int, sha: str) -> None:
    conn.execute(_ED_DOC_INSERT_SQL, _ed_doc_row(kind, doc, mtime_ns, size, sha))
    _ed_insert_trigger_rows(conn, _ed_trigger_rows_for_doc(kind, doc))
    fts_text = (
        _ed_entity_fts_text(doc) if kind == "entity" else _ed_lesson_fts_text(doc)
    )
    conn.execute(
        "INSERT INTO ed_fts (kind, ref, text) VALUES (?, ?, ?)",
        (kind, doc.id, fts_text),
    )


def _ed_parse_doc_text(kind: str, doc_id: str, text: str):
    if kind == "entity":
        return parse_entity_text(text, doc_id=doc_id)
    return parse_lesson_text(text, doc_id=doc_id)


def _ed_parse_doc_file(kind: str, doc_id: str, path: Path):
    raw = path.read_bytes()
    doc = _ed_parse_doc_text(kind, doc_id, raw.decode("utf-8"))
    return doc, raw


# ---- 全量/增量同步（调用方必须已持排他锁） ----


def ed_sync_index_locked(store: EdStore, *, rebuild: bool = False) -> dict:
    """在已持排他锁的前提下同步派生 SQLite（增量或全量重建，单事务提交）。"""
    require_initialized(store)
    ed_existing_schema_status(store.db_path)
    disk = ed_scan_doc_stats(store)
    conn = _ed_open_index_write(store)
    result = {
        "schema_version": ED_INDEX_SCHEMA_VERSION,
        "mode": "incremental",
        "counts": {
            "entities": {"added": 0, "updated": 0, "removed": 0},
            "lessons": {"added": 0, "updated": 0, "removed": 0},
        },
    }
    counts = result["counts"]
    try:
        conn.execute("BEGIN IMMEDIATE")
        if rebuild or not _ed_index_ready(conn):
            result["mode"] = "rebuild"
            _ed_drop_index_tables(conn)
            _ed_create_index_schema(conn)
            db_stats = {}
        else:
            db_stats = _ed_cached_doc_stats(conn)
        for kind, doc_id in sorted(disk):
            stat = disk[(kind, doc_id)]
            bucket = "entities" if kind == "entity" else "lessons"
            if not rebuild and db_stats.get((kind, doc_id)) == stat:
                continue
            directory = store.entities_dir if kind == "entity" else store.lessons_dir
            path = directory / f"{doc_id}.md"
            existed = (kind, doc_id) in db_stats
            try:
                doc, raw = _ed_parse_doc_file(kind, doc_id, path)
            except (EdError, UnicodeDecodeError, OSError):
                if existed:
                    _ed_delete_doc_rows(conn, kind, doc_id)
                    counts[bucket]["removed"] += 1
                continue
            sha = hashlib.sha256(raw).hexdigest()
            _ed_delete_doc_rows(conn, kind, doc_id)
            _ed_insert_doc_rows(conn, kind, doc, stat[0], stat[1], sha)
            if existed:
                counts[bucket]["updated"] += 1
            else:
                counts[bucket]["added"] += 1
        if not rebuild:
            for kind, doc_id in sorted(set(db_stats) - set(disk)):
                _ed_delete_doc_rows(conn, kind, doc_id)
                bucket = "entities" if kind == "entity" else "lessons"
                counts[bucket]["removed"] += 1
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        conn.close()
        raise
    conn.close()
    return result


def ed_index_rebuild(
    store: EdStore,
    *,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    """`index --rebuild` 引擎函数：全量重建派生索引并通知 2B 地图刷新 seam。"""
    require_initialized(store)

    def _run_locked():
        result = ed_sync_index_locked(store, rebuild=True)
        if not no_map_sync:
            ed_call_map_refresh(store, "index_rebuild")
        result["map_refreshed"] = not no_map_sync
        return result

    if lock_already_held:
        return _run_locked()
    with FileLock(ed_lock_path(store)):
        return _run_locked()


# ---- 读前漂移追赶（anti-leak core） ----


def _ed_map_errors(result) -> list:
    """地图刷新结果里的逐目标软错误（seam 返回非 dict → 无错误）。"""
    if isinstance(result, dict):
        return list(result.get("errors") or ())
    return []


def _ed_overlay_parse_drifted(store: EdStore, drift: list) -> dict:
    overlay = {"entity": {}, "lesson": {}}
    for item in drift:
        kind = item["kind"]
        doc_id = item["doc_id"]
        directory = store.entities_dir if kind == "entity" else store.lessons_dir
        path = directory / f"{doc_id}.md"
        if not path.is_file():
            overlay[kind][doc_id] = None
            continue
        try:
            raw = path.read_bytes()
            doc = _ed_parse_doc_text(kind, doc_id, raw.decode("utf-8"))
        except (EdError, UnicodeDecodeError, OSError):
            # fail-closed：解析失败也写入 tombstone，查询期抑制该文档的陈旧缓存行
            overlay[kind][doc_id] = None
            continue
        overlay[kind][doc_id] = doc
    return overlay


def ed_prepare_read(
    store: EdStore,
    *,
    lock_already_held: bool = False,
    map_reason: str = "drift_sync",
    force_map_refresh: bool = False,
    no_map_sync: bool = False,
    read_only: bool = False,
) -> dict:
    """读前漂移追赶入口：轻量对比 → 排他锁同步并刷 2B 地图；锁忙 → 内存 overlay。

    `lock_already_held=True` 时调用方已持排他锁：直接同步（绝不二次 flock 自锁）。
    `force_map_refresh=True` 即使无漂移也调用地图刷新 seam（purge 步骤 f 用）。
    `no_map_sync=True` 抑制 2B 地图刷新（`--no-map-sync`），漂移追赶仍照常执行。
    `read_only=True`（doctor 等只读体检）：有漂移时直接走内存 overlay，零加锁/零写盘。
    """
    require_initialized(store)
    ed_existing_schema_status(store.db_path)
    empty_overlay = {"entity": {}, "lesson": {}}
    drift = ed_detect_doc_drift(store)
    if read_only:
        if not drift:
            return {
                "schema_version": ED_INDEX_SCHEMA_VERSION,
                "status": "OK",
                "mode": "clean",
                "drifted": [],
                "overlay": empty_overlay,
                "map_refreshed": False,
            }
        overlay = _ed_overlay_parse_drifted(store, drift)
        return {
            "schema_version": ED_INDEX_SCHEMA_VERSION,
            "status": "OK",
            "mode": "overlay",
            "drifted": drift,
            "overlay": overlay,
            "map_refreshed": False,
        }
    if not drift and (not force_map_refresh or no_map_sync):
        return {
            "schema_version": ED_INDEX_SCHEMA_VERSION,
            "status": "OK",
            "mode": "clean",
            "drifted": [],
            "overlay": empty_overlay,
            "map_refreshed": False,
        }
    if lock_already_held:
        if drift:
            ed_sync_index_locked(store)
        map_errors = []
        if not no_map_sync:
            map_errors = _ed_map_errors(ed_call_map_refresh(store, map_reason))
        return {
            "schema_version": ED_INDEX_SCHEMA_VERSION,
            "status": "OK",
            "mode": "synced" if drift else "clean",
            "drifted": drift,
            "overlay": empty_overlay,
            "map_refreshed": not no_map_sync,
            "map_errors": map_errors,
        }
    lock = FileLock(ed_lock_path(store))
    if lock.try_exclusive(timeout_ms=150):
        try:
            drift_under_lock = ed_detect_doc_drift(store)
            if drift_under_lock:
                ed_sync_index_locked(store)
            map_errors = []
            if not no_map_sync:
                map_errors = _ed_map_errors(ed_call_map_refresh(store, map_reason))
            return {
                "schema_version": ED_INDEX_SCHEMA_VERSION,
                "status": "OK",
                "mode": "synced" if drift_under_lock else "clean",
                "drifted": drift_under_lock or drift,
                "overlay": empty_overlay,
                "map_refreshed": not no_map_sync,
                "map_errors": map_errors,
            }
        finally:
            lock.release()
    # 锁忙：fail-soft 内存 overlay（解析全部漂移文件，零写盘）
    overlay = _ed_overlay_parse_drifted(store, drift)
    return {
        "schema_version": ED_INDEX_SCHEMA_VERSION,
        "status": "OK",
        "mode": "overlay",
        "drifted": drift,
        "overlay": overlay,
        "map_refreshed": False,
    }


def _ed_index_doc_keys(store: EdStore) -> set:
    """当前 docs 缓存中的 `{(kind, doc_id)}`（只读；DB 不可用返回空集）。"""
    conn = _ed_open_index_read(store)
    if conn is None:
        return set()
    try:
        return {
            (row["kind"], row["doc_id"])
            for row in conn.execute("SELECT kind, doc_id FROM docs")
        }
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
