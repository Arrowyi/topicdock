# ===================== knowledgedock L4: 有界滚动 undo 环与受保护变更执行（C3 / D3） =====================
# 环位于 `<store>/.kd/undo/`：每个条目一个 JSON 文件 `<entry_id>.json`
# （entry_id = 16 位微秒时间戳 + 4 位随机 hex，文件名字典序即创建序）。
# 条目 schema（v1）：
#   {
#     "schema_version": 1,
#     "entry_id": "0179...-a1b2",
#     "state": "pending" | "committed",
#     "op": "write" | "merge" | "delete" | "rename" | "book" | ...,
#     "created_at": "2026-12-21T10:00:00Z",
#     "files": {
#       "<relpath>": {
#         "pre_sha": "<hex64>" | null,          # null = 该 op 创建的文件（pre 为不存在）
#         "intended_post_sha": "<hex64>" | null, # null = 该 op 删除的文件（post 为不存在）
#         "pre_bytes": "<base64>" | null         # 前像原始字节（null = pre 不存在）
#       }
#     },
#     "created_paths": {"<relpath>": "<intended_post_sha>"}   # 新建文件清单
#   }
# 环上限：最多 5 个 committed 条目 且 committed 条目文件字节总和 ≤ 5 MB；
# `pending` 条目钉死豁免（永不驱逐）。`discarded.log`（JSON Lines）为
# `kd_undo_discard_preview(yes=True)` 的 abandon 审计日志，不是环条目（不匹配 *.json）。

import base64  # 标准库；undo 载荷以 base64 保存原始字节以保证字节级还原

KD_UNDO_SCHEMA_VERSION = 1
KD_UNDO_MAX_COMMITTED = 5
KD_UNDO_STATE_PENDING = "pending"
KD_UNDO_STATE_COMMITTED = "committed"
KD_UNDO_DISCARD_LOG_NAME = "discarded.log"

KD_UNDO_MATCH_PRE = "pre"
KD_UNDO_MATCH_POST = "post"
KD_UNDO_MATCH_ABSENT_MISMATCH = "absent-mismatch"
KD_UNDO_MATCH_HASH_MISMATCH = "hash-mismatch"


def kd_undo_entry_path(store: KdStore, entry_id: str) -> Path:
    """undo 条目文件路径 `<store>/.kd/undo/<entry_id>.json`。"""
    return store.undo_dir / f"{entry_id}.json"


def _kd_undo_utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def kd_undo_new_entry_id(store: KdStore) -> str:
    """生成单调递增条目 id（16 位微秒时间戳 + 4 位随机十六进制）；新 id 恒大于现存。"""
    prefix = int(time.time() * 1_000_000)
    existing = []
    if store.undo_dir.is_dir():
        for path in store.undo_dir.glob("*.json"):
            head = path.name.split("-", 1)[0]
            if head.isdigit():
                existing.append(int(head))
    if existing:
        prefix = max(prefix, max(existing) + 1)
    return f"{prefix:016d}-{os.urandom(2).hex()}"


