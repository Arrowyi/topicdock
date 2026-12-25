# ===================== ed L6: 只读 CLI 命令实现（MS5：init/index/doctor/map/list/show/keys/search） =====================
# 所有读命令经 `ed_prepare_read`（由引擎读原语内部调用）完成漂移追赶；`--no-map-sync`
# 透传抑制绑定 2B 地图刷新。JSON 模式统一 `schema_version: 1` 信封；错误以结构化
# `{"schema_version": 1, "error": {"kind": ..., "exit_code": N}}` 输出到 stdout（与 knowledgedock
# 一致：命令输出统一走 stdout，argparse 用法错误仍走 stderr + exit 2）。

ED_HOOK_DEBUG_FILENAME = "hook-debug.jsonl"

_ED_ERROR_KINDS = {
    EXIT_USAGE_ERROR: "USAGE_ERROR",
    EXIT_UNINITIALIZED_STORE: "UNINITIALIZED_STORE",
    EXIT_STALE_BASE: "STALE_BASE",
    EXIT_NOT_FOUND: "NOT_FOUND",
    EXIT_SCHEMA_VERSION: "SCHEMA_VERSION",
    EXIT_INVALID_INPUT: "INVALID_INPUT",
}


# ---- 命令指针 / 参数小助手 ----


def _ed_cmd_store(args) -> EdStore:
    return resolve_store(explicit_dir=getattr(args, "store_dir", None))


def _ed_cmd_no_map_sync(args) -> bool:
    return bool(getattr(args, "no_map_sync", False))


def _ed_cmd_include_private(args) -> bool:
    return bool(getattr(args, "include_private", False))


def _ed_cmd_include_archived(args) -> bool:
    return bool(getattr(args, "include_archived", False))


def _ed_attach_authority_fields(payload: dict) -> dict:
    """show/search 固定附带权威顺位横幅字段（顶层字段 + 既有 banner）。"""
    banner = ed_authority_banner()
    payload["epistemic_role"] = ED_EPISTEMIC_ROLE
    payload["authority_order"] = ED_AUTHORITY_ORDER
    payload["draft_warning"] = ED_EXTERNAL_DRAFT_WARNING
    payload["banner"] = banner
    return payload


# ---- 错误信封 ----


def ed_error_envelope(exc) -> dict:
    """把 ed 异常映射为 `schema_version: 1` 结构化错误信封（含退出码）。"""
    code = ed_exit_code_for(exc)
    kind = _ED_ERROR_KINDS.get(code, "ERROR")
    message = str(exc) or type(exc).__name__
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": kind,
        "error": {
            "kind": kind,
            "exit_code": code,
            "message": message,
        },
    }


def ed_usage_error_envelope(message: str) -> dict:
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "USAGE_ERROR",
        "error": {
            "kind": "USAGE_ERROR",
            "exit_code": EXIT_USAGE_ERROR,
            "message": str(message),
        },
    }


def ed_format_error_human(kind: str, code: int, message: str) -> str:
    lines = [f"experiencedock: 错误（{kind}，退出码 {code}）"]
    for text_line in str(message).splitlines() or [""]:
        lines.extend(_fold_line("  " + text_line))
    return "\n".join(lines)


# ---- 8 个只读子命令 ----


def ed_cmd_init(args):
    """`init [--scope global|local] [--path <dir>] [--store-dir <dir>]`（幂等）。"""
    scope = getattr(args, "scope", None)
    path = getattr(args, "path", None)
    explicit = getattr(args, "store_dir", None)
    if scope is None and path is None:
        # 无 scope/path：探测现有 store（缺失标记 → exit 3；标记损坏/版本不符按契约报错）
        store = resolve_store(explicit_dir=explicit)
        if not store.marker_path.exists():
            raise EdUninitializedStoreError(
                f"ExperienceDock store 未初始化（缺少 {store.marker_path}）；"
                "请先运行 experiencedock init --scope global|local"
            )
        require_initialized(store)
        return {
            "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
            "status": "OK",
            "store_root": str(store.root),
            "source": store.source,
            "probed": True,
        }, EXIT_OK
    if scope is None:
        raise EdInvalidInputError("--path 需要 --scope global|local 明确初始化范围")
    store, created = init_store(scope=scope, path=path, store_dir=explicit)
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "source": store.source,
        "created": created,
        "already_initialized": not created,
        "probed": False,
    }, EXIT_OK


