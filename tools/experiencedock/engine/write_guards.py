# ===================== ed L3.5: 守卫优先写框架（C3） =====================
# 守卫在排他 FileLock 内、任何磁盘写入之前按固定顺序执行：
#   1. INTERRUPTED_OP（未决 pending undo / purge-pending.json）
#   2. SHA_PLAN（--base-sha / plan_token CAS，失配 → EdStaleBaseError，exit 4）
#   3. ORIGIN（external/tool 恒拒，exit 7）→ SYNTAX（载荷全文语法校验，exit 7）
#   4. UNDO_TOO_LARGE（本次将创建的 undo 条目超过 5 MB 上限，exit 7）
# 任一拒绝：0 磁盘写入、0 孤儿 pending 条目。

ED_GUARD_INTERRUPTED_OP = "INTERRUPTED_OP"
ED_GUARD_SHA_PLAN = "SHA_PLAN"
ED_GUARD_ORIGIN = "ORIGIN"
ED_GUARD_SYNTAX = "SYNTAX"
ED_GUARD_UNDO_TOO_LARGE = "UNDO_TOO_LARGE"

ED_GUARD_ORDER = (
    ED_GUARD_INTERRUPTED_OP,
    ED_GUARD_SHA_PLAN,
    ED_GUARD_ORIGIN,
    ED_GUARD_SYNTAX,
    ED_GUARD_UNDO_TOO_LARGE,
)

# undo 环上限（write_guards 的 UNDO_TOO_LARGE 守卫与 undo 的环驱逐共用）。
ED_UNDO_MAX_ENTRIES = 5
ED_UNDO_MAX_BYTES = 5 * 1024 * 1024

ED_ALLOWED_ORIGINS = ("user_direct", "confirmed")
ED_REJECTED_ORIGINS = ("external", "tool")

ED_FILE_KIND_REPLACE = "replace"
ED_FILE_KIND_CREATE = "create"
ED_FILE_KIND_DELETE = "delete"


class EdStaleBaseError(EdError):
    """CAS 失配（--base-sha / plan_token / 落盘前复核）→ exit 4。"""


