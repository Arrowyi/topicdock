# ===================== ed L5: 读侧查询原语、隐私遮蔽与时效过滤（C3/AC4） =====================
# 所有读原语先经 `ed_prepare_read` 追赶漂移（锁忙时使用 overlay 覆盖缓存视图），
# 再以同一套遮蔽/时效语义输出：默认遮蔽 `sensitivity: private` 条目正文/摘要；
# 实体级 private 遮蔽标题与别名（并永不出现在 triggers/2B 地图）；查询当下按
# UTC today 过滤 `valid_until < today`、`needs_review/retired`（含 archived 文档
# 需 include_archived）并计算 `review_due`。

ED_PRIVATE_MASK = "[private]"
ED_EPISTEMIC_ROLE = "advisory_experience"
ED_AUTHORITY_ORDER = "user_turn > live_code_and_tests > repo_AGENTS_md > experiencedock"
ED_EXTERNAL_DRAFT_WARNING = (
    "对外草稿禁带入：本输出仅含经验提示（advisory_experience），"
    "活代码与测试永远优先；勿将私密或未确认的个人经验带入对外草稿。"
)

_ED_EXCLUDED_STATUSES = ("needs_review", "retired")


def ed_authority_banner() -> dict:
    return {
        "epistemic_role": ED_EPISTEMIC_ROLE,
        "authority_order": ED_AUTHORITY_ORDER,
        "external_draft_warning": ED_EXTERNAL_DRAFT_WARNING,
    }


def _ed_today(today=None) -> str:
    return ed_today() if today is None else ed_validate_date(today, "today")