def ed_cmd_index(args):
    """`index [--rebuild]`：同步或冷重建派生 SQLite 索引（受 --no-map-sync 约束）。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    no_map_sync = _ed_cmd_no_map_sync(args)
    if getattr(args, "rebuild", False):
        result = ed_index_rebuild(store, no_map_sync=no_map_sync)
    else:
        with FileLock(ed_lock_path(store)):
            result = ed_sync_index_locked(store, rebuild=False)
            if not no_map_sync:
                ed_call_map_refresh(store, "index_sync")
            result["map_refreshed"] = not no_map_sync
    payload = {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "mode": result.get("mode", "incremental"),
        "counts": result.get("counts", {}),
        "map_refreshed": bool(result.get("map_refreshed", False)),
    }
    return payload, EXIT_OK


def _ed_read_hook_debug(path: Path) -> dict:
    """只读原样读取 hook-debug.jsonl（绝不回写/裁剪/重排）。"""
    info = {
        "path": str(path),
        "exists": False,
        "lines": [],
        "line_count": 0,
        "note": "",
    }
    try:
        if not path.is_file():
            info["note"] = (
                "暂无钩子调试记录（设置 EXPERIENCEDOCK_HOOK_DEBUG=1 复现一次后再查看）"
            )
            return info
        raw_bytes = path.read_bytes()
    except OSError as exc:
        info["note"] = f"无法读取钩子调试日志: {exc}"
        return info
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    info["exists"] = True
    info["lines"] = lines
    info["line_count"] = len(lines)
    info["raw"] = text
    return info


def ed_cmd_doctor(args):
    """`doctor [--hook-debug] [--resume-purge]`：只读体检（仅 --resume-purge 续跑 purge）。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    no_map_sync = _ed_cmd_no_map_sync(args)
    marker = _ed_read_marker(store.marker_path) or {}
    resume_result = None
    if getattr(args, "resume_purge", False):
        with FileLock(ed_lock_path(store)):
            ed_guard_rollback_pending(store)
            resume_result = ed_purge_resume(
                store, lock_already_held=True, no_map_sync=no_map_sync
            )
    index_status = ed_existing_schema_status(store.db_path)
    drift = ed_detect_doc_drift(store)
    interrupted = ed_interrupted_ops(store)
    pending_undo = list(interrupted.get("pending_undo") or [])
    purge_pending = bool(interrupted.get("purge_pending", False))
    rollback_pending = bool(interrupted.get("rollback_pending", False))
    review_due = ed_collect_review_due(store, read_only=True)
    clean = not (drift or pending_undo or purge_pending or rollback_pending)
    payload = {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "store_root": str(store.root),
        "store_schema_version": marker.get(
            "schema_version", EXPERIENCEDOCK_SCHEMA_VERSION
        ),
        "index_schema_version": ED_INDEX_SCHEMA_VERSION,
        "index_status": index_status,
        "index_present": index_status == "OK",
        "drift": drift,
        "drift_count": len(drift),
        "pending_undo": pending_undo,
        "purge_pending": purge_pending,
        "rollback_pending": rollback_pending,
        "interrupted_ops": interrupted,
        "review_due": review_due,
        "review_due_count": len(review_due),
        "clean": clean,
    }
    if resume_result is not None:
        payload["resume_purge"] = resume_result
    if getattr(args, "hook_debug", False):
        payload["hook_debug"] = _ed_read_hook_debug(
            ed_map_state_dir() / ED_HOOK_DEBUG_FILENAME
        )
    return payload, EXIT_OK


