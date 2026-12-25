# ===================== ed L6: 写命令实现（MS6：upsert/patch/signal/refactor/retire/purge/undo） =====================
# 所有 Markdown 写命令经 `ed_apply_guarded_write`（守卫优先 → pending undo → 原子写 →
# 提交 undo → 同锁漂移追赶 + 索引同步 → 2B 地图刷新），`--no-map-sync` 透传抑制地图
# 刷新；`signal` 仅写 `.ed/{observations,stats}.json`（0 Markdown 写盘、0 undo 槽位）；
# `purge` 接 MS3 引擎（--dry-run → --yes --plan-token → --resume）；`undo` 应用最新
# committed 条目或经 `--discard-pending --yes` 非破坏性丢弃未决 pending 标记。
# 载荷传输统一选 `--from-file <json>`（mirror knowledgedock 的 `--from-file` 纪律：缺失/不可读/
# 非 UTF-8/非 JSON → 结构化错误；文件顶层必须是 JSON 对象）。

import json  # 标准库；10_store 已导入，此处显式声明载荷解码依赖

_ED_ENTITY_PAYLOAD_KEYS = frozenset(
    (
        "id",
        "kind",
        "title",
        "status",
        "sensitivity",
        "aliases",
        "scopes",
        "legacy_ids",
        "updated_at",
        "entries",
        "reason",
    )
)
_ED_ENTITY_SCALAR_FIELDS = ("title", "status", "sensitivity", "updated_at")
_ED_ENTITY_LIST_FIELDS = ("aliases", "scopes", "legacy_ids")

_ED_LESSON_PAYLOAD_KEYS = frozenset(
    (
        "id",
        "kind",
        "title",
        "domain",
        "status",
        "source",
        "origin",
        "sensitivity",
        "freshness",
        "aliases",
        "scopes",
        "entities",
        "verify_target",
        "from_topicdock",
        "see_knowledgedock",
        "valid_until",
        "updated_at",
        "applies_when",
        "lesson",
        "history",
        "reason",
    )
)
_ED_LESSON_SCALAR_FIELDS = (
    "title",
    "domain",
    "status",
    "source",
    "origin",
    "sensitivity",
    "freshness",
    "verify_target",
    "from_topicdock",
    "see_knowledgedock",
    "valid_until",
    "updated_at",
    "applies_when",
    "lesson",
    "history",
)
_ED_LESSON_LIST_FIELDS = ("aliases", "scopes", "entities")

_ED_ENTRY_PAYLOAD_KEYS = frozenset(
    (
        "key",
        "when",
        "source",
        "origin",
        "sensitivity",
        "status",
        "freshness",
        "valid_until",
        "updated_at",
        "body",
    )
)


# ---- 载荷读取与条目构造 ----


def _ed_read_input_text(path, label: str) -> str:
    """读取 `--from-file` 输入文件为 UTF-8 文本（mirror knowledgedock 纪律）；失败 → INVALID_INPUT。"""
    if not isinstance(path, str) or not path.strip():
        raise EdUsageError(f"缺少 {label} 输入文件路径")
    try:
        raw = Path(path).expanduser().read_bytes()
    except OSError as exc:
        raise EdInvalidInputError(f"无法读取 {label} 文件: {path} ({exc})")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EdInvalidInputError(f"{label} 文件不是合法 UTF-8: {path} ({exc})")


def _ed_read_json_object(path, label: str) -> dict:
    text = _ed_read_input_text(path, label)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise EdInvalidInputError(f"{label} 文件不是合法 JSON: {path} ({exc})")
    if not isinstance(data, dict):
        raise EdInvalidInputError(f"{label} 顶层必须是 JSON 对象: {path}")
    return data


def _ed_read_json_or_file(value, label: str):
    """`--into` 载荷：以 `[`/`{` 开头按内联 JSON 解析，否则按文件路径读取。"""
    if not isinstance(value, str) or not value.strip():
        raise EdUsageError(f"缺少 {label}")
    stripped = value.strip()
    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            return json.loads(stripped)
        except ValueError as exc:
            raise EdInvalidInputError(f"{label} 内联 JSON 无法解析: {exc}")
    text = _ed_read_input_text(stripped, label)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise EdInvalidInputError(f"{label} 文件不是合法 JSON: {stripped} ({exc})")


def _ed_entry_from_item(
    item,
    *,
    default_key=None,
    default_origin="user_direct",
    default_updated_at=None,
    base=None,
    allow_key=True,
):
    """由载荷条目构造规范化 `EdEntry`（`base` 给出时按字段继承，否则套用默认值）。"""
    if not isinstance(item, dict):
        raise EdInvalidInputError(f"entry 载荷必须是 JSON 对象: {item!r}")
    unknown = sorted(set(item) - _ED_ENTRY_PAYLOAD_KEYS)
    if unknown:
        raise EdInvalidInputError(f"entry 载荷含未知字段: {unknown}")
    if "key" in item and not allow_key:
        raise EdInvalidInputError("该载荷条目不允许覆盖 key 字段")
    key = item.get("key", default_key)
    if key is None and base is not None:
        key = base.key
    if key is None:
        raise EdInvalidInputError("entry 载荷缺少 key")

    def pick(name, fallback):
        return item[name] if name in item else fallback

    if base is not None:
        entry = EdEntry(
            key=key,
            updated_at=pick("updated_at", base.updated_at),
            when=pick("when", base.when),
            source=pick("source", base.source),
            origin=pick("origin", base.origin),
            sensitivity=pick("sensitivity", base.sensitivity),
            status=pick("status", base.status),
            freshness=pick("freshness", base.freshness),
            valid_until=pick("valid_until", base.valid_until),
            body=pick("body", base.body),
        )
    else:
        entry = EdEntry(
            key=key,
            updated_at=pick("updated_at", default_updated_at or ed_today()),
            when=pick("when", ""),
            source=pick("source", "stated"),
            origin=pick("origin", default_origin),
            sensitivity=pick("sensitivity", "normal"),
            status=pick("status", "active"),
            freshness=pick("freshness", "evergreen"),
            valid_until=pick("valid_until", "none"),
            body=pick("body", ""),
        )
    return validate_entry(entry)