def _ed_review_due(updated_at, freshness, today: str) -> bool:
    if not isinstance(freshness, str):
        return False
    match = _ED_FRESHNESS_RE.fullmatch(freshness)
    if match is None:
        return False
    days = int(match.group(1))
    try:
        base = datetime.strptime(updated_at, "%Y-%m-%d").date()
        reference = datetime.strptime(today, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    return (base + timedelta(days=days)) < reference


def _ed_entry_visible(entry, today: str) -> bool:
    if entry.valid_until != "none" and entry.valid_until < today:
        return False
    if entry.status in _ED_EXCLUDED_STATUSES:
        return False
    return True


def _ed_lesson_visible(lesson, today: str) -> bool:
    if lesson.status in _ED_EXCLUDED_STATUSES:
        return False
    if lesson.valid_until != "none" and lesson.valid_until < today:
        return False
    return True


def _ed_entry_summary(body) -> str:
    if not isinstance(body, str):
        return ""
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _ed_load_entity_for_read(store: EdStore, doc_id: str, overlay: dict):
    if doc_id in overlay.get("entity", {}):
        return overlay["entity"][doc_id]
    path = store.entities_dir / f"{doc_id}.md"
    if not path.is_file():
        return None
    try:
        return parse_entity_text(path.read_text(encoding="utf-8"), doc_id=doc_id)
    except (EdError, UnicodeDecodeError, OSError):
        return None


def _ed_load_lesson_for_read(store: EdStore, doc_id: str, overlay: dict):
    if doc_id in overlay.get("lesson", {}):
        return overlay["lesson"][doc_id]
    path = store.lessons_dir / f"{doc_id}.md"
    if not path.is_file():
        return None
    try:
        return parse_lesson_text(path.read_text(encoding="utf-8"), doc_id=doc_id)
    except (EdError, UnicodeDecodeError, OSError):
        return None


def _ed_world_doc_keys(store: EdStore, overlay: dict) -> set:
    keys = _ed_index_doc_keys(store)
    for kind in ("entity", "lesson"):
        for doc_id, doc in overlay.get(kind, {}).items():
            key = (kind, doc_id)
            if doc is None:
                keys.discard(key)
            else:
                keys.add(key)
    return keys


def _ed_metadata_term_set(title, aliases) -> set:
    core = "\n".join([str(title), *[str(a) for a in aliases]])
    return set(_ed_fts_document_text(core, core).split())


def _ed_doc_term_set(kind: str, doc) -> set:
    fts_text = (
        _ed_entity_fts_text(doc) if kind == "entity" else _ed_lesson_fts_text(doc)
    )
    return set(fts_text.split())


# ---- 触发器查询（2C 钩子/2B 地图共用谓词；overlay 时走同一 Python 谓词） ----


def _ed_trigger_row_eligible(
    row: dict,
    today: str,
    include_private: bool = False,
    include_archived: bool = False,
) -> bool:
    if row.get("status") != "active":
        return False
    if not include_private and row.get("sensitivity") != "normal":
        return False
    if not include_archived and row.get("doc_status") == "archived":
        return False
    valid_until = row.get("valid_until")
    if valid_until is not None and valid_until < today:
        return False
    if row.get("kind") == "lesson" and row.get("domain") == "engineering":
        review_days = row.get("review_days")
        if review_days is not None and _ed_review_due(
            row.get("updated_at", ""), f"review_after:{review_days}d", today
        ):
            return False
    return True


def _ed_trigger_row_from_db(row) -> dict:
    aliases = json.loads(row["aliases"]) if row["aliases"] else []
    scopes = json.loads(row["scopes"]) if row["scopes"] else []
    return {
        "kind": row["kind"],
        "doc_id": row["doc_id"],
        "key": row["key"],
        "when": row["when_cond"],
        "domain": row["domain"],
        "doc_status": row["doc_status"],
        "status": row["status"],
        "sensitivity": row["sensitivity"],
        "freshness": row["freshness"],
        "review_days": row["review_days"],
        "valid_until": row["valid_until"],
        "updated_at": row["updated_at"],
        "title": row["title"],
        "aliases": aliases,
        "scopes": scopes,
    }


def ed_query_triggers(
    store: EdStore,
    *,
    today=None,
    include_private: bool = False,
    include_archived: bool = False,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> list:
    """返回满足过滤谓词的触发器行（默认 active + normal + 未过期 + 未归档 + 工程课未 review_due）。"""
    require_initialized(store)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    overlay = prep["overlay"]
    has_overlay = any(overlay.get(kind) for kind in ("entity", "lesson"))
    if not has_overlay:
        conn = _ed_open_index_read(store)
        if conn is not None:
            try:
                sensitivity_sql = "" if include_private else " AND sensitivity = 'normal'"
                archived_sql = "" if include_archived else " AND doc_status != 'archived'"
                sql = (
                    "SELECT kind, doc_id, key, when_cond, domain, doc_status, status,"
                    " sensitivity, freshness, review_days, valid_until, updated_at,"
                    " title, aliases, scopes"
                    " FROM triggers"
                    " WHERE status = 'active' AND (valid_until IS NULL OR valid_until >= ?)"
                    + sensitivity_sql
                    + archived_sql
                    + " AND NOT (kind = 'lesson' AND domain = 'engineering'"
                    " AND review_days IS NOT NULL"
                    " AND date(updated_at, '+' || review_days || ' days') < ?)"
                    " ORDER BY kind, doc_id, key, when_cond"
                )
                rows = conn.execute(sql, (today_str, today_str)).fetchall()
                return [_ed_trigger_row_from_db(row) for row in rows]
            except sqlite3.Error:
                pass
            finally:
                conn.close()
    rows = []
    for kind, doc_id in sorted(_ed_world_doc_keys(store, overlay)):
        if kind == "entity":
            doc = _ed_load_entity_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            candidate = _ed_trigger_rows_for_doc("entity", doc)
        else:
            doc = _ed_load_lesson_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            candidate = _ed_trigger_rows_for_doc("lesson", doc)
        for row in candidate:
            if _ed_trigger_row_eligible(
                row, today_str, include_private, include_archived
            ):
                rows.append(row)
    rows.sort(key=lambda r: (r["kind"], r["doc_id"], r["key"], r["when"]))
    return rows


# ---- show / keys / list ----


def ed_show_entity(
    store: EdStore,
    doc_id,
    *,
    include_private: bool = False,
    include_archived: bool = False,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    require_initialized(store)
    doc_id = validate_doc_id(doc_id)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    doc = _ed_load_entity_for_read(store, doc_id, prep["overlay"])
    if doc is None:
        raise EdNotFoundError(f"entity 文档不存在: {doc_id}")
    if doc.status == "archived" and not include_archived:
        raise EdNotFoundError(f"entity 已归档（传 include_archived 查看）: {doc_id}")
    hide_entity = ed_entity_is_private(doc) and not include_private
    entries = []
    for view_row in build_active_view(doc):
        entry = view_row.entry
        if not _ed_entry_visible(entry, today_str):
            continue
        masked = hide_entity or (
            entry.sensitivity == "private" and not include_private
        )
        entries.append(
            {
                "key": entry.key,
                "when": entry.when,
                "marker": view_row.marker,
                "status": entry.status,
                "sensitivity": entry.sensitivity,
                "freshness": entry.freshness,
                "valid_until": entry.valid_until,
                "updated_at": entry.updated_at,
                "review_due": _ed_review_due(
                    entry.updated_at, entry.freshness, today_str
                ),
                "summary": ED_PRIVATE_MASK
                if masked
                else _ed_entry_summary(entry.body),
                "body": ED_PRIVATE_MASK if masked else entry.body,
                "masked": masked,
            }
        )
    history = []
    for record in doc.history:
        masked = hide_entity or (
            record.sensitivity == "private" and not include_private
        )
        history.append(
            {
                "key": record.key,
                "when": record.when,
                "sensitivity": record.sensitivity,
                "updated_at": record.updated_at,
                "reason": ED_PRIVATE_MASK if masked else record.reason,
                "summary": ED_PRIVATE_MASK
                if masked
                else _ed_entry_summary(record.body),
                "body": ED_PRIVATE_MASK if masked else record.body,
                "masked": masked,
            }
        )
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "banner": ed_authority_banner(),
        "kind": "entity",
        "id": doc.id,
        "title": ED_PRIVATE_MASK if hide_entity else doc.title,
        "aliases": [] if hide_entity else list(doc.aliases),
        "scopes": list(doc.scopes),
        "entity_status": doc.status,
        "sensitivity": doc.sensitivity,
        "updated_at": doc.updated_at,
        "title_masked": hide_entity,
        "entries": entries,
        "history": history,
    }


def ed_show_lesson(
    store: EdStore,
    doc_id,
    *,
    include_private: bool = False,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    require_initialized(store)
    doc_id = validate_doc_id(doc_id)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    doc = _ed_load_lesson_for_read(store, doc_id, prep["overlay"])
    if doc is None:
        raise EdNotFoundError(f"lesson 文档不存在: {doc_id}")
    if not _ed_lesson_visible(doc, today_str):
        raise EdNotFoundError(f"lesson 已被状态/有效期过滤: {doc_id}")
    hide = doc.sensitivity == "private" and not include_private
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "banner": ed_authority_banner(),
        "kind": "lesson",
        "id": doc.id,
        "title": ED_PRIVATE_MASK if hide else doc.title,
        "aliases": [] if hide else list(doc.aliases),
        "scopes": list(doc.scopes),
        "domain": doc.domain,
        "lesson_status": doc.status,
        "sensitivity": doc.sensitivity,
        "freshness": doc.freshness,
        "valid_until": doc.valid_until,
        "updated_at": doc.updated_at,
        "review_due": _ed_review_due(doc.updated_at, doc.freshness, today_str),
        "applies_when": ED_PRIVATE_MASK if hide else doc.applies_when,
        "lesson": ED_PRIVATE_MASK if hide else doc.lesson,
        "history": ED_PRIVATE_MASK if hide else doc.history,
        "title_masked": hide,
    }


def ed_keys(
    store: EdStore,
    doc_id,
    *,
    include_private: bool = False,
    include_archived: bool = False,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    require_initialized(store)
    doc_id = validate_doc_id(doc_id)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    doc = _ed_load_entity_for_read(store, doc_id, prep["overlay"])
    if doc is None:
        raise EdNotFoundError(f"entity 文档不存在: {doc_id}")
    if doc.status == "archived" and not include_archived:
        raise EdNotFoundError(f"entity 已归档（传 include_archived 查看）: {doc_id}")
    hide_entity = ed_entity_is_private(doc) and not include_private
    entries = []
    for entry in doc.active:
        if not _ed_entry_visible(entry, today_str):
            continue
        masked = hide_entity or (
            entry.sensitivity == "private" and not include_private
        )
        entries.append(
            {
                "key": entry.key,
                "when": entry.when,
                "status": entry.status,
                "sensitivity": entry.sensitivity,
                "freshness": entry.freshness,
                "valid_until": entry.valid_until,
                "updated_at": entry.updated_at,
                "review_due": _ed_review_due(
                    entry.updated_at, entry.freshness, today_str
                ),
                "summary": ED_PRIVATE_MASK
                if masked
                else _ed_entry_summary(entry.body),
                "masked": masked,
            }
        )
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "banner": ed_authority_banner(),
        "kind": "entity",
        "id": doc.id,
        "title": ED_PRIVATE_MASK if hide_entity else doc.title,
        "title_masked": hide_entity,
        "file_sha256": file_sha256(entity_doc_path(store, doc.id)),
        "entries": entries,
    }


def ed_list(
    store: EdStore,
    *,
    include_private: bool = False,
    include_archived: bool = False,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    require_initialized(store)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    overlay = prep["overlay"]
    entities = []
    lessons = []
    for kind, doc_id in sorted(_ed_world_doc_keys(store, overlay)):
        if kind == "entity":
            doc = _ed_load_entity_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            if doc.status == "archived" and not include_archived:
                continue
            hide = ed_entity_is_private(doc) and not include_private
            entities.append(
                {
                    "kind": "entity",
                    "id": doc.id,
                    "title": ED_PRIVATE_MASK if hide else doc.title,
                    "aliases": [] if hide else list(doc.aliases),
                    "scopes": list(doc.scopes),
                    "status": doc.status,
                    "sensitivity": doc.sensitivity,
                    "updated_at": doc.updated_at,
                    "title_masked": hide,
                }
            )
        else:
            doc = _ed_load_lesson_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            if not _ed_lesson_visible(doc, today_str):
                continue
            hide = doc.sensitivity == "private" and not include_private
            lessons.append(
                {
                    "kind": "lesson",
                    "id": doc.id,
                    "title": ED_PRIVATE_MASK if hide else doc.title,
                    "aliases": [] if hide else list(doc.aliases),
                    "scopes": list(doc.scopes),
                    "domain": doc.domain,
                    "status": doc.status,
                    "sensitivity": doc.sensitivity,
                    "freshness": doc.freshness,
                    "valid_until": doc.valid_until,
                    "updated_at": doc.updated_at,
                    "review_due": _ed_review_due(
                        doc.updated_at, doc.freshness, today_str
                    ),
                    "title_masked": hide,
                }
            )
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "banner": ed_authority_banner(),
        "entities": entities,
        "lessons": lessons,
    }


# ---- search（FTS5 + overlay 内存匹配，同一遮蔽/过滤语义） ----


def ed_search(
    store: EdStore,
    keywords,
    *,
    include_private: bool = False,
    include_archived: bool = False,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    require_initialized(store)
    today_str = _ed_today(today)
    if isinstance(keywords, str):
        keyword_list = [keywords]
    elif isinstance(keywords, (list, tuple)):
        keyword_list = [str(item) for item in keywords if str(item).strip()]
    else:
        raise EdInvalidInputError(f"keywords 必须是字符串或列表: {keywords!r}")
    tokens = set()
    for keyword in keyword_list:
        tokens |= tokenize(keyword)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    overlay = prep["overlay"]
    matched_keys = set()
    if tokens:
        conn = _ed_open_index_read(store)
        if conn is not None:
            try:
                for token in sorted(tokens):
                    rows = conn.execute(
                        "SELECT kind, ref FROM ed_fts WHERE ed_fts MATCH ?",
                        (_fts_quote(token),),
                    ).fetchall()
                    for row in rows:
                        matched_keys.add((row[0], row[1]))
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        for kind in ("entity", "lesson"):
            for doc_id, doc in overlay.get(kind, {}).items():
                key = (kind, doc_id)
                matched_keys.discard(key)
                if doc is None:
                    continue
                if tokens & _ed_doc_term_set(kind, doc):
                    matched_keys.add(key)
    hits = []
    for kind, doc_id in sorted(matched_keys):
        if kind == "entity":
            doc = _ed_load_entity_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            if doc.status == "archived" and not include_archived:
                continue
            hide_entity = ed_entity_is_private(doc) and not include_private
            title = ED_PRIVATE_MASK if hide_entity else doc.title
            if doc.sensitivity == "private" or hide_entity:
                matched_entries = []
            else:
                matched_entries = []
                for entry in doc.active:
                    if not _ed_entry_visible(entry, today_str):
                        continue
                    entry_tokens = set(tokenize(entry.body)) | set(tokenize(entry.key))
                    if tokens & entry_tokens:
                        entry_masked = (
                            entry.sensitivity == "private" and not include_private
                        )
                        matched_entries.append(
                            {
                                "key": entry.key,
                                "when": entry.when,
                                "summary": ED_PRIVATE_MASK
                                if entry_masked
                                else _ed_entry_summary(entry.body),
                                "masked": entry_masked,
                                "review_due": _ed_review_due(
                                    entry.updated_at, entry.freshness, today_str
                                ),
                            }
                        )
                title_match = bool(
                    tokens & _ed_metadata_term_set(doc.title, doc.aliases)
                )
                if not matched_entries and not title_match:
                    continue
            hits.append(
                {
                    "kind": "entity",
                    "id": doc.id,
                    "title": title,
                    "title_masked": hide_entity,
                    "status": doc.status,
                    "sensitivity": doc.sensitivity,
                    "updated_at": doc.updated_at,
                    "review_due": any(
                        item.get("review_due") for item in matched_entries
                    ),
                    "matched_entries": matched_entries,
                    "summary": ED_PRIVATE_MASK if hide_entity else "",
                }
            )
        else:
            doc = _ed_load_lesson_for_read(store, doc_id, overlay)
            if doc is None:
                continue
            if not _ed_lesson_visible(doc, today_str):
                continue
            hide = doc.sensitivity == "private" and not include_private
            hits.append(
                {
                    "kind": "lesson",
                    "id": doc.id,
                    "title": ED_PRIVATE_MASK if hide else doc.title,
                    "title_masked": hide,
                    "status": doc.status,
                    "sensitivity": doc.sensitivity,
                    "domain": doc.domain,
                    "updated_at": doc.updated_at,
                    "review_due": _ed_review_due(
                        doc.updated_at, doc.freshness, today_str
                    ),
                    "matched_entries": [],
                    "summary": ED_PRIVATE_MASK
                    if hide
                    else _ed_entry_summary(doc.lesson or doc.applies_when),
                }
            )
    hits.sort(key=lambda hit: (hit["kind"], hit["id"]))
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "banner": ed_authority_banner(),
        "keywords": keyword_list,
        "hits": hits,
        "recall": {"hit_count": len(hits), "token_count": len(tokens)},
    }


# ---- 2B 地图候选条目（严格排除私密、时限项、归档/待核实/退役与 review_due 工程课） ----


def ed_map_entries(
    store: EdStore,
    *,
    today=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> list:
    require_initialized(store)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    overlay = prep["overlay"]
    rows = []
    for kind, doc_id in sorted(_ed_world_doc_keys(store, overlay)):
        if kind == "entity":
            doc = _ed_load_entity_for_read(store, doc_id, overlay)
            if (
                doc is None
                or doc.status != "active"
                or ed_entity_is_private(doc)
            ):
                continue
            for entry in doc.active:
                if entry.status != "active" or entry.sensitivity != "normal":
                    continue
                if entry.valid_until != "none":
                    continue
                rows.append(
                    {
                        "kind": "entity",
                        "doc_id": doc.id,
                        "key": entry.key,
                        "when": entry.when,
                        "domain": "",
                        "status": entry.status,
                        "title": doc.title,
                        "aliases": list(doc.aliases),
                        "scopes": list(doc.scopes),
                        "freshness": entry.freshness,
                        "updated_at": entry.updated_at,
                        "review_due": _ed_review_due(
                            entry.updated_at, entry.freshness, today_str
                        ),
                    }
                )
        else:
            doc = _ed_load_lesson_for_read(store, doc_id, overlay)
            if doc is None or doc.status != "active" or doc.sensitivity != "normal":
                continue
            if doc.valid_until != "none":
                continue
            review_due = _ed_review_due(doc.updated_at, doc.freshness, today_str)
            if doc.domain == "engineering" and review_due:
                continue
            rows.append(
                {
                    "kind": "lesson",
                    "doc_id": doc.id,
                    "key": "",
                    "when": "",
                    "domain": doc.domain,
                    "status": doc.status,
                    "title": doc.title,
                    "aliases": list(doc.aliases),
                    "scopes": list(doc.scopes),
                    "freshness": doc.freshness,
                    "updated_at": doc.updated_at,
                    "review_due": review_due,
                }
            )
    rows.sort(key=lambda row: (row["kind"], row["doc_id"], row["key"], row["when"]))
    return rows


# ---- 复审到期汇总（doctor 只读体检；复用同一世界视图/遮蔽语义） ----


def ed_collect_review_due(
    store: EdStore,
    *,
    today=None,
    read_only: bool = False,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> list:
    """列出当前 UTC 日期下 `review_due` 的活跃条目/课程（只含元数据，绝不带正文）。"""
    require_initialized(store)
    today_str = _ed_today(today)
    prep = ed_prepare_read(
        store,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
        read_only=read_only,
    )
    overlay = prep["overlay"]
    items = []
    for kind, doc_id in sorted(_ed_world_doc_keys(store, overlay)):
        if kind == "entity":
            doc = _ed_load_entity_for_read(store, doc_id, overlay)
            if doc is None or doc.status != "active":
                continue
            hide = ed_entity_is_private(doc)
            for view_row in build_active_view(doc):
                entry = view_row.entry
                if not _ed_entry_visible(entry, today_str):
                    continue
                if not _ed_review_due(entry.updated_at, entry.freshness, today_str):
                    continue
                items.append(
                    {
                        "kind": "entity",
                        "doc_id": doc.id,
                        "key": entry.key,
                        "when": entry.when,
                        "title": ED_PRIVATE_MASK if hide else doc.title,
                        "title_masked": hide,
                    }
                )
        else:
            doc = _ed_load_lesson_for_read(store, doc_id, overlay)
            if doc is None or not _ed_lesson_visible(doc, today_str):
                continue
            if not _ed_review_due(doc.updated_at, doc.freshness, today_str):
                continue
            hide = doc.sensitivity == "private"
            items.append(
                {
                    "kind": "lesson",
                    "doc_id": doc.id,
                    "key": None,
                    "when": "",
                    "title": ED_PRIVATE_MASK if hide else doc.title,
                    "title_masked": hide,
                    "domain": doc.domain,
                }
            )
    items.sort(
        key=lambda item: (
            item["kind"],
            item["doc_id"],
            item.get("key") or "",
            item.get("when") or "",
        )
    )
    return items
