# ===================== ed L4: 有界 undo 环与两阶段崩溃纪律（C3） =====================
# `.ed/undo/`：committed 条目 `<8位seq>.json`；pending 意图 `<8位seq>-pending.json`
# （目标写前落盘，目标写 + 索引同步完成后 promote 成 committed）。
# 环上限：最多 5 个 committed 条目且 committed 条目文件字节总和 ≤ 5 MB（先触者驱逐
# 最旧 committed）；pending 条目钉死豁免。任何遗留 `*-pending.json`（或
# `purge-pending.json`）都会触发下一次写入的 INTERRUPTED_OP 门禁。
# 条目 schema（v1）：
#   {"schema_version": 1, "entry_id": "00000001", "state": "pending|committed",
#    "op": "...", "created_at": "...", "files": {"<relpath>": {
#        "pre_sha": "<hex|null>", "intended_post_sha": "<hex|null>",
#        "pre_bytes": "<base64|null>"}},
#    "created_paths": {"<relpath>": "<post_sha>"}}

import base64  # 标准库；undo 前像以 base64 保存原始字节

ED_UNDO_SCHEMA_VERSION = 1
ED_UNDO_STATE_PENDING = "pending"
ED_UNDO_STATE_COMMITTED = "committed"
ED_UNDO_MATCH_PRE = "pre"
ED_UNDO_MATCH_POST = "post"
ED_UNDO_MATCH_ABSENT_MISMATCH = "absent-mismatch"
ED_UNDO_MATCH_HASH_MISMATCH = "hash-mismatch"
ED_PURGE_PENDING_NAME = "purge-pending.json"
ED_ROLLBACK_PENDING_NAME = "rollback-pending.json"


def _ed_undo_next_seq(store: EdStore) -> int:
    max_seq = 0
    if store.undo_dir.is_dir():
        for path in store.undo_dir.iterdir():
            name = path.name
            if not name.endswith(".json") or name == ED_PURGE_PENDING_NAME:
                continue
            stem = name[:-5]
            if stem.endswith("-pending"):
                stem = stem[: -len("-pending")]
            if stem.isdigit():
                max_seq = max(max_seq, int(stem))
    return max_seq + 1