def _ed_check_payload_identity(payload: dict, doc_id: str, kind: str) -> None:
    if "id" in payload and payload["id"] != doc_id:
        raise EdInvalidInputError(
            f"载荷 id 与命令行 doc_id 不一致: {payload['id']!r} != {doc_id!r}"
        )
    if "kind" in payload and payload["kind"] != kind:
        raise EdInvalidInputError(
            f"载荷 kind 与目标类型不一致: {payload['kind']!r} != {kind!r}"
        )


def _ed_payload_reason(payload: dict, default_reason: str) -> str:
    reason = payload.get("reason", default_reason)
    if not isinstance(reason, str) or not reason.strip():
        raise EdInvalidInputError(f"载荷 reason 必须是非空字符串: {reason!r}")
    if "\n" in reason or "\r" in reason:
        raise EdInvalidInputError("载荷 reason 必须是单行文本")
    return reason


def _ed_apply_doc_fields(working, payload, *, scalar_fields, list_fields):
    updates = {}
    for field_name in scalar_fields:
        if field_name in payload:
            updates[field_name] = payload[field_name]
    if "updated_at" not in updates:
        updates["updated_at"] = ed_today()
    for field_name in list_fields:
        if field_name in payload:
            value = payload[field_name]
            updates[field_name] = list(value) if isinstance(value, list) else value
    return replace(working, **updates)


def _ed_resolve_doc_kind(store: EdStore, doc_id: str, explicit) -> str:
    entity_exists = (store.entities_dir / f"{doc_id}.md").is_file()
    lesson_exists = (store.lessons_dir / f"{doc_id}.md").is_file()
    if explicit:
        if explicit not in ("entity", "lesson"):
            raise EdInvalidInputError(f"--kind 只允许 entity/lesson: {explicit!r}")
        return explicit
    if entity_exists and lesson_exists:
        raise EdInvalidInputError(
            f"doc_id {doc_id} 同时存在于 entities 与 lessons，请用 --kind 指定"
        )
    if entity_exists:
        return "entity"
    if lesson_exists:
        return "lesson"
    raise EdInvalidInputError(f"新文档 upsert 需要 --kind entity|lesson: {doc_id}")


def _ed_content_origin(origin: str) -> str:
    """内容构造期的默认 origin：非法/恒拒操作 origin 由守卫 ORIGIN 统一拒绝。"""
    return origin if origin in ED_ALLOWED_ORIGINS else "user_direct"


def _ed_prepare_entity_change(
    store: EdStore, doc_id: str, payload: dict, *, op: str, origin: str, base_sha
):
    content_origin = _ed_content_origin(origin)
    path = entity_doc_path(store, doc_id)
    exists = path.is_file()
    if exists:
        doc = read_entity_doc(store, doc_id)
    else:
        if op == "patch":
            raise EdNotFoundError(f"entity 文档不存在: {doc_id}")
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            raise EdInvalidInputError("新建 entity 载荷必须提供非空 title")
        doc = EdEntityDoc(id=doc_id, title=title, updated_at=ed_today())
    _ed_check_payload_identity(payload, doc_id, "entity")
    unknown = sorted(set(payload) - _ED_ENTITY_PAYLOAD_KEYS)
    if unknown:
        raise EdInvalidInputError(f"entity 载荷含未知字段: {unknown}")
    reason = _ed_payload_reason(payload, f"{op} replace")
    entries = payload.get("entries", [])
    if not isinstance(entries, list):
        raise EdInvalidInputError("载荷 entries 必须是列表")
    working = doc
    touched = []
    for item in entries:
        if not isinstance(item, dict):
            raise EdInvalidInputError(f"entry 载荷必须是 JSON 对象: {item!r}")
        base = None
        if op == "patch":
            raw_key = item.get("key")
            raw_when = item.get("when", "")
            if isinstance(raw_key, str) and isinstance(raw_when, str):
                norm_key = validate_key(raw_key)
                norm_when = normalize_when(raw_when)
                for existing in working.active:
                    if existing.key == norm_key and existing.when == norm_when:
                        base = existing
                        break
        entry = _ed_entry_from_item(
            item, default_origin=content_origin, base=base
        )
        working = apply_entry_change(working, entry, reason)
        touched.append({"key": entry.key, "when": entry.when})
    working = _ed_apply_doc_fields(
        working,
        payload,
        scalar_fields=_ED_ENTITY_SCALAR_FIELDS,
        list_fields=_ED_ENTITY_LIST_FIELDS,
    )
    post_text = render_entity_text(working)
    change = EdFileChange(
        relpath=f"entities/{doc_id}.md",
        kind=ED_FILE_KIND_REPLACE if exists else ED_FILE_KIND_CREATE,
        expected_sha=base_sha if exists else None,
        post_text=post_text,
    )
    meta = {
        "doc_id": doc_id,
        "kind": "entity",
        "created": not exists,
        "touched_entries": touched,
    }
    return change, meta