def _kd_undo_serialize(entry: dict) -> str:
    return json.dumps(entry, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def kd_undo_write_entry(store: KdStore, entry: dict) -> Path:
    """原子写 undo 条目 `undo/<entry_id>.json`（调用方必须已持排他 FileLock）。"""
    path = kd_undo_entry_path(store, entry["entry_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, _kd_undo_serialize(entry))
    return path


def kd_undo_unlink_entry(store: KdStore, entry_id: str) -> bool:
    """删除 undo 条目文件（幂等）；返回是否实际删除。调用方持锁。"""
    path = kd_undo_entry_path(store, entry_id)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def kd_undo_list_entries(store: KdStore) -> list:
    """按 entry_id 升序（旧→新）读取全部 undo 条目；缺失 undo 目录返回 []。

    只读；损坏 / 非对象 / entry_id 与文件名不符的条目跳过（fail-soft）。
    调用方需一致性时自持排他 FileLock（本函数不取锁）。
    """
    undo_dir = store.undo_dir
    if not undo_dir.is_dir():
        return []
    entries = []
    for path in sorted(undo_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entry_id = data.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id or path.name != f"{entry_id}.json":
            continue
        entries.append(data)
    entries.sort(key=lambda item: item["entry_id"])
    return entries


def kd_undo_pending_entries(store: KdStore) -> list:
    """全部未决 `pending` 条目（旧→新）。只读。"""
    return [e for e in kd_undo_list_entries(store) if e.get("state") == KD_UNDO_STATE_PENDING]


def kd_undo_committed_entries(store: KdStore) -> list:
    """全部 `committed` 条目（旧→新）。只读。"""
    return [
        e for e in kd_undo_list_entries(store) if e.get("state") == KD_UNDO_STATE_COMMITTED
    ]


def kd_undo_interrupted_ops(store: KdStore) -> list:
    """未决 `pending` 条目摘要（INTERRUPTED_OP 门控与 knowledgedock doctor 的 `interrupted_ops` 视图）。

    必须在排他 FileLock 内调用（门控判定严格锁内）。只读。
    """
    return [
        {
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "created_at": entry.get("created_at", ""),
            "files": sorted((entry.get("files") or {}).keys()),
        }
        for entry in kd_undo_pending_entries(store)
    ]


def kd_undo_evict(store: KdStore) -> list:
    """按环上限驱逐最旧的 committed 条目（`pending` 钉死豁免，永不驱逐）。

    上限：committed 条目数 ≤ KD_UNDO_MAX_COMMITTED（5），且 committed 条目文件
    字节总和 ≤ KD_UNDO_MAX_BYTES（5 MB）。返回被驱逐的 entry_id（旧→新）。
    """
    sized = []
    total = 0
    for entry in kd_undo_committed_entries(store):
        path = kd_undo_entry_path(store, entry["entry_id"])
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
        remaining > KD_UNDO_MAX_COMMITTED or total > KD_UNDO_MAX_BYTES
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


def _kd_guard_interrupted_op(ctx: KdGuardContext) -> None:
    """INTERRUPTED_OP 门控：存在未决 `pending` undo 条目时拒绝受保护变更
    （除非 `ignore_interrupted` 显式置位）。"""
    if (ctx.flags or {}).get("ignore_interrupted"):
        return
    interrupted = kd_undo_interrupted_ops(ctx.store)
    if interrupted:
        detail = ", ".join(
            f"{item['entry_id']}({item['op']}: {len(item['files'])} files)"
            for item in interrupted
        )
        raise KdGuardError(
            KD_GUARD_INTERRUPTED_OP,
            f"存在未解决的 pending undo 条目: {detail}；"
            "先运行 knowledgedock undo 或 knowledgedock undo --discard-pending",
        )


def _kd_snapshot_changes(store: KdStore, changes) -> dict:
    """锁内只读快照：每个目标文件当前原始字节与 SHA（缺失记 None）。"""
    snapshot = {}
    for change in changes:
        path = kd_store_relpath(store, change.relpath)
        if path.is_file():
            raw = path.read_bytes()
            snapshot[change.relpath] = {"sha": hashlib.sha256(raw).hexdigest(), "raw": raw}
        else:
            snapshot[change.relpath] = {"sha": None, "raw": None}
    return snapshot


def _kd_build_undo_entry(store: KdStore, op: str, changes, snapshot) -> dict:
    """在内存里构造 `state: pending` 条目（尚未写盘；pre_sha/pre_bytes 取自同一快照）。"""
    entry_id = kd_undo_new_entry_id(store)
    files = {}
    created_paths = {}
    for change in changes:
        current = snapshot[change.relpath]
        if change.kind == KD_FILE_KIND_CREATE:
            post_sha = change.intended_post_sha
            files[change.relpath] = {
                "pre_sha": None,
                "intended_post_sha": post_sha,
                "pre_bytes": None,
            }
            created_paths[change.relpath] = post_sha
            continue
        files[change.relpath] = {
            "pre_sha": current["sha"],
            "intended_post_sha": change.intended_post_sha,
            "pre_bytes": base64.b64encode(current["raw"] or b"").decode("ascii"),
        }
    return {
        "schema_version": KD_UNDO_SCHEMA_VERSION,
        "entry_id": entry_id,
        "state": KD_UNDO_STATE_PENDING,
        "op": op,
        "created_at": _kd_undo_utc_now(),
        "files": files,
        "created_paths": created_paths,
    }


class _KdNoWriteStaleBaseError(KdStaleBaseError):
    """STALE_BASE 且**已证明本次变更尚未写入磁盘**（落盘前复核失配 / O_EXCL create
    碰撞）。仅这两条路径抛出；任何其它 STALE_BASE（含 os.replace 之后的失败）
    不享受 pending 快速清理，交由真实磁盘状态判定。"""


def _kd_recheck_before_mutate(store: KdStore, change: KdFileChange) -> None:
    """os.replace / unlink 前瞬时复核：live 仍满足 base / 不存在期望，否则 STALE_BASE。"""
    live = kd_live_sha(store, change.relpath)
    if change.kind == KD_FILE_KIND_CREATE:
        if live is not None:
            raise _KdNoWriteStaleBaseError(
                f"STALE_BASE: 目标已存在，拒绝 create: {change.relpath} live={live}"
            )
        return
    if live is None or live != change.expected_sha:
        raise _KdNoWriteStaleBaseError(
            f"STALE_BASE: {change.relpath} base={change.expected_sha} "
            f"live={live if live is not None else 'MISSING'}"
        )


def _kd_apply_change(store: KdStore, change: KdFileChange) -> None:
    """落盘单个变更（create 走 O_CREAT|O_EXCL 独占创建；replace 原子写文本或
    原始字节；delete 删除）。调用方已复核并持锁。"""
    path = kd_store_relpath(store, change.relpath)
    if change.kind == KD_FILE_KIND_DELETE:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if change.kind == KD_FILE_KIND_CREATE:
        data = (
            bytes(change.post_bytes)
            if change.post_bytes is not None
            else change.post_text.encode("utf-8")
        )
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            raise _KdNoWriteStaleBaseError(
                f"STALE_BASE: 目标已存在，拒绝 create: {change.relpath}"
            )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                path.unlink()
            except OSError:
                pass
            raise
        return
    if change.post_bytes is not None:
        _kd_atomic_write_bytes(path, bytes(change.post_bytes))
        return
    atomic_write_text(path, change.post_text)


def _kd_atomic_write_bytes(path: Path, data: bytes) -> None:
    """原子写原始字节：同目录 .tmp → flush + fsync → os.replace → 父目录 fsync
    （与 shared.atomic_write_text 同纪律；二进制前像不走文本编码）。"""
    path = Path(path)
    tmp_path = path.parent / (path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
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
        pass  # 部分文件系统不支持目录 fsync；os.replace 本身已是原子操作
    finally:
        os.close(dir_fd)


def _kd_targets_at_snapshot(store: KdStore, changes, snapshot) -> bool:
    """实际磁盘状态判定：每个目标的 live SHA 是否仍等于其快照前像（含不存在）。

    崩溃清理只信真实磁盘状态，不信 helper 返回后的布尔标记 —— 原子写可能已完成
    os.replace 才抛错；任一目标偏离前像即保留 pending 记录。"""
    for change in changes:
        if kd_live_sha(store, change.relpath) != snapshot[change.relpath]["sha"]:
            return False
    return True


def _kd_undo_commit_locked(store: KdStore, entry: dict) -> None:
    """把 pending 条目翻成 committed 并按环上限驱逐（调用方持锁）。"""
    entry["state"] = KD_UNDO_STATE_COMMITTED
    kd_undo_write_entry(store, entry)
    kd_undo_evict(store)


def _kd_before_lock_hook(store: KdStore) -> None:
    """排他锁获取前的注入点（默认 no-op；测试用于模拟「计划已生成但尚未加锁」
    窗口内的外部并发写入——真实代码在锁内重算计划，因此该窗口内的写入会被
    SHA_PLAN 守卫检出为 STALE_BASE）。"""
    return None


def kd_apply_mutation(
    store: KdStore, op: str, changes=None, *, plan_token=None, flags=None, prepare=None
) -> dict:
    """受保护变更执行器（守卫优先 + 崩溃窗口协议 + 有界 undo 环，library 核心）。

    全程持阻塞排他 FileLock：
      0. 可选 `prepare(store)` 在**同一把锁内**重建完整变更计划（返回
         `(changes, plan_targets)`；`plan_targets` 为 token 应覆盖的完整目标集合，
         交由 SHA_PLAN 守卫与 token 做集合/哈希核对）——锁外不预检、不重算；
      1. 锁内只读快照每个目标文件当前字节与 SHA，并在内存构造 pending 条目
         （UNDO_TOO_LARGE 守卫按 prospective **committed** 态序列化大小计量）；
      2. 执行全部已注册守卫（INTERRUPTED_OP → SHA_PLAN → … → UNDO_TOO_LARGE）；
         任一拒绝即抛映射异常，0 磁盘写入、0 孤儿 pending 条目；
      3. 非 `no_undo` 时原子写 `state: pending` 条目；
      4. 逐文件在落盘前瞬时复核 live SHA 后写入 / 删除；
      5. 全部成功后条目翻 `committed` 并按环上限驱逐最旧 committed 条目。

    崩溃窗口：出错时按**真实磁盘状态**判定清理 —— 全部目标仍等于快照前像 →
    幂等 unlink pending（含 pending 写「已完成 replace 才抛错」的不确定写）；
    任一目标偏离前像 → 保留 pending（INTERRUPTED_OP 门控 + `kd_undo_resolve`）。
    """
    if not isinstance(op, str) or not op.strip():
        raise KdInvalidInputError("变更 op 名必须非空")
    flag_map = dict(flags or {})
    no_undo = bool(flag_map.get("no_undo"))
    _kd_before_lock_hook(store)
    with FileLock(store.lock_path):
        plan_targets = None
        if prepare is not None:
            prepared = prepare(store)
            changes, plan_targets = prepared[0], prepared[1]
        change_list = tuple(changes or ())
        if not change_list:
            raise KdInvalidInputError("变更计划不能为空")
        seen = set()
        for change in change_list:
            if not isinstance(change, KdFileChange):
                raise KdInvalidInputError(f"变更计划元素必须是 KdFileChange: {change!r}")
            if change.relpath in seen:
                raise KdInvalidInputError(f"变更计划重复目标: {change.relpath}")
            seen.add(change.relpath)
        snapshot = _kd_snapshot_changes(store, change_list)
        entry = None
        if no_undo:
            entry_bytes = 0
        else:
            entry = _kd_build_undo_entry(store, op, change_list, snapshot)
            # 守卫按「落盘后翻转成 committed 的真实大小」计量（"pending" → "committed"
            # 多 2 字节）；初始落盘仍写 pending 态序列化。
            prospective = dict(entry, state=KD_UNDO_STATE_COMMITTED)
            entry_bytes = len(_kd_undo_serialize(prospective).encode("utf-8"))
        ctx = KdGuardContext(
            store=store,
            op=op,
            changes=change_list,
            plan_token=plan_token,
            flags=flag_map,
            undo_entry_bytes=entry_bytes,
            extras={
                "snapshot": snapshot,
                "entry": entry,
                "plan_targets": plan_targets,
            },
        )
        kd_run_guards(ctx)
        applied_any = False
        try:
            if entry is not None:
                kd_undo_write_entry(store, entry)
            for change in change_list:
                try:
                    _kd_recheck_before_mutate(store, change)
                    _kd_apply_change(store, change)
                except _KdNoWriteStaleBaseError:
                    # 外部漂移且**已证明无写入**（落盘前复核失配 / O_EXCL create
                    # 碰撞）、本 op 此前也未落盘任何变更 → 没有需要恢复的写入，清理
                    # pending 条目，避免留下虚假的 INTERRUPTED_OP 门控。其它异常
                    # （含 os.replace 完成后才抛的 STALE_BASE）走外层真实磁盘状态判定。
                    if entry is not None and not applied_any:
                        kd_undo_unlink_entry(store, entry["entry_id"])
                    raise
                applied_any = True
            if entry is not None:
                _kd_undo_commit_locked(store, entry)
        except BaseException:
            # 按真实磁盘状态决定清理：全部目标未偏离快照前像 → 幂等 unlink pending
            # （pending 写可能已完成 replace 才抛错）；任一目标已变化 → 保留记录。
            if entry is not None and _kd_targets_at_snapshot(
                store, change_list, snapshot
            ):
                kd_undo_unlink_entry(store, entry["entry_id"])
            raise
    return {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "op": op,
        "undo_entry_id": entry["entry_id"] if entry is not None else None,
        "undo_state": KD_UNDO_STATE_COMMITTED if entry is not None else None,
        "files": [{"relpath": c.relpath, "kind": c.kind} for c in change_list],
    }


def _kd_undo_decode_pre_bytes(relpath: str, record: dict, pre_sha: str) -> bytes:
    encoded = record.get("pre_bytes")
    if not isinstance(encoded, str):
        raise KdInvalidInputError(f"undo 条目缺少 pre_bytes: {relpath}")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, TypeError):
        raise KdInvalidInputError(f"undo 条目 pre_bytes 非合法 base64: {relpath}")
    if hashlib.sha256(raw).hexdigest() != pre_sha:
        raise KdInvalidInputError(f"undo 条目 pre_bytes 与 pre_sha 不一致: {relpath}")
    return raw


def _kd_undo_entry_actions(store: KdStore, entry: dict, force: bool) -> list:
    """解析阶段一（0 写入）：校验条目结构、前像完整性与每文件 live 哈希纪律。

    可接受的 live 状态 = `pre_sha` 或 `intended_post_sha`（二者可为 None = 不存在）；
    第三状态 → KdStaleBaseError（exit 4），除非 `force`。
    前像载荷全程保持原始 `bytes`（含非 UTF-8 二进制资产）。返回
    [(relpath, action, payload_bytes | None, live_before)]。
    """
    files = entry.get("files")
    if not isinstance(files, dict) or not files:
        raise KdInvalidInputError(f"undo 条目缺少 files: {entry.get('entry_id')}")
    actions = []
    for relpath in sorted(files):
        record = files[relpath]
        if not isinstance(record, dict):
            raise KdInvalidInputError(f"undo 条目文件记录非法: {relpath}")
        _kd_validate_relpath(relpath)
        pre_sha = record.get("pre_sha")
        post_sha = record.get("intended_post_sha")
        if pre_sha is not None and not isinstance(pre_sha, str):
            raise KdInvalidInputError(f"undo 条目 pre_sha 非法: {relpath}")
        if post_sha is not None and not isinstance(post_sha, str):
            raise KdInvalidInputError(f"undo 条目 intended_post_sha 非法: {relpath}")
        live = kd_live_sha(store, relpath)
        if not force and live not in (pre_sha, post_sha):
            raise KdStaleBaseError(
                f"STALE_BASE: undo 目标已被外部修改（第三哈希）: {relpath} "
                f"live={live if live is not None else 'MISSING'} "
                f"pre={pre_sha if pre_sha is not None else 'MISSING'} "
                f"post={post_sha if post_sha is not None else 'MISSING'}；"
                "确认覆盖请使用 --force"
            )
        if pre_sha is None:
            action = "unchanged" if live is None else "deleted"
            actions.append((relpath, action, None, live))
            continue
        raw = _kd_undo_decode_pre_bytes(relpath, record, pre_sha)
        action = "unchanged" if live == pre_sha else "restored"
        actions.append((relpath, action, raw, live))
    return actions


def _kd_undo_apply_actions(store: KdStore, actions) -> list:
    """解析阶段二：按已校验的动作清单还原 pre 状态（删除新建文件 / 原子恢复字节前像）。"""
    rows = []
    for relpath, action, raw, live in actions:
        path = kd_store_relpath(store, relpath)
        if action == "deleted":
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        elif action == "restored":
            path.parent.mkdir(parents=True, exist_ok=True)
            _kd_atomic_write_bytes(path, raw)
        rows.append({"relpath": relpath, "action": action, "live_sha256_before": live})
    return rows


def _kd_undo_resolve_one(store: KdStore, entry: dict, force: bool) -> dict:
    if entry.get("schema_version") != KD_UNDO_SCHEMA_VERSION:
        raise KdSchemaVersionError(
            f"不支持的 undo 条目 schema_version: {entry.get('schema_version')!r}"
        )
    from_state = entry.get("state", "")
    actions = _kd_undo_entry_actions(store, entry, force)
    rows = _kd_undo_apply_actions(store, actions)
    kd_undo_unlink_entry(store, entry["entry_id"])
    return {
        "entry_id": entry["entry_id"],
        "op": entry.get("op", ""),
        "from_state": from_state,
        "files": rows,
    }


def _kd_undo_resolve_payload(resolved, remaining) -> dict:
    pending_left = sum(1 for e in remaining if e.get("state") == KD_UNDO_STATE_PENDING)
    committed_left = sum(
        1 for e in remaining if e.get("state") == KD_UNDO_STATE_COMMITTED
    )
    return {
        "schema_version": KD_SCHEMA_VERSION,
        "status": "OK",
        "resolved": resolved,
        "remaining_pending": pending_left,
        "remaining_committed": committed_left,
    }


def kd_undo_resolve(store: KdStore, *, force: bool = False) -> dict:
    """撤销解析引擎（library）：`pending` 条目优先于 `committed` 条目。

    - 存在 unresolved `pending` 条目时：按**新→旧**（后发生的崩溃先回退）逐条还原
      pre 状态并删除条目 —— 重叠 pending（A→B 后 B→C）时最新条目的回退恰好重建
      次旧条目期望的 live 状态，整批回退到最早的 pre；随后即返回（本次调用不再
      继续消耗 committed 条目）；
    - 无 pending 时：撤销最新一个 `committed` 条目；
    - 两条都没有 → KdNotFoundError（exit 5）。
    每个条目先做全文件校验再落盘：live 必须等于 `pre_sha` 或 `intended_post_sha`
    （含 None = 不存在），第三状态 → KdStaleBaseError（exit 4），除非 `force`。
    """
    with FileLock(store.lock_path):
        entries = kd_undo_list_entries(store)
        pending = [e for e in entries if e.get("state") == KD_UNDO_STATE_PENDING]
        if pending:
            resolved = [
                _kd_undo_resolve_one(store, entry, force)
                for entry in reversed(pending)
            ]
            return _kd_undo_resolve_payload(resolved, kd_undo_list_entries(store))
        committed = [e for e in entries if e.get("state") == KD_UNDO_STATE_COMMITTED]
        if not committed:
            raise KdNotFoundError("没有可撤销的 undo 条目")
        resolved = [_kd_undo_resolve_one(store, committed[-1], force)]
        return _kd_undo_resolve_payload(resolved, kd_undo_list_entries(store))


def _kd_undo_match_verdict(live, pre_sha, post_sha) -> str:
    """H2 预览匹配判词：pre / post / absent-mismatch（live 缺失但期望存在）/
    hash-mismatch（live 为第三哈希）。"""
    if live == pre_sha:
        return KD_UNDO_MATCH_PRE
    if live == post_sha:
        return KD_UNDO_MATCH_POST
    if live is None:
        return KD_UNDO_MATCH_ABSENT_MISMATCH
    return KD_UNDO_MATCH_HASH_MISMATCH


def _kd_undo_preview_rows(store: KdStore, entry: dict) -> list:
    files = entry.get("files")
    if not isinstance(files, dict):
        files = {}
    rows = []
    for relpath in sorted(files):
        record = files[relpath] if isinstance(files[relpath], dict) else {}
        pre_sha = record.get("pre_sha")
        post_sha = record.get("intended_post_sha")
        live = kd_live_sha(store, relpath)
        rows.append(
            {
                "relpath": relpath,
                "live_sha256": live,
                "pre_sha": pre_sha,
                "intended_post_sha": post_sha,
                "match": _kd_undo_match_verdict(live, pre_sha, post_sha),
            }
        )
    return rows


def kd_undo_discard_preview(store: KdStore, *, yes: bool = False) -> dict:
    """H2 非破坏性 abandon（library）：放弃最旧 unresolved `pending` 条目。

    - 产出受影响文件 live 状态行（relpath / live_sha256 / pre_sha /
      intended_post_sha / match），全程 0 工作区写入；
    - `yes=False`：返回 `consent_required: True`（M6 映射 exit 2 USAGE_ERROR），
      0 磁盘变更（不删条目、不写日志）；
    - `yes=True`：摘要追加到 `.kd/undo/discarded.log`（JSON Lines 审计）后删除该
      pending 条目，不触碰任何工作区文件；其下的 committed 历史随即可被
      `kd_undo_resolve` 触达；
    - 没有任何 pending 条目 → KdNotFoundError（exit 5）。
    """
    with FileLock(store.lock_path):
        pending = kd_undo_pending_entries(store)
        if not pending:
            raise KdNotFoundError("没有未解决的 pending undo 条目")
        entry = pending[0]
        rows = _kd_undo_preview_rows(store, entry)
        payload = {
            "schema_version": KD_SCHEMA_VERSION,
            "status": "OK",
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "created_at": entry.get("created_at", ""),
            "files": rows,
            "consent_required": not yes,
            "discarded": False,
            "remaining_pending": len(pending),
        }
        if not yes:
            return payload
        log_path = store.undo_dir / KD_UNDO_DISCARD_LOG_NAME
        log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "discarded_at": _kd_undo_utc_now(),
            "entry_id": entry["entry_id"],
            "op": entry.get("op", ""),
            "created_at": entry.get("created_at", ""),
            "files": rows,
        }
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
        kd_undo_unlink_entry(store, entry["entry_id"])
        payload["consent_required"] = False
        payload["discarded"] = True
        payload["log_path"] = str(log_path)
        payload["remaining_pending"] = len(pending) - 1
        return payload


kd_register_guard(KD_GUARD_INTERRUPTED_OP, _kd_guard_interrupted_op)
