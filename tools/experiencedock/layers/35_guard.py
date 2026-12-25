# ===================== ed L3.5: 守卫优先写框架（C3） =====================
# 守卫在排他 FileLock 内、任何磁盘写入之前按固定顺序执行：
#   1. INTERRUPTED_OP（未决 pending undo / purge-pending.json）
#   2. SHA_PLAN（--base-sha / plan_token CAS，失配 → EdStaleBaseError，exit 4）
#   3. ORIGIN（external/tool 恒拒，exit 7）→ SYNTAX（载荷全文语法校验，exit 7）
#   4. UNDO_TOO_LARGE（本次将创建的 undo 条目超过 5 MB 上限，exit 7）
# 任一拒绝：0 磁盘写入、0 孤儿 pending 条目。

import stat as stat_module  # 标准库；回滚快照判定地图目标文件类型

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

# undo 环上限（35_guard 的 UNDO_TOO_LARGE 守卫与 40_undo 的环驱逐共用）。
ED_UNDO_MAX_ENTRIES = 5
ED_UNDO_MAX_BYTES = 5 * 1024 * 1024

ED_ALLOWED_ORIGINS = ("user_direct", "confirmed", "migrated")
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
    ed_guard_rollback_pending(ctx.store)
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


def _ed_restore_path_bytes(path: Path, raw: bytes) -> None:
    """把 `raw` 原子写回 `path`；符号链接路径写入其真实目标（不替换链接）。"""
    if path.is_symlink():
        real = _resolve_symlink_target(path)
        if not real.parent.is_dir():
            raise OSError(f"符号链接真实目标父目录不存在: {real}")
        _ed_atomic_write_bytes(real, raw)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _ed_atomic_write_bytes(path, raw)


def _ed_path_absent(path) -> bool:
    """仅 ENOENT/ENOTDIR 视为缺失；其它 stat 错误上抛（绝不把不可访问当作缺失）。"""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _ed_capture_map_target(target: Path) -> dict:
    """单个地图目标前像：存在性、链接值（readlink）、最终目标路径与字节。

    `raw=None` 仅表示缺失或悬空链接；任何读取错误 / 非普通文件一律上抛。
    """
    state = {"exists": False, "link": None, "real": None, "raw": None}
    if _ed_path_absent(target):
        return state
    state["exists"] = True
    real = target
    if os.path.islink(target):
        state["link"] = os.readlink(target)
        real = _resolve_symlink_target(target)
        state["real"] = str(real)
    try:
        info = os.stat(real)
    except FileNotFoundError:
        if state["link"] is None:
            raise
        return state
    if not stat_module.S_ISREG(info.st_mode):
        raise OSError(f"地图目标不是普通文件: {real}")
    state["raw"] = real.read_bytes()
    return state


def _ed_capture_rollback_state(store: EdStore) -> dict:
    """迁移专用 pre-apply 状态快照（内存）：index DB(+wal/shm)、绑定地图、undo 环。

    fail-closed：任何枚举/读取错误抛结构化错误（调用方尚未写盘），绝不降级为缺失。
    """
    try:
        db_path = store.db_path
        db_files = {}
        for role, path in (
            ("db", db_path),
            ("wal", Path(str(db_path) + "-wal")),
            ("shm", Path(str(db_path) + "-shm")),
        ):
            db_files[role] = path.read_bytes() if path.is_file() else None
        bound = _ed_bound_map_paths(
            store, ed_load_managed_maps(strict=True), strict=True
        )
        map_files = {str(target): _ed_capture_map_target(target) for target in bound}
        undo_files = {}
        if store.undo_dir.is_dir():
            for path in sorted(store.undo_dir.iterdir()):
                if path.is_file():
                    undo_files[path.name] = path.read_bytes()
    except (OSError, RuntimeError) as exc:
        raise EdError(
            f"ROLLBACK_CAPTURE_FAILED: 无法完整快照 pre-apply 状态，已中止（零写盘）: {exc}"
        ) from exc
    return {"db_files": db_files, "map_files": map_files, "undo_files": undo_files}


def _ed_restore_changes(store: EdStore, changes, snapshot: dict) -> list:
    """按快照前像还原 Markdown 目标并校验；返回 `[(target, error)]`。"""
    failures = []
    for change in reversed(list(changes)):
        info = snapshot.get(change.relpath)
        if info is None:
            continue
        path = ed_store_relpath(store, change.relpath)
        raw = info.get("raw")
        try:
            if raw is None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            elif not (path.is_file() and file_sha256(path) == info.get("sha")):
                path.parent.mkdir(parents=True, exist_ok=True)
                _ed_restore_path_bytes(path, raw)
        except Exception as exc:
            failures.append((change.relpath, str(exc)))
    for change in changes:
        info = snapshot.get(change.relpath)
        if info is None:
            continue
        path = ed_store_relpath(store, change.relpath)
        try:
            current = path.read_bytes() if path.is_file() else None
        except Exception as exc:
            failures.append((change.relpath, f"回滚校验读取失败: {exc}"))
            continue
        if current != info.get("raw"):
            failures.append((change.relpath, "未恢复到前像字节"))
    return failures