def _ed_prepare_lesson_change(
    store: EdStore, doc_id: str, payload: dict, *, op: str, origin: str, base_sha
):
    content_origin = _ed_content_origin(origin)
    path = lesson_doc_path(store, doc_id)
    exists = path.is_file()
    if exists:
        doc = read_lesson_doc(store, doc_id)
    else:
        if op == "patch":
            raise EdNotFoundError(f"lesson 文档不存在: {doc_id}")
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            raise EdInvalidInputError("新建 lesson 载荷必须提供非空 title")
        domain = payload.get("domain")
        if domain not in _ED_LESSON_DOMAIN_VALUES:
            raise EdInvalidInputError(
                f"新建 lesson 载荷必须提供合法 domain（{'/'.join(_ED_LESSON_DOMAIN_VALUES)}）: {domain!r}"
            )
        doc = EdLesson(
            id=doc_id,
            title=title,
            updated_at=ed_today(),
            domain=domain,
            origin=content_origin,
        )
    _ed_check_payload_identity(payload, doc_id, "lesson")
    unknown = sorted(set(payload) - _ED_LESSON_PAYLOAD_KEYS)
    if unknown:
        raise EdInvalidInputError(f"lesson 载荷含未知字段: {unknown}")
    _ed_payload_reason(payload, f"{op} replace")
    working = _ed_apply_doc_fields(
        doc,
        payload,
        scalar_fields=_ED_LESSON_SCALAR_FIELDS,
        list_fields=_ED_LESSON_LIST_FIELDS,
    )
    post_text = render_lesson_text(working)
    change = EdFileChange(
        relpath=f"lessons/{doc_id}.md",
        kind=ED_FILE_KIND_REPLACE if exists else ED_FILE_KIND_CREATE,
        expected_sha=base_sha if exists else None,
        post_text=post_text,
    )
    meta = {
        "doc_id": doc_id,
        "kind": "lesson",
        "created": not exists,
        "touched_entries": [],
    }
    return change, meta


# ---- 统一写响应信封 ----


def _ed_write_payload(store: EdStore, result: dict, *, command: str, extra=None) -> dict:
    files = []
    for item in result.get("files", []):
        relpath = item["relpath"]
        path = store.root / relpath
        files.append(
            {
                "relpath": relpath,
                "kind": item.get("kind"),
                "file_sha256": file_sha256(path) if path.is_file() else None,
            }
        )
    primary_sha = next(
        (item["file_sha256"] for item in files if item["file_sha256"] is not None),
        None,
    )
    payload = {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "op": result.get("op", command),
        "command": command,
        "store_root": str(store.root),
        "origin": result.get("origin"),
        "file_sha256": primary_sha,
        "files": files,
        "undo_entry_id": result.get("undo_entry_id"),
        "undo_state": result.get("undo_state"),
        "undo_slots_created": 1 if result.get("undo_entry_id") is not None else 0,
        "map_refreshed": bool(result.get("map_refreshed", False)),
    }
    if extra:
        payload.update(extra)
    return payload


# ---- upsert / patch ----


def _ed_cmd_upsert_or_patch(args, op: str):
    store = _ed_cmd_store(args)
    require_initialized(store)
    doc_id = validate_doc_id(args.doc_id)
    payload = _ed_read_json_object(args.from_file, f"{op} payload")
    kind = _ed_resolve_doc_kind(store, doc_id, getattr(args, "kind", None))
    origin = getattr(args, "origin", "user_direct") or "user_direct"
    base_sha = getattr(args, "base_sha", None)
    if kind == "entity":
        change, meta = _ed_prepare_entity_change(
            store, doc_id, payload, op=op, origin=origin, base_sha=base_sha
        )
    else:
        change, meta = _ed_prepare_lesson_change(
            store, doc_id, payload, op=op, origin=origin, base_sha=base_sha
        )
    result = ed_apply_guarded_write(
        store,
        op,
        [change],
        origin=origin,
        base_sha=base_sha,
        no_map_sync=_ed_cmd_no_map_sync(args),
    )
    return _ed_write_payload(store, result, command=op, extra=meta), EXIT_OK


def ed_cmd_upsert(args):
    """`upsert <doc_id> [--kind entity|lesson] --from-file <payload.json> [--base-sha]`。"""
    return _ed_cmd_upsert_or_patch(args, "upsert")


def ed_cmd_patch(args):
    """`patch <doc_id> [--kind entity|lesson] --from-file <payload.json> --base-sha`。"""
    return _ed_cmd_upsert_or_patch(args, "patch")


# ---- signal（F3：0 Markdown 写盘、0 undo 槽位） ----


def ed_signal_observe(
    store: EdStore, topic_key, label, session_id, *, entity_id=None, key=None, today=None
) -> dict:
    """1A 观察窗：锁内维护 60 天 TTL、去重追加 session_id、跨 3 会话 ready_to_promote。"""
    require_initialized(store)
    if not isinstance(topic_key, str) or not topic_key.strip():
        raise EdInvalidInputError(f"topic_key 必须是非空字符串: {topic_key!r}")
    if not isinstance(label, str) or not label.strip():
        raise EdInvalidInputError(f"label 必须是非空字符串: {label!r}")
    if not isinstance(session_id, str) or not session_id.strip():
        raise EdInvalidInputError(f"session_id 必须是非空字符串: {session_id!r}")
    today_str = ed_today() if today is None else ed_validate_date(today, "today")
    with FileLock(ed_lock_path(store)):
        observations = load_observations(store)
        kept = purge_expired_observations(observations, today=today_str)
        expired_removed = len(observations) - len(kept)
        record = None
        for item in kept:
            if item["topic_key"] == topic_key:
                record = dict(item)
                break
        if record is None:
            record = {
                "topic_key": topic_key,
                "label": label,
                "sessions": [session_id],
                "first_seen": today_str,
                "last_seen": today_str,
                "expires_at": observation_expires_at(today_str),
            }
            if entity_id is not None:
                record["entity_id"] = entity_id
            if key is not None:
                record["key"] = key
            kept.append(record)
        else:
            sessions = list(record["sessions"])
            if session_id not in sessions:
                sessions.append(session_id)
            record["label"] = label
            record["sessions"] = sessions
            record["last_seen"] = today_str
            record["expires_at"] = observation_expires_at(record["first_seen"])
            if entity_id is not None:
                record["entity_id"] = entity_id
            if key is not None:
                record["key"] = key
            for idx, item in enumerate(kept):
                if item["topic_key"] == topic_key:
                    kept[idx] = record
                    break
        validated = validate_observations(kept)
        save_observations(store, validated)
        stored = [item for item in validated if item["topic_key"] == topic_key][0]
        return {
            "observation": stored,
            "session_count": len(stored["sessions"]),
            "ready_to_promote": len(stored["sessions"]) >= 3,
            "expired_removed": expired_removed,
        }