class EdGuardError(EdInvalidInputError):
    """守卫拒绝（exit-code family 7），携带结构化 code。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


class EdUsageError(EdError):
    """CLI 用法错误（handler 内显式拒绝，如缺少确认标志）→ exit 2。"""


def ed_exit_code_for(exc) -> int:
    """把 ed 异常映射为 CLI 退出码契约值（后续 CLI 里程碑直接复用）。"""
    if isinstance(exc, EdUsageError):
        return EXIT_USAGE_ERROR
    if isinstance(exc, EdUninitializedStoreError):
        return EXIT_UNINITIALIZED_STORE
    if isinstance(exc, EdStaleBaseError):
        return EXIT_STALE_BASE
    if isinstance(exc, EdNotFoundError):
        return EXIT_NOT_FOUND
    if isinstance(exc, EdSchemaVersionError):
        return EXIT_SCHEMA_VERSION
    if isinstance(exc, EdInvalidInputError):
        return EXIT_INVALID_INPUT
    return EXIT_ERROR


def ed_validate_store_relpath(relpath) -> str:
    """store 相对路径静态校验（fail closed）：非空 str、非绝对、无反斜杠、无空段/./..。"""
    if not isinstance(relpath, str) or not relpath:
        raise EdInvalidInputError(f"非法 store 相对路径: {relpath!r}")
    if relpath.startswith("/") or "\\" in relpath:
        raise EdInvalidInputError(
            f"非法 store 相对路径（禁止绝对路径/反斜杠）: {relpath!r}"
        )
    if any(part in ("", ".", "..") for part in relpath.split("/")):
        raise EdInvalidInputError(
            f"非法 store 相对路径（禁止空段/./..）: {relpath!r}"
        )
    return relpath


def ed_store_relpath(store: EdStore, relpath) -> Path:
    """把 store 相对路径解析为绝对路径；越界/非法 fail closed。"""
    ed_validate_store_relpath(relpath)
    return store.root / relpath


def ed_live_sha(store: EdStore, relpath):
    """目标文件当前 live SHA-256；缺失返回 None（只读）。"""
    path = ed_store_relpath(store, relpath)
    if not path.is_file():
        return None
    return file_sha256(path)


@dataclass
class EdFileChange:
    """单文件变更计划（守卫与 undo 的基本单元；字段语法在 SYNTAX 守卫统一校验）。"""

    relpath: object
    kind: object = ED_FILE_KIND_REPLACE
    expected_sha: object = None
    post_text: object = None


@dataclass
class EdGuardContext:
    """一次受保护变更的守卫上下文（只读；守卫绝不得写盘）。"""

    store: EdStore
    op: str
    changes: tuple = ()
    origin: object = "user_direct"
    base_sha: object = None
    plan_token: object = None
    flags: object = None
    undo_entry_bytes: int = 0
    extras: object = None

    def __post_init__(self):
        if self.flags is None:
            self.flags = {}
        if self.extras is None:
            self.extras = {}


_ED_GUARD_REGISTRY = {}


def ed_register_guard(name: str, guard_fn) -> None:
    if not isinstance(name, str) or not name:
        raise EdInvalidInputError("守卫名必须为非空字符串")
    if not callable(guard_fn):
        raise EdInvalidInputError(f"守卫 {name} 必须可调用")
    _ED_GUARD_REGISTRY[name] = guard_fn


def ed_unregister_guard(name: str) -> bool:
    return _ED_GUARD_REGISTRY.pop(name, None) is not None


def ed_registered_guards() -> list:
    ordered = [name for name in ED_GUARD_ORDER if name in _ED_GUARD_REGISTRY]
    ordered.extend(name for name in _ED_GUARD_REGISTRY if name not in ED_GUARD_ORDER)
    return ordered


def ed_run_write_guards(ctx: EdGuardContext, only=None) -> None:
    """按 ED_GUARD_ORDER 执行已注册守卫（`only` 可限定子集，仍保持既定顺序）。"""
    names = ed_registered_guards()
    if only is not None:
        wanted = set(only)
        names = [name for name in names if name in wanted]
    for name in names:
        _ED_GUARD_REGISTRY[name](ctx)


# ---- 守卫实现 ----


def _ed_guard_interrupted_op(ctx: EdGuardContext) -> None:
    if (ctx.flags or {}).get("ignore_interrupted"):
        return
    info = ed_interrupted_ops(ctx.store)
    if info["pending_undo"] or info["purge_pending"]:
        parts = []
        if info["pending_undo"]:
            parts.append("pending undo: " + ", ".join(info["pending_undo"]))
        if info["purge_pending"]:
            parts.append("purge-pending.json")
        raise EdGuardError(
            ED_GUARD_INTERRUPTED_OP,
            f"存在未解决的崩溃意图文件（{'；'.join(parts)}）；"
            "先用 experiencedock undo/--discard-pending 或 purge --resume 清理",
        )


def _ed_valid_change_relpath(change) -> bool:
    if not isinstance(change, EdFileChange):
        return False
    try:
        ed_validate_store_relpath(change.relpath)
    except EdInvalidInputError:
        return False
    return True


def _ed_guard_sha_plan(ctx: EdGuardContext) -> None:
    """base_sha / plan_token CAS 与逐文件 expected_sha 校验（只读）。"""
    changes = list(ctx.changes or ())
    if ctx.base_sha is not None:
        if not isinstance(ctx.base_sha, str) or not ctx.base_sha.strip():
            raise EdInvalidInputError("--base-sha 必须是非空字符串")
        valid_changes = [c for c in changes if _ed_valid_change_relpath(c)]
        if len(valid_changes) == 1:
            live = ed_live_sha(ctx.store, valid_changes[0].relpath)
            if live is None or live != ctx.base_sha:
                raise EdStaleBaseError(
                    f"STALE_BASE: {valid_changes[0].relpath} base={ctx.base_sha} "
                    f"live={live if live is not None else 'MISSING'}"
                )
    if ctx.plan_token is not None:
        if not isinstance(ctx.plan_token, dict) or not ctx.plan_token:
            raise EdInvalidInputError(
                "plan_token 必须是非空 {relpath: sha256|null} 映射"
            )
        for relpath, expected in ctx.plan_token.items():
            ed_validate_store_relpath(relpath)
            if expected is not None and (
                not isinstance(expected, str) or not expected.strip()
            ):
                raise EdInvalidInputError(
                    f"plan_token 值非法: {relpath}={expected!r}"
                )
            live = ed_live_sha(ctx.store, relpath)
            if live != expected:
                raise EdStaleBaseError(
                    f"STALE_BASE: plan_token 失配 {relpath} "
                    f"plan={expected if expected is not None else 'MISSING'} "
                    f"live={live if live is not None else 'MISSING'}"
                )
    for change in changes:
        if not _ed_valid_change_relpath(change):
            continue
        if change.kind == ED_FILE_KIND_CREATE:
            live = ed_live_sha(ctx.store, change.relpath)
            if live is not None:
                raise EdStaleBaseError(
                    f"STALE_BASE: 目标已存在，拒绝 create: {change.relpath} live={live}"
                )
            continue
        if change.kind in (ED_FILE_KIND_REPLACE, ED_FILE_KIND_DELETE):
            expected = change.expected_sha
            if isinstance(expected, str) and expected.strip():
                live = ed_live_sha(ctx.store, change.relpath)
                if live is None or live != expected:
                    raise EdStaleBaseError(
                        f"STALE_BASE: {change.relpath} base={expected} "
                        f"live={live if live is not None else 'MISSING'}"
                    )


def _ed_guard_origin(ctx: EdGuardContext) -> None:
    origin = ctx.origin
    if origin in ED_REJECTED_ORIGINS:
        raise EdGuardError(
            ED_GUARD_ORIGIN,
            f"origin={origin} 恒拒（Agent 政策门禁，非密码学证明）；"
            f"允许值: {'/'.join(ED_ALLOWED_ORIGINS)}",
        )
    if origin not in ED_ALLOWED_ORIGINS:
        raise EdGuardError(
            ED_GUARD_ORIGIN,
            f"origin 非法: {origin!r}；允许值: {'/'.join(ED_ALLOWED_ORIGINS)}",
        )


def _ed_validate_markdown_payload(relpath: str, post_text: str) -> None:
    parts = relpath.split("/")
    if (
        len(parts) != 2
        or parts[0] not in ("entities", "lessons")
        or not parts[1].endswith(".md")
    ):
        raise EdGuardError(
            ED_GUARD_SYNTAX,
            f"受保护写入仅允许 entities/<id>.md 或 lessons/<id>.md: {relpath}",
        )
    doc_id = parts[1][:-3]
    if not DOC_ID_RE.fullmatch(doc_id):
        raise EdGuardError(
            ED_GUARD_SYNTAX, f"doc_id 违反语法 {DOC_ID_RE.pattern}: {doc_id!r}"
        )
    try:
        if parts[0] == "entities":
            parse_entity_text(post_text, doc_id=doc_id)
        else:
            parse_lesson_text(post_text, doc_id=doc_id)
    except EdError as exc:
        raise EdGuardError(ED_GUARD_SYNTAX, str(exc)) from exc


def _ed_guard_syntax(ctx: EdGuardContext) -> None:
    changes = list(ctx.changes or ())
    if not changes:
        raise EdGuardError(ED_GUARD_SYNTAX, "变更计划不能为空")
    seen = set()
    for change in changes:
        if not isinstance(change, EdFileChange):
            raise EdGuardError(
                ED_GUARD_SYNTAX, f"变更计划元素必须是 EdFileChange: {change!r}"
            )
        try:
            relpath = ed_validate_store_relpath(change.relpath)
        except EdInvalidInputError as exc:
            raise EdGuardError(ED_GUARD_SYNTAX, str(exc)) from exc
        if change.kind not in (
            ED_FILE_KIND_REPLACE,
            ED_FILE_KIND_CREATE,
            ED_FILE_KIND_DELETE,
        ):
            raise EdGuardError(
                ED_GUARD_SYNTAX, f"未知变更类型: {change.kind!r}"
            )
        if relpath in seen:
            raise EdGuardError(ED_GUARD_SYNTAX, f"变更计划重复目标: {relpath}")
        seen.add(relpath)
        if change.kind == ED_FILE_KIND_CREATE:
            if change.expected_sha is not None:
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"create 变更不得携带 base SHA: {relpath}"
                )
            if not isinstance(change.post_text, str):
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"create 变更缺少字符串 post_text: {relpath}"
                )
            _ed_validate_markdown_payload(relpath, change.post_text)
        elif change.kind == ED_FILE_KIND_REPLACE:
            if not isinstance(change.expected_sha, str) or not change.expected_sha.strip():
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"replace 变更必须提供 base SHA: {relpath}"
                )
            if not isinstance(change.post_text, str):
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"replace 变更缺少字符串 post_text: {relpath}"
                )
            _ed_validate_markdown_payload(relpath, change.post_text)
        else:
            if not isinstance(change.expected_sha, str) or not change.expected_sha.strip():
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"delete 变更必须提供 base SHA: {relpath}"
                )
            if change.post_text is not None:
                raise EdGuardError(
                    ED_GUARD_SYNTAX, f"delete 变更不得携带 post 内容: {relpath}"
                )
            parts = relpath.split("/")
            if (
                len(parts) != 2
                or parts[0] not in ("entities", "lessons")
                or not parts[1].endswith(".md")
                or not DOC_ID_RE.fullmatch(parts[1][:-3])
            ):
                raise EdGuardError(
                    ED_GUARD_SYNTAX,
                    f"受保护删除仅允许 entities/<id>.md 或 lessons/<id>.md: {relpath}",
                )


def _ed_guard_undo_too_large(ctx: EdGuardContext) -> None:
    if (ctx.flags or {}).get("no_undo"):
        return
    if ctx.undo_entry_bytes > ED_UNDO_MAX_BYTES:
        raise EdGuardError(
            ED_GUARD_UNDO_TOO_LARGE,
            f"undo 载荷 {ctx.undo_entry_bytes} 字节超过上限 {ED_UNDO_MAX_BYTES} 字节；"
            "可显式 no_undo 跳过 undo 记录",
        )


ed_register_guard(ED_GUARD_INTERRUPTED_OP, _ed_guard_interrupted_op)
ed_register_guard(ED_GUARD_SHA_PLAN, _ed_guard_sha_plan)
ed_register_guard(ED_GUARD_ORIGIN, _ed_guard_origin)
ed_register_guard(ED_GUARD_SYNTAX, _ed_guard_syntax)
ed_register_guard(ED_GUARD_UNDO_TOO_LARGE, _ed_guard_undo_too_large)


# ---- 受保护变更执行器（守卫优先 + 两阶段 undo + 写后索引/地图同步） ----


def ed_verify_base_sha(store: EdStore, relpath, base_sha) -> str:
    """单文件 base-SHA 守卫辅助：live 必须等于 base_sha；违规抛结构化错误。"""
    ed_validate_store_relpath(relpath)
    if not isinstance(base_sha, str) or not base_sha.strip():
        raise EdInvalidInputError(f"现有文件写入必须提供非空 --base-sha: {relpath}")
    live = ed_live_sha(store, relpath)
    if live is None or live != base_sha:
        raise EdStaleBaseError(
            f"STALE_BASE: {relpath} base={base_sha} "
            f"live={live if live is not None else 'MISSING'}"
        )
    return live


def _ed_snapshot_changes(store: EdStore, changes) -> dict:
    snapshot = {}
    for change in changes:
        path = ed_store_relpath(store, change.relpath)
        if path.is_file():
            raw = path.read_bytes()
            snapshot[change.relpath] = {
                "sha": hashlib.sha256(raw).hexdigest(),
                "raw": raw,
            }
        else:
            snapshot[change.relpath] = {"sha": None, "raw": None}
    return snapshot


def _ed_targets_at_snapshot(store: EdStore, changes, snapshot) -> bool:
    for change in changes:
        current = snapshot[change.relpath]
        if ed_live_sha(store, change.relpath) != current["sha"]:
            return False
    return True


def _ed_recheck_before_mutate(store: EdStore, change: EdFileChange) -> None:
    live = ed_live_sha(store, change.relpath)
    if change.kind == ED_FILE_KIND_CREATE:
        if live is not None:
            raise EdStaleBaseError(
                f"STALE_BASE: 目标已存在，拒绝 create: {change.relpath} live={live}"
            )
        return
    if live is None or live != change.expected_sha:
        raise EdStaleBaseError(
            f"STALE_BASE: {change.relpath} base={change.expected_sha} "
            f"live={live if live is not None else 'MISSING'}"
        )


def _ed_apply_change(store: EdStore, change: EdFileChange) -> None:
    path = ed_store_relpath(store, change.relpath)
    if change.kind == ED_FILE_KIND_DELETE:
        try:
            path.unlink()
        except FileNotFoundError:
            raise EdStaleBaseError(f"STALE_BASE: 目标不存在，拒绝 delete: {change.relpath}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if change.kind == ED_FILE_KIND_CREATE:
        data = change.post_text.encode("utf-8")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            raise EdStaleBaseError(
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
    atomic_write_text_unique(path, change.post_text)


def ed_apply_guarded_write(
    store: EdStore,
    op: str,
    changes,
    *,
    origin="user_direct",
    base_sha=None,
    plan_token=None,
    no_undo: bool = False,
    flags=None,
    lock_already_held: bool = False,
    no_map_sync: bool = False,
) -> dict:
    """受保护变更执行器：排他锁内按既定顺序过守卫 → pending undo → 落盘 →
    漂移追赶（lock_already_held）+ 索引同步 → 提交 undo → 2B 地图刷新 seam。
    任一守卫拒绝 0 写盘。"""
    require_initialized(store)
    if not isinstance(op, str) or not op.strip():
        raise EdInvalidInputError("变更 op 名必须非空")
    change_list = tuple(changes or ())
    flag_map = dict(flags or {})
    if no_undo:
        flag_map["no_undo"] = True

    def _run_locked() -> dict:
        ctx = EdGuardContext(
            store=store,
            op=op,
            changes=change_list,
            origin=origin,
            base_sha=base_sha,
            plan_token=plan_token,
            flags=flag_map,
        )
        # 阶段一：INTERRUPTED_OP → SHA_PLAN → ORIGIN → SYNTAX（均为只读）
        ed_run_write_guards(
            ctx,
            only=(
                ED_GUARD_INTERRUPTED_OP,
                ED_GUARD_SHA_PLAN,
                ED_GUARD_ORIGIN,
                ED_GUARD_SYNTAX,
            ),
        )
        snapshot = _ed_snapshot_changes(store, change_list)
        entry = None
        entry_committed = False
        entry_bytes = 0
        if not no_undo:
            entry = _ed_undo_build_entry(store, op, change_list, snapshot)
            prospective = dict(entry, state=ED_UNDO_STATE_COMMITTED)
            entry_bytes = len(_ed_undo_serialize(prospective).encode("utf-8"))
        ctx.undo_entry_bytes = entry_bytes
        ctx.extras = {"snapshot": snapshot, "entry": entry}
        # 阶段二：UNDO_TOO_LARGE
        ed_run_write_guards(ctx, only=(ED_GUARD_UNDO_TOO_LARGE,))
        try:
            if entry is not None:
                ed_undo_write_pending_entry(store, entry)
            for change in change_list:
                _ed_recheck_before_mutate(store, change)
                _ed_apply_change(store, change)
            # F1 绑定顺序：Markdown 写 → undo COMMIT → 同锁漂移追赶 + 索引同步 →
            # 2B 地图刷新（统一入口 lock_already_held 变体，绝不二次 flock）
            if entry is not None:
                _ed_undo_commit_entry_locked(store, entry["entry_id"])
                entry_committed = True
            prep = ed_prepare_read(
                store,
                lock_already_held=True,
                map_reason="post_write",
                force_map_refresh=True,
                no_map_sync=no_map_sync,
            )
        except BaseException as exc:
            if entry is not None and _ed_targets_at_snapshot(
                store, change_list, snapshot
            ):
                try:
                    ed_undo_remove_pending_locked(store, entry["entry_id"])
                except OSError:
                    pass
            raise
        return {
            "schema_version": EXPERIENCEDOCK_SCHEMA_VERSION,
            "status": "OK",
            "op": op,
            "origin": origin,
            "undo_entry_id": entry["entry_id"] if entry is not None else None,
            "undo_state": ED_UNDO_STATE_COMMITTED if entry is not None else None,
            "files": [
                {"relpath": change.relpath, "kind": change.kind}
                for change in change_list
            ],
            "map_refreshed": bool(prep.get("map_refreshed", False)),
        }

    if lock_already_held:
        return _run_locked()
    with FileLock(ed_lock_path(store)):
        return _run_locked()