def _ed_undo_serialize(entry: dict) -> str:
    return json.dumps(entry, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _ed_undo_pending_path(store: EdStore, entry_id: str) -> Path:
    return store.undo_dir / f"{entry_id}-pending.json"


def _ed_undo_committed_path(store: EdStore, entry_id: str) -> Path:
    return store.undo_dir / f"{entry_id}.json"


def ed_undo_pending_entry_paths(store: EdStore) -> list:
    """常规 pending 条目路径（升序，排除 purge-pending.json）。"""
    if not store.undo_dir.is_dir():
        return []
    paths = []
    for path in store.undo_dir.glob("*-pending.json"):
        if path.name == ED_PURGE_PENDING_NAME:
            continue
        stem = path.name[: -len("-pending.json")]
        if stem.isdigit():
            paths.append(path)
    return sorted(paths)


def ed_purge_pending_path(store: EdStore) -> Path:
    return store.undo_dir / ED_PURGE_PENDING_NAME


def ed_rollback_pending_path(store: EdStore) -> Path:
    return store.undo_dir / ED_ROLLBACK_PENDING_NAME


def ed_guard_rollback_pending(store: EdStore) -> None:
    """迁移回滚未完成标记存在（任意文件类型）→ INTERRUPTED_OP。只读。

    该标记不可由 undo / purge 续跑清除，只能人工恢复后删除。
    """
    if not os.path.lexists(ed_rollback_pending_path(store)):
        return
    raise EdGuardError(
        ED_GUARD_INTERRUPTED_OP,
        f"迁移回滚未完成（.ed/undo/{ED_ROLLBACK_PENDING_NAME}）：undo / purge 均不可清除；"
        "请按其中 incomplete_targets 人工恢复（保留的 *-pending.json 含前像），"
        "确认无误后手动删除该标记",
    )


def ed_undo_list_entries(store: EdStore) -> list:
    """按 entry_id 升序读取全部 undo 条目（含 computed state）；损坏/不匹配条目跳过。"""
    undo_dir = store.undo_dir
    if not undo_dir.is_dir():
        return []
    entries = []
    for path in sorted(undo_dir.glob("*.json")):
        name = path.name
        if name == ED_PURGE_PENDING_NAME:
            continue
        if name.endswith("-pending.json"):
            state = ED_UNDO_STATE_PENDING
            stem = name[: -len("-pending.json")]
        else:
            state = ED_UNDO_STATE_COMMITTED
            stem = name[:-5]
        if not stem.isdigit():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("entry_id") != stem:
            continue
        item = dict(data)
        item["state"] = state
        entries.append(item)
    entries.sort(
        key=lambda item: int(item["entry_id"])
        if str(item.get("entry_id", "")).isdigit()
        else 0
    )
    return entries


def ed_undo_pending_entries(store: EdStore) -> list:
    return [
        entry
        for entry in ed_undo_list_entries(store)
        if entry.get("state") == ED_UNDO_STATE_PENDING
    ]


def ed_undo_committed_entries(store: EdStore) -> list:
    return [
        entry
        for entry in ed_undo_list_entries(store)
        if entry.get("state") == ED_UNDO_STATE_COMMITTED
    ]


def ed_interrupted_ops(store: EdStore) -> dict:
    """未决崩溃意图摘要（INTERRUPTED_OP 门禁输入）。只读。"""
    pending_ids = []
    for path in ed_undo_pending_entry_paths(store):
        stem = path.name[: -len("-pending.json")]
        pending_ids.append(stem)
    return {
        "pending_undo": sorted(pending_ids),
        "purge_pending": ed_purge_pending_path(store).is_file(),
        "rollback_pending": os.path.lexists(ed_rollback_pending_path(store)),
    }


# ---- 条目构建 / pending / commit / 驱逐 ----


def _ed_undo_build_entry(store: EdStore, op: str, changes, snapshot) -> dict:
    if not isinstance(op, str) or not op.strip():
        raise EdInvalidInputError("undo op 名必须非空")
    if not changes:
        raise EdInvalidInputError("undo 条目缺少文件变更")
    files = {}
    created_paths = {}
    for change in changes:
        if not isinstance(change, EdFileChange):
            raise EdInvalidInputError(f"undo 变更元素必须是 EdFileChange: {change!r}")
        relpath = ed_validate_store_relpath(change.relpath)
        current = snapshot[relpath]
        if change.kind == ED_FILE_KIND_CREATE:
            post_sha = (
                sha256_text(change.post_text)
                if isinstance(change.post_text, str)
                else None
            )
            files[relpath] = {
                "pre_sha": None,
                "intended_post_sha": post_sha,
                "pre_bytes": None,
            }
            created_paths[relpath] = post_sha
            continue
        pre_sha = current["sha"]
        pre_raw = current["raw"]
        pre_bytes = (
            base64.b64encode(pre_raw).decode("ascii") if pre_raw is not None else None
        )
        if change.kind == ED_FILE_KIND_REPLACE and isinstance(change.post_text, str):
            post_sha = sha256_text(change.post_text)
        elif change.kind == ED_FILE_KIND_CREATE and isinstance(change.post_text, str):
            post_sha = sha256_text(change.post_text)
        else:
            post_sha = None
        files[relpath] = {
            "pre_sha": pre_sha,
            "intended_post_sha": post_sha,
            "pre_bytes": pre_bytes,
        }
    entry_id = f"{_ed_undo_next_seq(store):08d}"
    return {
        "schema_version": ED_UNDO_SCHEMA_VERSION,
        "entry_id": entry_id,
        "state": ED_UNDO_STATE_PENDING,
        "op": op,
        "created_at": ed_now_iso(),
        "files": files,
        "created_paths": created_paths,
    }


def ed_undo_write_pending_entry(store: EdStore, entry: dict) -> Path:
    path = _ed_undo_pending_path(store, entry["entry_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(entry)
    payload["state"] = ED_UNDO_STATE_PENDING
    atomic_write_text_unique(path, _ed_undo_serialize(payload))
    return path


def ed_undo_remove_pending_locked(store: EdStore, entry_id: str) -> bool:
    path = _ed_undo_pending_path(store, entry_id)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def ed_undo_evict(store: EdStore) -> list:
    """按环上限驱逐最旧 committed 条目（pending 钉死豁免）；返回被驱逐 entry_id。"""
    sized = []
    total = 0
    for entry in ed_undo_committed_entries(store):
        path = _ed_undo_committed_path(store, entry["entry_id"])
        try:
            size = path.stat().st_size
        except OSError:
            continue
        sized.append((entry["entry_id"], path, size))
        total += size
    evicted = []
    index = 0
    remaining = len(sized)
    while index < len(sized) and (
        remaining > ED_UNDO_MAX_ENTRIES or total > ED_UNDO_MAX_BYTES
    ):
        entry_id, path, size = sized[index]
        index += 1
        remaining -= 1
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        total -= size
        evicted.append(entry_id)
    return evicted


def _ed_undo_commit_entry_locked(store: EdStore, entry_id: str) -> dict:
    pending_path = _ed_undo_pending_path(store, entry_id)
    committed_path = _ed_undo_committed_path(store, entry_id)
    if not pending_path.is_file():
        raise EdNotFoundError(f"undo pending 条目不存在: {entry_id}")
    try:
        entry = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise EdInvalidInputError(f"undo pending 条目损坏 {entry_id}: {exc}")
    if not isinstance(entry, dict) or entry.get("entry_id") != entry_id:
        raise EdInvalidInputError(f"undo pending 条目结构非法: {entry_id}")
    entry["state"] = ED_UNDO_STATE_COMMITTED
    committed_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text_unique(committed_path, _ed_undo_serialize(entry))
    try:
        pending_path.unlink()
    except FileNotFoundError:
        pass
    ed_undo_evict(store)
    return entry


def ed_undo_commit(store: EdStore, entry_id, *, lock_already_held: bool = False) -> dict:
    """把 pending 条目 promote 为 committed（写 committed 后移除 pending 标记）。"""
    require_initialized(store)
    if not isinstance(entry_id, str) or not entry_id.isdigit():
        raise EdInvalidInputError(f"非法 undo entry_id: {entry_id!r}")

    def _run():
        return _ed_undo_commit_entry_locked(store, entry_id)

    if lock_already_held:
        return _run()
    with FileLock(ed_lock_path(store)):
        return _run()


def ed_undo_create_pending(
    store: EdStore, op: str, changes, *, lock_already_held: bool = False
) -> dict:
    """按当前磁盘前像构造并落盘 pending 条目（目标写盘之前）。"""
    require_initialized(store)
    change_list = tuple(changes or ())
    for change in change_list:
        if not isinstance(change, EdFileChange):
            raise EdInvalidInputError(f"变更元素必须是 EdFileChange: {change!r}")
        ed_validate_store_relpath(change.relpath)

    def _run():
        snapshot = _ed_snapshot_changes(store, change_list)
        entry = _ed_undo_build_entry(store, op, change_list, snapshot)
        ed_undo_write_pending_entry(store, entry)
        return entry

    if lock_already_held:
        return _run()
    with FileLock(ed_lock_path(store)):
        return _run()


# ---- 还原（apply-latest） ----


def _ed_atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    token = uuid.UUID(bytes=os.urandom(16)).hex
    tmp_path = path.parent / f"{path.name}.{os.getpid()}.{token}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.replace(tmp_path, path)
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _ed_undo_decode_pre_bytes(relpath: str, record: dict, pre_sha: str) -> bytes:
    encoded = record.get("pre_bytes")
    if not isinstance(encoded, str):
        raise EdInvalidInputError(f"undo 条目缺少 pre_bytes: {relpath}")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, TypeError) as exc:
        raise EdInvalidInputError(f"undo 条目 pre_bytes 非合法 base64: {relpath}") from exc
    if hashlib.sha256(raw).hexdigest() != pre_sha:
        raise EdInvalidInputError(f"undo 条目 pre_bytes 与 pre_sha 不一致: {relpath}")
    return raw


def _ed_undo_parse_files(entry: dict) -> dict:
    files = entry.get("files")
    if not isinstance(files, dict) or not files:
        raise EdInvalidInputError(f"undo 条目缺少 files: {entry.get('entry_id')}")
    return files


def _ed_undo_entry_actions(store: EdStore, entry: dict) -> list:
    """解析阶段一（0 写入）：校验条目结构与每文件 live 哈希纪律。

    可接受的 live 状态 = `pre_sha` 或 `intended_post_sha`（二者可为 None =
    不存在；文件缺失对从未创建/已被删除的路径均属可恢复状态）；第三状态 →
    EdStaleBaseError（exit 4，0 写入，条目保留）。返回
    `[(relpath, action, payload_bytes | None, live_before), ...]`。
    """
    actions = []
    for relpath in sorted(_ed_undo_parse_files(entry)):
        record = entry["files"][relpath]
        if not isinstance(record, dict):
            raise EdInvalidInputError(f"undo 条目文件记录非法: {relpath}")
        ed_validate_store_relpath(relpath)
        pre_sha = record.get("pre_sha")
        post_sha = record.get("intended_post_sha")
        if pre_sha is not None and not isinstance(pre_sha, str):
            raise EdInvalidInputError(f"undo 条目 pre_sha 非法: {relpath}")
        if post_sha is not None and not isinstance(post_sha, str):
            raise EdInvalidInputError(f"undo 条目 intended_post_sha 非法: {relpath}")
        live = ed_live_sha(store, relpath)
        if live not in (pre_sha, post_sha):
            raise EdStaleBaseError(
                f"STALE_BASE: undo 目标已被外部修改（第三哈希）: {relpath} "
                f"live={live if live is not None else 'MISSING'} "
                f"pre={pre_sha if pre_sha is not None else 'MISSING'} "
                f"post={post_sha if post_sha is not None else 'MISSING'}"
            )
        if pre_sha is None:
            action = "unchanged" if live is None else "deleted"
            actions.append((relpath, action, None, live))
            continue
        raw = _ed_undo_decode_pre_bytes(relpath, record, pre_sha)
        action = "unchanged" if live == pre_sha else "restored"
        actions.append((relpath, action, raw, live))
    return actions


def _ed_undo_apply_actions(store: EdStore, actions) -> list:
    """解析阶段二：按已校验动作清单还原 pre 状态（删除新建文件 / 原子恢复字节前像）。"""
    rows = []
    for relpath, action, raw, _live in actions:
        path = ed_store_relpath(store, relpath)
        if action == "deleted":
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        elif action == "restored":
            path.parent.mkdir(parents=True, exist_ok=True)
            _ed_atomic_write_bytes(path, raw)
        rows.append(
            {
                "relpath": relpath,
                "action": action,
                "file_sha256": file_sha256(path) if path.is_file() else None,
            }
        )
    return rows


def ed_undo_apply_latest(
    store: EdStore, *, lock_already_held: bool = False, no_map_sync: bool = False
) -> dict:
    """还原最新 committed undo 条目的全部文件前像（字节级），随后删除该条目。

    全文件 live 哈希先整体校验再统一落盘；任一文件的 live 为第三哈希 →
    STALE_BASE（exit 4）且 0 写入、条目保留。
    """
    require_initialized(store)

    def _run() -> dict:
        ed_guard_rollback_pending(store)
        committed = ed_undo_committed_entries(store)
        if not committed:
            raise EdNotFoundError("没有可撤销的 undo 条目")
        entry = committed[-1]
        if entry.get("schema_version") != ED_UNDO_SCHEMA_VERSION:
            raise EdSchemaVersionError(
                f"不支持的 undo 条目 schema_version: {entry.get('schema_version')!r}"
            )
        actions = _ed_undo_entry_actions(store, entry)
        rows = _ed_undo_apply_actions(store, actions)
        committed_path = _ed_undo_committed_path(store, entry["entry_id"])
        try:
            committed_path.unlink()
        except FileNotFoundError:
            pass
        prep = ed_prepare_read(
            store,
            lock_already_held=True,
            map_reason="undo",
            force_map_refresh=True,
            no_map_sync=no_map_sync,
        )
        resolved = {
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "from_state": ED_UNDO_STATE_COMMITTED,
            "files": rows,
        }
        return {
            "schema_version": ED_UNDO_SCHEMA_VERSION,
            "status": "OK",
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "resolved": [resolved],
            "files": rows,
            "map_refreshed": bool(prep.get("map_refreshed", False)),
        }

    if lock_already_held:
        return _run()
    with FileLock(ed_lock_path(store)):
        return _run()


# ---- 放弃 pending（--yes 门禁 + 预览行） ----


def _ed_undo_match_verdict(live, pre_sha, post_sha) -> str:
    if live == pre_sha:
        return ED_UNDO_MATCH_PRE
    if live == post_sha:
        return ED_UNDO_MATCH_POST
    if live is None:
        return ED_UNDO_MATCH_ABSENT_MISMATCH
    return ED_UNDO_MATCH_HASH_MISMATCH


def _ed_undo_preview_rows(store: EdStore, entry: dict) -> list:
    """待放弃 pending 条目的受影响文件 live 状态行（只读：relpath/live/pre/post/match）。"""
    files = entry.get("files")
    if not isinstance(files, dict):
        files = {}
    rows = []
    for relpath in sorted(files):
        record = files[relpath] if isinstance(files[relpath], dict) else {}
        pre_sha = record.get("pre_sha")
        post_sha = record.get("intended_post_sha")
        live = ed_live_sha(store, relpath)
        rows.append(
            {
                "relpath": relpath,
                "live_sha256": live,
                "pre_sha": pre_sha,
                "intended_post_sha": post_sha,
                "match": _ed_undo_match_verdict(live, pre_sha, post_sha),
            }
        )
    return rows


def ed_undo_discard_pending(
    store: EdStore, *, yes: bool = False, lock_already_held: bool = False
) -> dict:
    """放弃最旧未决 pending 条目；`yes=False` 只返回预览 + consent_required（0 写盘）。"""
    require_initialized(store)

    def _run() -> dict:
        ed_guard_rollback_pending(store)
        pending = ed_undo_pending_entries(store)
        if not pending:
            raise EdNotFoundError("没有未解决的 pending undo 条目")
        entry = pending[0]
        payload = {
            "schema_version": ED_UNDO_SCHEMA_VERSION,
            "status": "OK",
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "created_at": entry.get("created_at", ""),
            "files": _ed_undo_preview_rows(store, entry),
            "consent_required": not yes,
            "discarded": False,
            "remaining_pending": len(pending),
        }
        if not yes:
            return payload
        try:
            _ed_undo_pending_path(store, entry["entry_id"]).unlink()
        except FileNotFoundError:
            pass
        payload["consent_required"] = False
        payload["discarded"] = True
        payload["remaining_pending"] = len(pending) - 1
        return payload

    if lock_already_held:
        return _run()
    with FileLock(ed_lock_path(store)):
        return _run()


# ---- purge 步骤 (b)：解码并整条截断触及受影响文件的 undo 尾部（不建新条目） ----


def ed_undo_truncate_affected(store: EdStore, affected_relpaths) -> dict:
    """截断 undo 环中「最新触及任一受影响路径的条目及其所有更旧条目」（整条删除）。

    受影响的 committed 条目（`files` 或 `created_paths` 含任一 affected 路径）中
    序号最大者即截断边界：该条目与所有更旧条目整文件删除（连同其全部文件的
    base64 前像，避免跨文档前像残留）；更晚的无关条目完整保留（绝不产生半条目）。
    损坏条目无法证明不含抹除文本，按触及处理并删除。
    调用方必须已持排他锁。返回 `{"truncated": [], "removed": [...], "kept": [...]}`
    （`truncated` 恒为空，保留键以兼容既有调用方）。
    """
    affected = set(affected_relpaths or ())
    result = {"truncated": [], "removed": [], "kept": []}
    undo_dir = store.undo_dir
    if not undo_dir.is_dir():
        return result
    scanned = []
    for path in sorted(undo_dir.glob("*.json")):
        name = path.name
        if name == ED_PURGE_PENDING_NAME or name.endswith("-pending.json"):
            continue
        stem = name[:-5]
        if not stem.isdigit():
            continue
        seq = int(stem)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            scanned.append((seq, stem, path, None))
            continue
        if not isinstance(data, dict):
            scanned.append((seq, stem, path, None))
            continue
        files = data.get("files")
        if not isinstance(files, dict):
            files = {}
        created = data.get("created_paths")
        if not isinstance(created, dict):
            created = {}
        touched = bool((set(files) | set(created)) & affected)
        entry_id = data.get("entry_id", stem)
        scanned.append((seq, entry_id, path, touched))
    cutoff = None
    for seq, _entry_id, _path, touched in scanned:
        if touched is None or touched:
            if cutoff is None or seq > cutoff:
                cutoff = seq
    if cutoff is None:
        result["kept"] = [entry_id for _seq, entry_id, _path, _t in scanned]
        return result
    for seq, entry_id, path, _touched in scanned:
        if seq <= cutoff:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            result["removed"].append(entry_id)
        else:
            result["kept"].append(entry_id)
    return result