def ed_signal_feedback(store: EdStore, lesson_id, kind: str) -> dict:
    """反馈计数（stats.json）：仅原子更新 helpful/harmful 与 last_feedback_at。"""
    require_initialized(store)
    if kind not in ("helpful", "harmful"):
        raise EdInvalidInputError(f"未知反馈类型: {kind!r}")
    lesson_id = validate_doc_id(lesson_id)
    with FileLock(ed_lock_path(store)):
        stats = load_stats(store)
        existing = stats.get(lesson_id) or {
            "helpful": 0,
            "harmful": 0,
            "last_feedback_at": "",
        }
        entry = dict(existing)
        entry[kind] = int(entry.get(kind, 0)) + 1
        entry["last_feedback_at"] = ed_now_iso()
        stats[lesson_id] = entry
        save_stats(store, stats)
    return validate_stat_entry(lesson_id, entry)


def ed_cmd_signal(args):
    """`signal --observe <topic_key> --label <l> --session-id <sid>` 或 `--helpful/--harmful <lesson_id>`。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    observe = getattr(args, "observe", None)
    helpful = getattr(args, "helpful", None)
    harmful = getattr(args, "harmful", None)
    label = getattr(args, "label", None)
    session_id = getattr(args, "session_id", None)
    entity_id = getattr(args, "entity_id", None)
    key = getattr(args, "key", None)
    base_payload = {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "op": "signal",
        "command": "signal",
        "store_root": str(store.root),
        "markdown_sha256_unchanged": True,
        "undo_slots_created": 0,
        "undo_entry_id": None,
        "undo_state": None,
        "map_refreshed": False,
        "file_sha256": None,
    }
    if observe is not None:
        if not isinstance(label, str) or not label.strip():
            raise EdInvalidInputError("signal --observe 需要非空 --label")
        if not isinstance(session_id, str) or not session_id.strip():
            raise EdInvalidInputError("signal --observe 需要非空 --session-id")
        if entity_id is not None:
            validate_doc_id(entity_id)
        if key is not None:
            validate_key(key)
        result = ed_signal_observe(
            store, observe, label, session_id, entity_id=entity_id, key=key
        )
        base_payload.update(
            {
                "mode": "observe",
                "topic_key": observe,
                "observation": result["observation"],
                "session_count": result["session_count"],
                "ready_to_promote": result["ready_to_promote"],
                "expired_removed": result["expired_removed"],
            }
        )
        return base_payload, EXIT_OK
    if label is not None or session_id is not None or entity_id is not None or key is not None:
        raise EdInvalidInputError("--label/--session-id/--entity-id/--key 仅与 --observe 同用")
    lesson_id = helpful if helpful is not None else harmful
    kind = "helpful" if helpful is not None else "harmful"
    stats_entry = ed_signal_feedback(store, lesson_id, kind)
    base_payload.update(
        {
            "mode": kind,
            "lesson_id": validate_doc_id(lesson_id),
            "stats_entry": stats_entry,
        }
    )
    return base_payload, EXIT_OK


# ---- refactor（四类原子重构） ----


def _ed_load_entity_for_refactor(store: EdStore, doc_id: str) -> EdEntityDoc:
    if not (store.entities_dir / f"{doc_id}.md").is_file():
        if (store.lessons_dir / f"{doc_id}.md").is_file():
            raise EdInvalidInputError(f"refactor 仅支持 entity 文档: {doc_id}")
        raise EdNotFoundError(f"entity 文档不存在: {doc_id}")
    return read_entity_doc(store, doc_id)


def _ed_select_key_entry(doc: EdEntityDoc, key: str, when_flag=None) -> EdEntry:
    key = validate_key(key)
    candidates = [entry for entry in doc.active if entry.key == key]
    if when_flag is not None:
        target_when = normalize_when(when_flag)
        matched = [entry for entry in candidates if entry.when == target_when]
        if not matched:
            raise EdNotFoundError(
                f"entity {doc.id} 不存在条目 key={key} when={target_when!r}"
            )
        return matched[0]
    if not candidates:
        raise EdNotFoundError(f"entity {doc.id} 不存在条目 key={key}")
    defaults = [entry for entry in candidates if entry.when == ""]
    if defaults:
        return defaults[0]
    if len(candidates) == 1:
        return candidates[0]
    raise EdInvalidInputError(
        f"entity {doc.id} 的 key={key} 存在多个 when 变体，请用 --when 指定"
    )


def _ed_union_preserve_order(*lists) -> list:
    out = []
    seen = set()
    for values in lists:
        for value in values:
            if value not in seen:
                seen.add(value)
                out.append(value)
    return out


def _ed_merge_entry_into_active(entry: EdEntry, active: list, history: list, reason: str):
    """把 `entry` 并入 active：同 `(key, when)` 冲突时较新 updated_at 胜，平手保留现有。"""
    for idx, existing in enumerate(active):
        if existing.key == entry.key and existing.when == entry.when:
            if entry.updated_at > existing.updated_at:
                history.append(history_record_from_entry(existing, reason))
                active[idx] = entry
            else:
                history.append(history_record_from_entry(entry, reason))
            return
    active.append(entry)


def _ed_refactor_split_key(store: EdStore, args, origin: str, no_map_sync: bool) -> dict:
    doc_id = validate_doc_id(args.doc_id)
    doc = _ed_load_entity_for_refactor(store, doc_id)
    key = validate_key(args.key)
    variants = _ed_read_json_or_file(args.into, "split-key --into")
    if not isinstance(variants, list) or not variants:
        raise EdInvalidInputError(
            "split-key --into 必须是非空 JSON 列表 [{when, body, ...fields}]"
        )
    selected = _ed_select_key_entry(doc, key, getattr(args, "when", None))
    reason = "refactor split-key"
    working = replace(
        doc,
        active=[entry for entry in doc.active if entry is not selected],
        history=list(doc.history) + [history_record_from_entry(selected, reason)],
        updated_at=ed_today(),
    )
    surviving_pairs = {
        (entry.key, entry.when) for entry in doc.active if entry is not selected
    }
    seen_pairs = set()
    for item in variants:
        entry = _ed_entry_from_item(
            item,
            default_key=key,
            default_origin=selected.origin,
            base=selected,
            allow_key=False,
        )
        pair = (entry.key, entry.when)
        if pair in seen_pairs:
            raise EdInvalidInputError(f"split-key 变体存在重复 (key, when): {pair!r}")
        if pair in surviving_pairs:
            raise EdInvalidInputError(
                f"split-key 变体与既有活跃条目冲突 (key, when): {pair!r}"
            )
        seen_pairs.add(pair)
        working = apply_entry_change(working, entry, reason)
    change = EdFileChange(
        relpath=f"entities/{doc_id}.md",
        kind=ED_FILE_KIND_REPLACE,
        expected_sha=args.base_sha,
        post_text=render_entity_text(working),
    )
    result = ed_apply_guarded_write(
        store,
        "refactor:split-key",
        [change],
        origin=origin,
        base_sha=args.base_sha,
        no_map_sync=no_map_sync,
    )
    extra = {
        "refactor_op": "split-key",
        "doc_id": doc_id,
        "key": key,
        "variants": [
            {"key": k, "when": w} for k, w in sorted(seen_pairs)
        ],
    }
    return _ed_write_payload(store, result, command="refactor", extra=extra)


def _ed_refactor_merge_keys(store: EdStore, args, origin: str, no_map_sync: bool) -> dict:
    doc_id = validate_doc_id(args.doc_id)
    doc = _ed_load_entity_for_refactor(store, doc_id)
    key_a = validate_key(args.key_a)
    key_b = validate_key(args.key_b)
    if key_a == key_b:
        raise EdInvalidInputError(f"merge-keys 的 key_a 与 key_b 不能相同: {key_a}")
    active = list(doc.active)
    if not any(entry.key == key_b for entry in active):
        raise EdNotFoundError(f"entity {doc_id} 不存在活跃条目 key={key_b}")
    reason = "refactor merge-keys"
    a_index = {}
    for idx, entry in enumerate(active):
        if entry.key == key_a and entry.when not in a_index:
            a_index[entry.when] = idx
    new_active = list(active)
    new_history = list(doc.history)
    drop_indices = set()
    for idx, entry in enumerate(active):
        if entry.key != key_b:
            continue
        conflict_idx = a_index.get(entry.when)
        if conflict_idx is None:
            renamed = replace(entry, key=key_a)
            new_active[idx] = renamed
            a_index[entry.when] = idx
            continue
        survivor = new_active[conflict_idx]
        if entry.updated_at > survivor.updated_at:
            new_history.append(history_record_from_entry(survivor, reason))
            new_active[conflict_idx] = replace(entry, key=key_a)
        else:
            new_history.append(history_record_from_entry(entry, reason))
        drop_indices.add(idx)
    if drop_indices:
        new_active = [
            entry for index, entry in enumerate(new_active) if index not in drop_indices
        ]
    working = replace(
        doc, active=new_active, history=new_history, updated_at=ed_today()
    )
    change = EdFileChange(
        relpath=f"entities/{doc_id}.md",
        kind=ED_FILE_KIND_REPLACE,
        expected_sha=args.base_sha,
        post_text=render_entity_text(working),
    )
    result = ed_apply_guarded_write(
        store,
        "refactor:merge-keys",
        [change],
        origin=origin,
        base_sha=args.base_sha,
        no_map_sync=no_map_sync,
    )
    extra = {
        "refactor_op": "merge-keys",
        "doc_id": doc_id,
        "key_survivor": key_a,
        "key_merged": key_b,
    }
    return _ed_write_payload(store, result, command="refactor", extra=extra)


def _ed_refactor_move_key(store: EdStore, args, origin: str, no_map_sync: bool) -> dict:
    src_id = validate_doc_id(args.src_doc_id)
    dst_id = validate_doc_id(args.to_doc_id)
    if src_id == dst_id:
        raise EdInvalidInputError("move-key 的源与目标文档不能相同")
    key = validate_key(args.key)
    src = _ed_load_entity_for_refactor(store, src_id)
    dst = _ed_load_entity_for_refactor(store, dst_id)
    moved = [entry for entry in src.active if entry.key == key]
    if not moved:
        raise EdNotFoundError(f"entity {src_id} 不存在活跃条目 key={key}")
    reason = f"refactor move-key from {src_id}"
    src_new = replace(
        src,
        active=[entry for entry in src.active if entry.key != key],
        updated_at=ed_today(),
    )
    dst_active = list(dst.active)
    dst_history = list(dst.history)
    for entry in moved:
        _ed_merge_entry_into_active(entry, dst_active, dst_history, reason)
    dst_new = replace(
        dst, active=dst_active, history=dst_history, updated_at=ed_today()
    )
    changes = [
        EdFileChange(
            relpath=f"entities/{src_id}.md",
            kind=ED_FILE_KIND_REPLACE,
            expected_sha=args.base_sha,
            post_text=render_entity_text(src_new),
        ),
        EdFileChange(
            relpath=f"entities/{dst_id}.md",
            kind=ED_FILE_KIND_REPLACE,
            expected_sha=args.dst_base_sha,
            post_text=render_entity_text(dst_new),
        ),
    ]
    result = ed_apply_guarded_write(
        store,
        "refactor:move-key",
        changes,
        origin=origin,
        base_sha=None,
        no_map_sync=no_map_sync,
    )
    extra = {
        "refactor_op": "move-key",
        "doc_id": src_id,
        "dst_doc_id": dst_id,
        "key": key,
        "moved_whens": [entry.when for entry in moved],
    }
    return _ed_write_payload(store, result, command="refactor", extra=extra)


def _ed_refactor_merge_entity(store: EdStore, args, origin: str, no_map_sync: bool) -> dict:
    src_id = validate_doc_id(args.src_doc_id)
    dst_id = validate_doc_id(args.into_doc_id)
    if src_id == dst_id:
        raise EdInvalidInputError("merge-entity 的源与目标文档不能相同")
    src = _ed_load_entity_for_refactor(store, src_id)
    dst = _ed_load_entity_for_refactor(store, dst_id)
    reason = f"refactor merge-entity from {src_id}"
    dst_active = list(dst.active)
    dst_history = list(dst.history)
    for entry in src.active:
        _ed_merge_entry_into_active(entry, dst_active, dst_history, reason)
    dst_history.extend(src.history)
    sensitivity = (
        "private" if "private" in (src.sensitivity, dst.sensitivity) else "normal"
    )
    dst_new = replace(
        dst,
        aliases=_ed_union_preserve_order(dst.aliases, src.aliases),
        scopes=_ed_union_preserve_order(dst.scopes, src.scopes),
        legacy_ids=_ed_union_preserve_order(dst.legacy_ids, src.legacy_ids),
        sensitivity=sensitivity,
        active=dst_active,
        history=dst_history,
        updated_at=ed_today(),
    )
    changes = [
        EdFileChange(
            relpath=f"entities/{dst_id}.md",
            kind=ED_FILE_KIND_REPLACE,
            expected_sha=args.dst_base_sha,
            post_text=render_entity_text(dst_new),
        ),
        EdFileChange(
            relpath=f"entities/{src_id}.md",
            kind=ED_FILE_KIND_DELETE,
            expected_sha=args.base_sha,
        ),
    ]
    result = ed_apply_guarded_write(
        store,
        "refactor:merge-entity",
        changes,
        origin=origin,
        base_sha=None,
        no_map_sync=no_map_sync,
    )
    extra = {
        "refactor_op": "merge-entity",
        "doc_id": src_id,
        "dst_doc_id": dst_id,
        "merged_from": src_id,
        "merged_into": dst_id,
    }
    return _ed_write_payload(store, result, command="refactor", extra=extra)


def ed_cmd_refactor(args):
    """`refactor split-key|merge-keys|move-key|merge-entity`（四类原子可撤销重构）。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    origin = getattr(args, "origin", "user_direct") or "user_direct"
    no_map_sync = _ed_cmd_no_map_sync(args)
    op = getattr(args, "refactor_command", None)
    if op == "split-key":
        return _ed_refactor_split_key(store, args, origin, no_map_sync), EXIT_OK
    if op == "merge-keys":
        return _ed_refactor_merge_keys(store, args, origin, no_map_sync), EXIT_OK
    if op == "move-key":
        return _ed_refactor_move_key(store, args, origin, no_map_sync), EXIT_OK
    if op == "merge-entity":
        return _ed_refactor_merge_entity(store, args, origin, no_map_sync), EXIT_OK
    raise EdInvalidInputError(f"未知 refactor 子操作: {op!r}")