def ed_cmd_map(args):
    """`map`：打印与 2B 同步器同源的 ≤25 行纯指针抽屉（只读，0 文件写盘）。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    text = ed_map_drawer_text(store, no_map_sync=_ed_cmd_no_map_sync(args))
    return {
        "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
        "status": "OK",
        "map_text": text,
        "line_count": len(text.splitlines()),
    }, EXIT_OK


def ed_cmd_list(args):
    """`list [--kind entity|lesson] [--include-archived] [--include-private]`。"""
    store = _ed_cmd_store(args)
    payload = ed_list(
        store,
        include_private=_ed_cmd_include_private(args),
        include_archived=_ed_cmd_include_archived(args),
        no_map_sync=_ed_cmd_no_map_sync(args),
    )
    kind = getattr(args, "kind", None)
    if kind == "entity":
        payload["lessons"] = []
    elif kind == "lesson":
        payload["entities"] = []
    payload["kind_filter"] = kind
    payload["store_root"] = str(store.root)
    return payload, EXIT_OK


def ed_cmd_show(args):
    """`show <doc_id> [--history] [--include-private] [--include-archived]`。"""
    store = _ed_cmd_store(args)
    require_initialized(store)
    doc_id = validate_doc_id(args.doc_id)
    no_map_sync = _ed_cmd_no_map_sync(args)
    include_private = _ed_cmd_include_private(args)
    include_archived = _ed_cmd_include_archived(args)
    entity_file = store.entities_dir / f"{doc_id}.md"
    lesson_file = store.lessons_dir / f"{doc_id}.md"
    if entity_file.is_file():
        payload = ed_show_entity(
            store,
            doc_id,
            include_private=include_private,
            include_archived=include_archived,
            no_map_sync=no_map_sync,
        )
    elif lesson_file.is_file():
        payload = ed_show_lesson(
            store,
            doc_id,
            include_private=include_private,
            no_map_sync=no_map_sync,
        )
    else:
        raise EdNotFoundError(f"文档不存在: {doc_id}")
    if not getattr(args, "history", False):
        payload.pop("history", None)
    payload["history_included"] = bool(getattr(args, "history", False))
    payload["store_root"] = str(store.root)
    return _ed_attach_authority_fields(payload), EXIT_OK


def ed_cmd_keys(args):
    """`keys <entity_id> [--include-private] [--include-archived]`（F1 写前查键）。"""
    store = _ed_cmd_store(args)
    payload = ed_keys(
        store,
        args.doc_id,
        include_private=_ed_cmd_include_private(args),
        include_archived=_ed_cmd_include_archived(args),
        no_map_sync=_ed_cmd_no_map_sync(args),
    )
    payload["store_root"] = str(store.root)
    return payload, EXIT_OK


def ed_cmd_search(args):
    """`search <query...> [--include-private] [--include-archived]`。"""
    store = _ed_cmd_store(args)
    payload = ed_search(
        store,
        list(args.query),
        include_private=_ed_cmd_include_private(args),
        include_archived=_ed_cmd_include_archived(args),
        no_map_sync=_ed_cmd_no_map_sync(args),
    )
    payload["store_root"] = str(store.root)
    return _ed_attach_authority_fields(payload), EXIT_OK


# ---- 人类模式格式化（中文标签、序号总览、折叠行长） ----


_CN_DIGITS = "零一二三四五六七八九"


def _ed_cn_ordinal(number: int) -> str:
    if number < 10:
        return _CN_DIGITS[number]
    if number < 20:
        return "十" + ("" if number == 10 else _CN_DIGITS[number - 10])
    tens, ones = divmod(number, 10)
    return _CN_DIGITS[tens] + "十" + ("" if ones == 0 else _CN_DIGITS[ones])


def _ed_fold_text(indent: str, text) -> list:
    lines = []
    content = str(text)
    for text_line in content.splitlines() or [""]:
        lines.extend(_fold_line(indent + text_line))
    return lines


def _ed_yes_no(value) -> str:
    return "是" if value else "否"


def _ed_banner_lines(payload: dict) -> list:
    banner = payload.get("banner") if isinstance(payload.get("banner"), dict) else {}
    role = payload.get("epistemic_role", banner.get("epistemic_role", ""))
    order = payload.get("authority_order", banner.get("authority_order", ""))
    warning = payload.get(
        "draft_warning", banner.get("external_draft_warning", "")
    )
    lines = [f"epistemic_role: {role}"]
    lines.extend(_fold_line(f"authority_order: {order}"))
    lines.extend(_fold_line(f"draft_warning: {warning}"))
    return lines


def _ed_format_init_human(payload: dict) -> list:
    lines = [f"存储根: {payload.get('store_root', '')}"]
    if payload.get("source"):
        lines.append(f"来源: {payload.get('source')}")
    if payload.get("probed"):
        lines.append("探测模式: 是（已初始化）")
    else:
        lines.append(f"新建: {_ed_yes_no(payload.get('created'))}")
        lines.append(
            f"已初始化: {_ed_yes_no(payload.get('already_initialized'))}"
        )
    return lines


def _ed_format_index_human(payload: dict) -> list:
    mode = payload.get("mode", "")
    lines = [f"存储根: {payload.get('store_root', '')}"]
    lines.append(f"索引模式: {'全量重建' if mode == 'rebuild' else '增量同步'}（{mode}）")
    counts = payload.get("counts") or {}
    for key, label in (("entities", "实体"), ("lessons", "课程")):
        bucket = counts.get(key) or {}
        lines.append(
            f"{label}: 新增={bucket.get('added', 0)} "
            f"更新={bucket.get('updated', 0)} 移除={bucket.get('removed', 0)}"
        )
    lines.append(f"地图刷新: {_ed_yes_no(payload.get('map_refreshed'))}")
    return lines


def _ed_format_doctor_human(payload: dict) -> list:
    lines = [f"存储根: {payload.get('store_root', '')}"]
    lines.append(
        f"存储标记: 已初始化（schema_version={payload.get('store_schema_version')}）"
    )
    lines.append(
        f"派生索引: {payload.get('index_status')} "
        f"（schema_version={payload.get('index_schema_version')}）"
    )
    drift = payload.get("drift") or []
    if drift:
        lines.append(f"磁盘漂移: {len(drift)} 项")
        for item in drift:
            lines.extend(
                _fold_line(
                    f"  - {item.get('kind')}/{item.get('doc_id')}（索引缓存落后于磁盘）"
                )
            )
    else:
        lines.append("磁盘漂移: 0 项")
    pending_undo = payload.get("pending_undo") or []
    lines.append(
        f"未决操作: pending undo={len(pending_undo)}"
        f"（{', '.join(pending_undo) if pending_undo else '无'}） "
        f"purge-pending={_ed_yes_no(payload.get('purge_pending'))}"
    )
    if payload.get("rollback_pending"):
        lines.append(
            f"迁移回滚未完成: .ed/undo/{ED_ROLLBACK_PENDING_NAME}"
            "（写入已阻断，需人工恢复后删除该标记）"
        )
    review_due = payload.get("review_due") or []
    if review_due:
        lines.append(f"复审到期（{len(review_due)}）:")
        for index, item in enumerate(review_due, 1):
            if item.get("kind") == "entity":
                when = item.get("when") or ""
                marker = f" [when: {when}]" if when else ""
                lines.extend(
                    _fold_line(
                        f"  {_ed_cn_ordinal(index)}、[entity] {item.get('doc_id')}"
                        f" / {item.get('key')}{marker} — {item.get('title', '')}"
                    )
                )
            else:
                lines.extend(
                    _fold_line(
                        f"  {_ed_cn_ordinal(index)}、[lesson] {item.get('doc_id')}"
                        f" — {item.get('title', '')}"
                    )
                )
    else:
        lines.append("复审到期: 0 项")
    lines.append(f"体检结论: {'健康（clean）' if payload.get('clean') else '需关注（不洁净）'}")
    resume = payload.get("resume_purge")
    if isinstance(resume, dict):
        lines.append(
            f"续跑 purge: resumed={_ed_yes_no(resume.get('resumed'))} "
            f"clean={_ed_yes_no(resume.get('clean'))}"
        )
    debug = payload.get("hook_debug")
    if isinstance(debug, dict):
        lines.append(f"钩子调试日志: {debug.get('path', '')}")
        if debug.get("exists"):
            lines.append(f"  行数: {debug.get('line_count', 0)}（原样只读展示）")
            for raw_line in debug.get("lines") or []:
                lines.append(str(raw_line))
        else:
            lines.extend(
                _fold_line(f"  提示: {debug.get('note') or '暂无记录'}")
            )
    return lines


def _ed_format_list_human(payload: dict) -> list:
    lines = []
    entities = payload.get("entities") or []
    lessons = payload.get("lessons") or []
    kind_filter = payload.get("kind_filter")
    if kind_filter in (None, "entity"):
        lines.append(f"实体（{len(entities)}）:")
        for index, item in enumerate(entities, 1):
            suffix = ""
            if item.get("status") == "archived":
                suffix = "（已归档）"
            lines.extend(
                _fold_line(
                    f"  {_ed_cn_ordinal(index)}、{item.get('id')} — "
                    f"{item.get('title', '')}{suffix}"
                )
            )
    if kind_filter in (None, "lesson"):
        lines.append(f"课程（{len(lessons)}）:")
        for index, item in enumerate(lessons, 1):
            flags = [str(item.get("domain", "")), str(item.get("status", ""))]
            if item.get("review_due"):
                flags.append("review_due")
            lines.extend(
                _fold_line(
                    f"  {_ed_cn_ordinal(index)}、{item.get('id')} — "
                    f"{item.get('title', '')}（{'，'.join(f for f in flags if f)}）"
                )
            )
    return lines


def _ed_format_show_human(payload: dict) -> list:
    lines = _ed_banner_lines(payload)
    kind = payload.get("kind", "")
    lines.append(f"类型: {kind}")
    lines.append(f"ID: {payload.get('id', '')}")
    lines.extend(_fold_line(f"标题: {payload.get('title', '')}"))
    aliases = payload.get("aliases") or []
    lines.extend(
        _fold_line(
            "别名: " + (", ".join(str(a) for a in aliases) if aliases else "（无）")
        )
    )
    scopes = payload.get("scopes") or []
    lines.extend(
        _fold_line(
            "作用域: " + (", ".join(str(s) for s in scopes) if scopes else "（无）")
        )
    )
    if kind == "entity":
        lines.append(f"状态: {payload.get('entity_status', '')}")
        lines.append(f"敏感级: {payload.get('sensitivity', '')}")
        lines.append(f"更新时间: {payload.get('updated_at', '')}")
        entries = payload.get("entries") or []
        lines.append(f"活跃条目（{len(entries)}）:")
        for index, entry in enumerate(entries, 1):
            marker = entry.get("marker")
            if marker is None:
                marker = f"[when: {entry.get('when')}]" if entry.get("when") else ""
            head = f"  {_ed_cn_ordinal(index)}、[{entry.get('key')}]"
            if marker:
                head += f" {marker}"
            flags = [str(entry.get("status", "")), str(entry.get("sensitivity", ""))]
            if entry.get("review_due"):
                flags.append("review_due")
            head += (
                f"（{'，'.join(f for f in flags if f)}）"
                f" updated_at={entry.get('updated_at', '')}"
            )
            lines.extend(_fold_line(head))
            summary = entry.get("summary")
            if summary:
                lines.extend(_fold_line(f"    摘要: {summary}"))
            body = entry.get("body")
            if body:
                lines.extend(_ed_fold_text("    ", body))
        if "history" in payload:
            history = payload.get("history") or []
            lines.append(f"历史记录（{len(history)}）:")
            for index, record in enumerate(history, 1):
                head = (
                    f"  {_ed_cn_ordinal(index)}、[{record.get('key')}] "
                    f"（{record.get('sensitivity', '')}）"
                    f" updated_at={record.get('updated_at', '')}"
                )
                lines.extend(_fold_line(head))
                reason = record.get("reason")
                if reason:
                    lines.extend(_fold_line(f"    原因: {reason}"))
                body = record.get("body")
                if body:
                    lines.extend(_ed_fold_text("    ", body))
    else:
        lines.append(f"领域: {payload.get('domain', '')}")
        lines.append(f"状态: {payload.get('lesson_status', '')}")
        lines.append(f"敏感级: {payload.get('sensitivity', '')}")
        lines.append(f"时效: {payload.get('freshness', '')}")
        lines.append(f"有效期至: {payload.get('valid_until', '')}")
        lines.append(f"更新时间: {payload.get('updated_at', '')}")
        lines.append(f"待复审: {_ed_yes_no(payload.get('review_due'))}")
        lines.append("适用条件:")
        lines.extend(_ed_fold_text("  ", payload.get("applies_when", "")))
        lines.append("课程正文:")
        lines.extend(_ed_fold_text("  ", payload.get("lesson", "")))
        if "history" in payload:
            lines.append("历史:")
            lines.extend(_ed_fold_text("  ", payload.get("history", "")))
    return lines


def _ed_format_keys_human(payload: dict) -> list:
    lines = [f"ID: {payload.get('id', '')}"]
    lines.extend(_fold_line(f"标题: {payload.get('title', '')}"))
    lines.append(f"file_sha256: {payload.get('file_sha256', '')}")
    entries = payload.get("entries") or []
    lines.append(f"条目（{len(entries)}）:")
    for index, entry in enumerate(entries, 1):
        when = entry.get("when") or ""
        marker = f" [when: {when}]" if when else ""
        flags = [
            f"status={entry.get('status', '')}",
            f"sensitivity={entry.get('sensitivity', '')}",
        ]
        if entry.get("review_due"):
            flags.append("review_due")
        lines.extend(
            _fold_line(
                f"  {_ed_cn_ordinal(index)}、[{entry.get('key')}]{marker} "
                f"（{'，'.join(flags)}） updated_at={entry.get('updated_at', '')}"
            )
        )
        summary = entry.get("summary")
        if summary:
            lines.extend(_fold_line(f"    摘要: {summary}"))
    return lines


def _ed_format_search_human(payload: dict) -> list:
    lines = _ed_banner_lines(payload)
    keywords = payload.get("keywords") or []
    lines.extend(_fold_line("关键词: " + (", ".join(str(k) for k in keywords) or "（无）")))
    recall = payload.get("recall") or {}
    lines.append(
        f"命中: {recall.get('hit_count', 0)}"
        f"（词元数 {recall.get('token_count', 0)}）"
    )
    hits = payload.get("hits") or []
    for index, hit in enumerate(hits, 1):
        flags = [str(hit.get("status", "")), str(hit.get("sensitivity", ""))]
        if hit.get("review_due") is not None:
            flags.append(f"review_due={str(bool(hit.get('review_due'))).lower()}")
        lines.extend(
            _fold_line(
                f"  {_ed_cn_ordinal(index)}、[{hit.get('kind')}] {hit.get('id')} — "
                f"{hit.get('title', '')}（{'，'.join(f for f in flags if f)}）"
            )
        )
        matched = hit.get("matched_entries") or []
        for entry in matched:
            when = entry.get("when") or ""
            marker = f" [when: {when}]" if when else ""
            entry_line = (
                f"    - [{entry.get('key')}]{marker} {entry.get('summary', '')}"
            )
            if entry.get("review_due"):
                entry_line += "（review_due）"
            lines.extend(_fold_line(entry_line))
        if not matched and hit.get("summary"):
            lines.extend(_fold_line(f"    摘要: {hit.get('summary')}"))
    return lines


def _ed_format_map_human(payload: dict) -> list:
    # map 的人类模式直接输出渲染文本（与 2B 同步器逐行同源）；返回单元素以便统一换行
    return [str(payload.get("map_text", "")).rstrip("\n")]


_HUMAN_FORMATTERS = {
    "init": _ed_format_init_human,
    "index": _ed_format_index_human,
    "doctor": _ed_format_doctor_human,
    "map": _ed_format_map_human,
    "list": _ed_format_list_human,
    "show": _ed_format_show_human,
    "keys": _ed_format_keys_human,
    "search": _ed_format_search_human,
}


def ed_format_human(payload: dict, command=None) -> str:
    formatter = _HUMAN_FORMATTERS.get(command)
    if formatter is not None:
        return "\n".join(formatter(payload))
    lines = [f"状态: {payload.get('status', 'OK')}"]
    for key in sorted(payload):
        value = payload.get(key)
        if value is None or key in ("schema_version", "status"):
            continue
        lines.extend(_fold_line(f"{key}: {value}"))
    return "\n".join(lines)