def _ed_restore_db_state(store: EdStore, pre_state: dict) -> list:
    failures = []
    db_path = store.db_path
    for role, target in (
        ("db", db_path),
        ("wal", Path(str(db_path) + "-wal")),
        ("shm", Path(str(db_path) + "-shm")),
    ):
        label = f".ed/experiencedock.db[{role}]"
        raw = pre_state["db_files"].get(role)
        try:
            if raw is None:
                if target.exists():
                    target.unlink()
            elif not (target.is_file() and target.read_bytes() == raw):
                target.parent.mkdir(parents=True, exist_ok=True)
                _ed_atomic_write_bytes(target, raw)
        except Exception as exc:
            failures.append((label, str(exc)))
        try:
            current = target.read_bytes() if target.is_file() else None
        except Exception as exc:
            failures.append((label, f"回滚校验读取失败: {exc}"))
            continue
        if current != raw:
            failures.append((label, "未恢复到前像字节"))
    return failures


def _ed_restore_map_target(target: Path, state: dict) -> None:
    """按前像还原单个地图目标；读不了现状即抛错，绝不删除前像中存在的普通文件。"""
    raw = state["raw"]
    if not state["exists"]:
        if not _ed_path_absent(target):
            os.unlink(target)
        return
    if state["link"] is None:
        if (
            os.path.islink(target)
            or _ed_path_absent(target)
            or target.read_bytes() != raw
        ):
            _ed_atomic_write_bytes(target, raw)  # os.replace 不跟随链接
        return
    if not (os.path.islink(target) and os.readlink(target) == state["link"]):
        if not _ed_path_absent(target):
            os.unlink(target)
        os.symlink(state["link"], target)
    real = Path(state["real"])
    if raw is None:
        if not _ed_path_absent(real):
            os.unlink(real)  # 经悬空链接写出的新目标
    elif _ed_path_absent(real) or real.read_bytes() != raw:
        _ed_atomic_write_bytes(real, raw)


def _ed_restore_map_state(pre_state: dict) -> list:
    failures = []
    for key, state in pre_state["map_files"].items():
        target = Path(key)
        try:
            _ed_restore_map_target(target, state)
        except Exception as exc:
            failures.append((key, str(exc)))
        try:
            if _ed_capture_map_target(target) != state:
                failures.append((key, "未恢复到前像（链接/字节/存在性）"))
        except Exception as exc:
            failures.append((key, f"回滚校验读取失败: {exc}"))
    return failures