# ---- retire ----


def ed_cmd_retire(args):
    """`retire <doc_id> [--key <key>] --base-sha <sha>`：entity→archived / lesson→retired。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    doc_id = validate_doc_id(args.doc_id)
    origin = getattr(args, "origin", "user_direct") or "user_direct"
    base_sha = args.base_sha
    key = getattr(args, "key", None)
    when_flag = getattr(args, "when", None)
    entity_path = entity_doc_path(store, doc_id)
    lesson_path = lesson_doc_path(store, doc_id)
    if entity_path.is_file():
        kind = "entity"
        doc = read_entity_doc(store, doc_id)
        if key is None:
            if when_flag is not None:
                raise EdInvalidInputError("--when 仅与 --key 同用")
            new_doc = replace(doc, status="archived", updated_at=ed_today())
            new_status = "archived"
            retired_entry = None
        else:
            selected = _ed_select_key_entry(doc, key, when_flag)
            new_doc = replace(
                doc,
                active=[entry for entry in doc.active if entry is not selected],
                history=list(doc.history)
                + [history_record_from_entry(selected, "retire")],
                updated_at=ed_today(),
            )
            new_status = doc.status
            retired_entry = {"key": selected.key, "when": selected.when}
        change = EdFileChange(
            relpath=f"entities/{doc_id}.md",
            kind=ED_FILE_KIND_REPLACE,
            expected_sha=base_sha,
            post_text=render_entity_text(new_doc),
        )
    elif lesson_path.is_file():
        kind = "lesson"
        if key is not None:
            raise EdInvalidInputError(
                "lesson 不支持 --key 退场（仅 entity 支持单条目退场）"
            )
        if when_flag is not None:
            raise EdInvalidInputError("--when 仅与 --key 同用")
        doc = read_lesson_doc(store, doc_id)
        new_doc = replace(doc, status="retired", updated_at=ed_today())
        new_status = "retired"
        retired_entry = None
        change = EdFileChange(
            relpath=f"lessons/{doc_id}.md",
            kind=ED_FILE_KIND_REPLACE,
            expected_sha=base_sha,
            post_text=render_lesson_text(new_doc),
        )
    else:
        raise EdNotFoundError(f"文档不存在: {doc_id}")
    result = ed_apply_guarded_write(
        store,
        "retire",
        [change],
        origin=origin,
        base_sha=base_sha,
        no_map_sync=_ed_cmd_no_map_sync(args),
    )
    extra = {
        "doc_id": doc_id,
        "kind": kind,
        "new_status": new_status,
        "retired_entry": retired_entry,
    }
    return _ed_write_payload(store, result, command="retire", extra=extra), EXIT_OK


# ---- purge（F4：--dry-run → --yes --plan-token → --resume） ----


def ed_cmd_purge(args):
    """`purge <doc_id> [--key <key>]` / `purge --observation <topic_key>`。"""
    store = _ed_cmd_store(args)
    dry_run = bool(getattr(args, "dry_run", False))
    yes = bool(getattr(args, "yes", False))
    resume = bool(getattr(args, "resume", False))
    plan_token = getattr(args, "plan_token", None)
    target = getattr(args, "target", None)
    key = getattr(args, "key", None)
    observation = getattr(args, "observation", None)
    no_map_sync = _ed_cmd_no_map_sync(args)
    base_payload = {
        "command": "purge",
        "op": "purge",
        "store_root": str(store.root),
        "undo_entry_id": None,
        "undo_state": None,
        "undo_slots_created": 0,
        "file_sha256": None,
        "files": [],
    }
    if resume:
        if dry_run or yes or plan_token is not None:
            raise EdUsageError(
                "purge --resume 与 --dry-run/--yes/--plan-token 互斥"
            )
        require_initialized(store)
        with FileLock(ed_lock_path(store)):
            ed_guard_rollback_pending(store)
            result = ed_purge_resume(
                store, lock_already_held=True, no_map_sync=no_map_sync
            )
        payload = dict(result)
        payload.update(base_payload)
        payload["map_refreshed"] = not no_map_sync
        return payload, EXIT_OK
    if dry_run:
        if yes or plan_token is not None:
            raise EdUsageError("purge --dry-run 与 --yes/--plan-token 互斥")
        require_initialized(store)
        plan = ed_purge_dry_run(store, target, key=key, observation=observation)
        payload = dict(plan)
        payload.update(base_payload)
        payload["dry_run"] = True
        payload["map_refreshed"] = False
        return payload, EXIT_OK
    if not yes or not plan_token:
        raise EdUsageError(
            "purge 执行需要 --yes --plan-token <tok>（先 --dry-run 获取 plan_token）"
        )
    require_initialized(store)
    ed_guard_rollback_pending(store)
    plan = ed_purge_dry_run(store, target, key=key, observation=observation)
    with FileLock(ed_lock_path(store)):
        ed_guard_rollback_pending(store)
        result = ed_purge_execute(
            store,
            plan,
            plan_token,
            lock_already_held=True,
            no_map_sync=no_map_sync,
        )
    files = []
    for relpath in result.get("affected_relpaths", []):
        if relpath.startswith("entities/") or relpath.startswith("lessons/"):
            path = store.root / relpath
            files.append(
                {
                    "relpath": relpath,
                    "kind": "delete",
                    "file_sha256": file_sha256(path) if path.is_file() else None,
                }
            )
    payload = dict(result)
    payload.update(base_payload)
    payload["dry_run"] = False
    payload["map_refreshed"] = not no_map_sync
    payload["files"] = files
    payload["file_sha256"] = files[0]["file_sha256"] if files else None
    return payload, EXIT_OK


# ---- undo ----


def ed_cmd_undo(args):
    """`undo` 应用最新 committed 条目；`undo --discard-pending [--yes]` 预览/丢弃 pending。"""
    discard_pending = bool(getattr(args, "discard_pending", False))
    yes = bool(getattr(args, "yes", False))
    if yes and not discard_pending:
        raise EdUsageError("undo --yes 仅与 --discard-pending 同用")
    store = _ed_cmd_store(args)
    require_initialized(store)
    no_map_sync = _ed_cmd_no_map_sync(args)
    if discard_pending:
        result = ed_undo_discard_pending(store, yes=yes)
        payload = dict(result)
        payload.update(
            {
                "command": "undo",
                "op": "undo",
                "store_root": str(store.root),
                "undo_entry_id": result.get("entry_id"),
                "undo_state": "discarded" if yes else "pending",
                "undo_slots_created": 0,
                "map_refreshed": False,
                "file_sha256": None,
            }
        )
        if not yes:
            payload["status"] = "USAGE_ERROR"
            payload["consent_required"] = True
            payload["discarded"] = False
            payload["hint"] = (
                "需要显式 --yes 才会放弃该 pending 条目；当前 0 磁盘变更"
            )
            return payload, EXIT_USAGE_ERROR
        payload["status"] = "OK"
        return payload, EXIT_OK
    result = ed_undo_apply_latest(store, no_map_sync=no_map_sync)
    files = []
    for item in result.get("files", []):
        relpath = item["relpath"]
        path = store.root / relpath
        files.append(
            {
                "relpath": relpath,
                "kind": item.get("action"),
                "file_sha256": file_sha256(path) if path.is_file() else None,
            }
        )
    primary_sha = next(
        (item["file_sha256"] for item in files if item["file_sha256"] is not None),
        None,
    )
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "op": "undo",
        "command": "undo",
        "store_root": str(store.root),
        "entry_id": result.get("entry_id"),
        "undone_op": result.get("op"),
        "resolved": result.get("resolved", []),
        "undo_entry_id": result.get("entry_id"),
        "undo_state": "applied",
        "undo_slots_created": 0,
        "map_refreshed": bool(result.get("map_refreshed", False)),
        "file_sha256": primary_sha,
        "files": files,
    }, EXIT_OK


# ---- 人类模式格式化（写命令） ----


def _ed_format_write_human(payload: dict) -> list:
    lines = [f"状态: {payload.get('status', 'OK')}"]
    if payload.get("command"):
        lines.append(f"命令: {payload.get('command')}")
    if payload.get("refactor_op"):
        lines.append(f"重构: {payload.get('refactor_op')}")
    if payload.get("mode"):
        lines.append(f"模式: {payload.get('mode')}")
    if payload.get("op"):
        lines.append(f"操作: {payload.get('op')}")
    if payload.get("doc_id") is not None:
        kind = payload.get("kind")
        prefix = f"{kind}:" if kind in ("entity", "lesson") else ""
        lines.append(f"文档: {prefix}{payload.get('doc_id')}")
    if payload.get("dst_doc_id"):
        lines.append(f"目标文档: {payload.get('dst_doc_id')}")
    if payload.get("topic_key"):
        lines.append(f"观察主题: {payload.get('topic_key')}")
        lines.append(f"会话数: {payload.get('session_count', 0)}")
        lines.append(f"可转正: {_ed_yes_no(payload.get('ready_to_promote'))}")
        lines.append(f"过期清理: {payload.get('expired_removed', 0)}")
    if payload.get("lesson_id"):
        lines.append(f"课程: {payload.get('lesson_id')}")
        stats_entry = payload.get("stats_entry") or {}
        lines.append(
            f"统计: helpful={stats_entry.get('helpful', 0)} "
            f"harmful={stats_entry.get('harmful', 0)}"
        )
    if payload.get("new_status") is not None:
        lines.append(f"新状态: {payload.get('new_status')}")
    retired_entry = payload.get("retired_entry")
    if isinstance(retired_entry, dict):
        lines.append(
            f"退场条目: [{retired_entry.get('key')}] "
            f"when={retired_entry.get('when') or '（默认）'}"
        )
    if payload.get("plan_token"):
        lines.append(f"plan_token: {payload.get('plan_token')}")
    if payload.get("dry_run") is not None:
        lines.append(f"干跑: {_ed_yes_no(payload.get('dry_run'))}")
    if payload.get("target"):
        lines.append(
            f"目标: {json.dumps(payload.get('target'), ensure_ascii=False, sort_keys=True)}"
        )
    if payload.get("scrub_observation_keys"):
        lines.append("清理观察键: " + ", ".join(payload["scrub_observation_keys"]))
    if payload.get("scrub_stat_lesson_ids"):
        lines.append("清理统计键: " + ", ".join(payload["scrub_stat_lesson_ids"]))
    if payload.get("affected_relpaths"):
        lines.append("受影响文件: " + ", ".join(payload["affected_relpaths"]))
    if payload.get("purged") is not None:
        lines.append(f"已抹除: {_ed_yes_no(payload.get('purged'))}")
    if payload.get("resumed") is not None:
        lines.append(f"续跑: {_ed_yes_no(payload.get('resumed'))}")
    if payload.get("command") == "purge" and payload.get("clean") is not None:
        lines.append(f"清净: {_ed_yes_no(payload.get('clean'))}")
    if payload.get("discarded") is not None:
        lines.append(f"已丢弃 pending: {_ed_yes_no(payload.get('discarded'))}")
    if payload.get("consent_required") is not None:
        lines.append(f"需要确认: {_ed_yes_no(payload.get('consent_required'))}")
    if payload.get("hint"):
        lines.extend(_fold_line(f"提示: {payload.get('hint')}"))
    if payload.get("entry_id"):
        lines.append(f"undo 条目: {payload.get('entry_id')}")
    if payload.get("undone_op"):
        lines.append(f"撤销操作: {payload.get('undone_op')}")
    sha = payload.get("file_sha256")
    if sha is not None:
        lines.append(f"file_sha256: {sha}")
    files = payload.get("files") or []
    if files:
        lines.append(f"文件（{len(files)}）:")
        for item in files:
            if "match" in item:
                lines.append(
                    f"  - {item.get('relpath')} match={item.get('match')} "
                    f"live={item.get('live_sha256')} "
                    f"pre={item.get('pre_sha')} "
                    f"post={item.get('intended_post_sha')}"
                )
            else:
                lines.append(
                    f"  - {item.get('relpath')} [{item.get('kind')}] "
                    f"file_sha256={item.get('file_sha256')}"
                )
    lines.append(
        f"undo 状态: {payload.get('undo_state') or '无'}"
        f"（新建槽位 {payload.get('undo_slots_created', 0)}）"
    )
    lines.append(f"地图刷新: {_ed_yes_no(payload.get('map_refreshed'))}")
    if payload.get("markdown_sha256_unchanged") is not None:
        lines.append(
            f"Markdown 未变更: {_ed_yes_no(payload.get('markdown_sha256_unchanged'))}"
        )
    return lines


_HUMAN_FORMATTERS.update(
    {
        "upsert": _ed_format_write_human,
        "patch": _ed_format_write_human,
        "signal": _ed_format_write_human,
        "refactor": _ed_format_write_human,
        "retire": _ed_format_write_human,
        "purge": _ed_format_write_human,
        "undo": _ed_format_write_human,
        "migrate-janus": _ed_format_migrate_human,
    }
)