def _ed_write_rollback_marker(store: EdStore, entry_id, failures):
    """写恢复标记并做字节复核；成功返回 None，否则返回失败原因（绝不静默）。"""
    try:
        path = ed_rollback_pending_path(store)
        payload = {
            "schema_version": 1,
            "op": "migrate-janus",
            "entry_id": entry_id,
            "created_at": ed_now_iso(),
            "incomplete_targets": sorted({target for target, _msg in failures}),
            "errors": [f"{target}: {msg}" for target, msg in failures],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text_unique(path, text)
        if path.read_bytes() != text.encode("utf-8"):
            return "写后字节复核不一致"
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _ed_ensure_pending_blocker(store: EdStore, entry):
    """恢复标记写不出时保留/复原本次 pending 条目阻断写入；成功返回 None。"""
    if entry is None:
        return "本次操作没有 undo 条目"
    try:
        pending = _ed_undo_pending_path(store, entry["entry_id"])
        committed = _ed_undo_committed_path(store, entry["entry_id"])
        if not pending.is_file():
            if committed.is_file():
                os.replace(committed, pending)  # 纯元数据操作，磁盘满时仍可成功
            else:
                ed_undo_write_pending_entry(store, entry)
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _ed_restore_undo_state(store: EdStore, pre_state: dict, entry_id) -> list:
    """还原 `.ed/undo/` 前像：先补回被驱逐/必需的快照文件，再无条件清本 op 标记；
    只有全部无错时才删除快照之后新建的文件并校验目录字节一致。"""
    failures = []
    undo_dir = store.undo_dir
    keep = pre_state["undo_files"]
    try:
        undo_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return [(".ed/undo", str(exc))]
    for name in sorted(keep):
        raw = keep[name]
        path = undo_dir / name
        try:
            if not (path.is_file() and path.read_bytes() == raw):
                _ed_atomic_write_bytes(path, raw)
        except Exception as exc:
            failures.append((f".ed/undo/{name}", str(exc)))
    if failures:
        return failures
    if entry_id is not None:
        for marker in (
            _ed_undo_pending_path(store, entry_id),
            _ed_undo_committed_path(store, entry_id),
        ):
            if marker.name in keep:
                continue
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                failures.append((f".ed/undo/{marker.name}", str(exc)))
    if failures:
        return failures
    try:
        for path in sorted(undo_dir.iterdir()):
            if path.is_dir() or path.name in keep:
                continue
            path.unlink()
    except OSError as exc:
        failures.append((".ed/undo", str(exc)))
        return failures
    try:
        current = {
            path.name: path.read_bytes()
            for path in sorted(undo_dir.iterdir())
            if path.is_file()
        }
    except OSError as exc:
        failures.append((".ed/undo", f"回滚校验读取失败: {exc}"))
        return failures
    if current != keep:
        failures.append((".ed/undo", "未恢复到前像字节"))
    return failures


def _ed_rollback_on_failure(
    store: EdStore, changes, snapshot: dict, pre_state: dict, entry
) -> str:
    """迁移专用全量回滚：Markdown + index DB(+wal/shm) + 绑定地图 + undo 环。

    返回空串 = 完整恢复；非空 = 追加到原错误消息的失败后缀（此时已留阻断标记，
    或明确声明未能阻断）。任何阶段失败都不做破坏性 undo 清理。
    """
    entry_id = entry["entry_id"] if entry is not None else None
    failures = []
    try:
        failures.extend(_ed_restore_changes(store, changes, snapshot))
        failures.extend(_ed_restore_db_state(store, pre_state))
        failures.extend(_ed_restore_map_state(pre_state))
        if not failures:
            failures.extend(_ed_restore_undo_state(store, pre_state, entry_id))
    except BaseException as exc:
        failures.append(("rollback", f"回滚过程异常 {type(exc).__name__}: {exc}"))
    if not failures:
        return ""
    detail = "；".join(f"{target}: {msg}" for target, msg in failures)
    marker = f".ed/undo/{ED_ROLLBACK_PENDING_NAME}"
    marker_error = _ed_write_rollback_marker(store, entry_id, failures)
    if marker_error is None:
        note = f"已保留恢复标记 {marker}"
    else:
        note = f"恢复标记 {marker} 写入失败: {marker_error}"
        blocker_error = _ed_ensure_pending_blocker(store, entry)
        if blocker_error is None:
            note += f"；pending 条目 {entry_id} 仍在，后续写入保持阻断"
        else:
            note += f"；且无法保留 pending 条目（{blocker_error}），后续写入未被阻断，请立即人工恢复"
    return f"；回滚未完成（状态未完整恢复，{note}）: {detail}"


def _ed_rollback_and_annotate(
    exc: BaseException, store: EdStore, changes, snapshot: dict, pre_state: dict, entry
) -> None:
    """执行回滚；完整恢复则返回（调用方原样 re-raise），否则抛出带失败明细的原异常。"""
    suffix = _ed_rollback_on_failure(store, changes, snapshot, pre_state, entry)
    if not suffix:
        return
    cause = EdError(f"回滚失败{suffix}")
    if isinstance(exc, OSError) and exc.strerror is not None:
        exc.strerror = f"{exc.strerror}{suffix}"  # OSError 的 str() 不读 args
    elif exc.args and isinstance(exc.args[0], str):
        exc.args = (exc.args[0] + suffix,) + exc.args[1:]
    else:
        exc.args = (str(exc) + suffix,)
    if suffix not in str(exc):
        raise EdError(str(exc) + suffix) from exc
    raise exc from cause


def _ed_raise_on_map_errors(prep: dict) -> None:
    errors = prep.get("map_errors")
    if errors:
        raise EdError("MAP_REFRESH_FAILED: " + "；".join(errors))


def ed_apply_migration_refresh(store: EdStore, *, no_map_sync: bool = False) -> dict:
    """零变更迁移 apply：仅追赶/刷新，同样过中断门禁并受全量回滚保护。"""
    require_initialized(store)
    with FileLock(ed_lock_path(store)):
        ed_run_write_guards(
            EdGuardContext(store=store, op="migrate-janus"),
            only=(ED_GUARD_INTERRUPTED_OP,),
        )
        pre_state = _ed_capture_rollback_state(store)
        try:
            prep = ed_prepare_read(
                store,
                lock_already_held=True,
                map_reason="migrate_janus",
                force_map_refresh=True,
                no_map_sync=no_map_sync,
            )
            _ed_raise_on_map_errors(prep)
        except BaseException as exc:
            _ed_rollback_and_annotate(exc, store, (), {}, pre_state, None)
            raise
        return prep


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
    rollback_on_failure: bool = False,
) -> dict:
    """受保护变更执行器：排他锁内按既定顺序过守卫 → pending undo → 落盘 →
    漂移追赶（lock_already_held）+ 索引同步 → 提交 undo → 2B 地图刷新 seam。
    任一守卫拒绝 0 写盘。`rollback_on_failure=True`（迁移器专用 opt-in）：任一
    目标写入/提交失败时按快照前像还原全部目标文件并清理 undo 标记后原样抛错，
    store 字节回到 pre-apply 状态；默认 False 保持其它调用方既有语义。"""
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
        pre_state = None
        if rollback_on_failure:
            # 迁移专用：任何写盘之前的全量状态快照（index DB / 绑定地图 / undo 环）
            pre_state = _ed_capture_rollback_state(store)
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
            if rollback_on_failure:
                _ed_raise_on_map_errors(prep)
        except BaseException as exc:
            if rollback_on_failure:
                _ed_rollback_and_annotate(
                    exc, store, change_list, snapshot, pre_state, entry
                )
            elif entry is not None and _ed_targets_at_snapshot(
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
