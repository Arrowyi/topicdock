# ===================== knowledgedock L3.5: W3 守卫框架（C3 守卫优先） =====================
# 守卫优先（Guard-First Ordering）：全部非变更检查（INTERRUPTED_OP、SHA / plan_token、
# 后续里程碑注册的 SHRINK_GUARD / PENDING_CAPTURES、UNDO_TOO_LARGE）在排他
# FileLock 内、写任何 pending undo 条目之前执行；任一拒绝 → 0 磁盘写入。
# 本分片只做只读判定；落盘与 undo 环在 40_undo。

KD_GUARD_INTERRUPTED_OP = "INTERRUPTED_OP"
KD_GUARD_SHA_PLAN = "SHA_PLAN"
KD_GUARD_SHRINK = "SHRINK_GUARD"
KD_GUARD_PENDING_CAPTURES = "PENDING_CAPTURES"
KD_GUARD_UNDO_TOO_LARGE = "UNDO_TOO_LARGE"

# 守卫执行序（D3/C3 枚举序）。后续里程碑按名注册即可（SHRINK_GUARD /
# PENDING_CAPTURES 槽位已预留）；未列入本序的新守卫按注册顺序排在最后。
KD_GUARD_ORDER = (
    KD_GUARD_INTERRUPTED_OP,
    KD_GUARD_SHA_PLAN,
    KD_GUARD_SHRINK,
    KD_GUARD_PENDING_CAPTURES,
    KD_GUARD_UNDO_TOO_LARGE,
)

# 单次 op 的 undo 条目载荷上限（5 MB；35_guard 的 UNDO_TOO_LARGE 守卫与
# 40_undo 的环上限共用同一常量）。
KD_UNDO_MAX_BYTES = 5 * 1024 * 1024

KD_FILE_KIND_REPLACE = "replace"
KD_FILE_KIND_CREATE = "create"
KD_FILE_KIND_DELETE = "delete"


class KdGuardError(KdInvalidInputError):
    """守卫拒绝：INVALID_INPUT 类（exit 7），携带结构化 code（INTERRUPTED_OP /
    UNDO_TOO_LARGE / SHRINK_GUARD / PENDING_CAPTURES …）。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


def _kd_validate_relpath(relpath) -> str:
    """store 相对路径静态校验（fail closed）：非空 str、非绝对、无反斜杠、无空段/./..。"""
    if not isinstance(relpath, str) or not relpath:
        raise KdInvalidInputError(f"非法 store 相对路径: {relpath!r}")
    if relpath.startswith("/") or "\\" in relpath:
        raise KdInvalidInputError(f"非法 store 相对路径（禁止绝对路径/反斜杠）: {relpath!r}")
    if any(part in ("", ".", "..") for part in relpath.split("/")):
        raise KdInvalidInputError(f"非法 store 相对路径（禁止空段/./..）: {relpath!r}")
    return relpath


def kd_store_relpath(store: KdStore, relpath: str) -> Path:
    """把 store 相对路径（如 `docs/a.md`）解析为绝对路径；越界/非法路径 fail closed。"""
    _kd_validate_relpath(relpath)
    return store.root / relpath


def kd_live_sha(store: KdStore, relpath: str):
    """目标文件当前 live SHA-256；文件缺失返回 None（只读）。"""
    path = kd_store_relpath(store, relpath)
    if not path.is_file():
        return None
    return file_sha256(path)


@dataclass
class KdFileChange:
    """单文件变更计划（守卫与 undo 的基本单元；语义由 kind 决定）：

    - `replace`：改写现有文件；expected_sha 必填（调用方读到的 base SHA），
      post_text（UTF-8 文本）或 post_bytes（原始字节，二进制资产用）恰给其一；
    - `create`：新建文件；expected_sha 必须为 None（目标必须不存在），
      post_text 或 post_bytes 恰给其一；
    - `delete`：删除现有文件；expected_sha 必填，不得携带 post 内容。
    """

    relpath: str
    kind: str
    expected_sha: object = None
    post_text: object = None
    post_bytes: object = None

    def __post_init__(self):
        _kd_validate_relpath(self.relpath)
        if self.kind not in (
            KD_FILE_KIND_REPLACE,
            KD_FILE_KIND_CREATE,
            KD_FILE_KIND_DELETE,
        ):
            raise KdInvalidInputError(f"未知变更类型: {self.kind!r}")
        has_text = isinstance(self.post_text, str)
        has_bytes = isinstance(self.post_bytes, (bytes, bytearray))
        if self.post_text is not None and not has_text:
            raise KdInvalidInputError(f"post_text 必须是字符串: {self.relpath}")
        if self.post_bytes is not None and not has_bytes:
            raise KdInvalidInputError(f"post_bytes 必须是 bytes: {self.relpath}")
        if has_text and has_bytes:
            raise KdInvalidInputError(f"post_text 与 post_bytes 互斥: {self.relpath}")
        if self.kind == KD_FILE_KIND_CREATE:
            if self.expected_sha is not None:
                raise KdInvalidInputError(f"create 变更不得携带 base SHA: {self.relpath}")
            if not (has_text or has_bytes):
                raise KdInvalidInputError(
                    f"create 变更需要 post_text 或 post_bytes: {self.relpath}"
                )
            return
        if not isinstance(self.expected_sha, str) or not self.expected_sha.strip():
            raise KdInvalidInputError(
                f"{self.kind} 变更必须提供调用方 base SHA（现有文件写入禁止无 base）: "
                f"{self.relpath}"
            )
        if self.kind == KD_FILE_KIND_REPLACE:
            if not (has_text or has_bytes):
                raise KdInvalidInputError(
                    f"replace 变更需要 post_text 或 post_bytes: {self.relpath}"
                )
        elif has_text or has_bytes:
            raise KdInvalidInputError(f"delete 变更不得携带 post 内容: {self.relpath}")

    @property
    def intended_post_sha(self):
        """replace/create 写入内容的 SHA-256（原始字节）；delete 为 None。"""
        if self.post_bytes is not None:
            return hashlib.sha256(bytes(self.post_bytes)).hexdigest()
        if self.post_text is None:
            return None
        return sha256_text(self.post_text)


@dataclass
class KdGuardContext:
    """一次受保护变更的守卫上下文（只读；守卫绝不得写盘）。

    - changes：有序 `KdFileChange` 计划；
    - plan_token：可选多元文件 `{relpath: live_sha256 | None}` 快照（dry-run 发出）；
    - flags：布尔开关（ignore_interrupted / no_undo / force / allow_shrink …）；
    - undo_entry_bytes：本 op 对应 **committed 态** 条目的序列化字节数（即翻转
      `state` 后实际落盘的大小；保守计入 +2 字节，防止边界条目通过守卫后被
      evict 静默驱逐自身）；no_undo 时为 0；
    - extras：框架内部传递（snapshot / entry 等），供守卫读取。
    """

    store: KdStore
    op: str
    changes: tuple = ()
    plan_token: object = None
    flags: object = None
    undo_entry_bytes: int = 0
    extras: object = None

    def __post_init__(self):
        if self.flags is None:
            self.flags = {}
        if self.extras is None:
            self.extras = {}


_KD_GUARD_REGISTRY = {}  # name -> guard_fn(ctx)


def kd_register_guard(name: str, guard_fn) -> None:
    """注册一个非变更守卫谓词 `guard_fn(ctx) -> None`（拒绝时抛 Kd 异常子类）。

    同名重复注册覆盖前值但保持其既有执行序；新名字若不在 KD_GUARD_ORDER 则追加
    在既定序之后。后续里程碑据此注册 SHRINK_GUARD / PENDING_CAPTURES，无需改本分片。
    """
    if not isinstance(name, str) or not name:
        raise KdInvalidInputError("守卫名必须为非空字符串")
    if not callable(guard_fn):
        raise KdInvalidInputError(f"守卫 {name} 必须可调用")
    _KD_GUARD_REGISTRY[name] = guard_fn


def kd_unregister_guard(name: str) -> bool:
    """移除一个已注册守卫（命令层 op 作用域守卫用）；返回是否实际移除。"""
    return _KD_GUARD_REGISTRY.pop(name, None) is not None


def kd_registered_guards() -> list:
    """当前已注册守卫名（按实际执行序）。"""
    ordered = [name for name in KD_GUARD_ORDER if name in _KD_GUARD_REGISTRY]
    ordered.extend(name for name in _KD_GUARD_REGISTRY if name not in KD_GUARD_ORDER)
    return ordered


def kd_run_guards(ctx: KdGuardContext, only=None) -> None:
    """按 KD_GUARD_ORDER 顺序执行已注册守卫（`only` 可限定子集，仍按执行序）。

    调用方必须已持阻塞排他 FileLock；在守卫全部通过前不得发生任何磁盘写入。
    任一守卫拒绝即抛出映射好的 Kd 异常（STALE_BASE exit 4 / INVALID_INPUT 类 exit 7）。
    """
    names = kd_registered_guards()
    if only is not None:
        wanted = set(only)
        names = [name for name in names if name in wanted]
    for name in names:
        _KD_GUARD_REGISTRY[name](ctx)


def kd_verify_base_sha(store: KdStore, relpath: str, base_sha) -> str:
    """单文件 base-SHA 守卫：live SHA-256 必须等于调用方 `base_sha`。

    base_sha 缺失/非字符串/空 → KdInvalidInputError（exit 7）；
    文件消失或 live 漂移 → KdStaleBaseError（exit 4）。只读，返回 live SHA。
    """
    _kd_validate_relpath(relpath)
    if not isinstance(base_sha, str) or not base_sha.strip():
        raise KdInvalidInputError(f"现有文件写入必须提供非空 --base-sha: {relpath}")
    live = kd_live_sha(store, relpath)
    if live is None or live != base_sha:
        raise KdStaleBaseError(
            f"STALE_BASE: {relpath} base={base_sha} "
            f"live={live if live is not None else 'MISSING'}"
        )
    return live


def kd_plan_token_for(store: KdStore, relpaths) -> dict:
    """为多元文件变更生成 plan_token 快照 `{relpath: live_sha256 | None}`（只读）。"""
    token = {}
    for relpath in relpaths:
        _kd_validate_relpath(relpath)
        token[relpath] = kd_live_sha(store, relpath)
    return token


def kd_verify_plan_token(store: KdStore, plan_token) -> dict:
    """核对多元文件 plan_token 的每个目标文件 live 状态（只读，0 写入）。

    `{relpath: sha256 | None}`：None 表示期望文件不存在。任一失配 →
    KdStaleBaseError（STALE_BASE，exit 4）。返回实测 `{relpath: live_sha | None}`。
    """
    if not isinstance(plan_token, dict) or not plan_token:
        raise KdInvalidInputError("plan_token 必须是非空 {relpath: sha256|null} 映射")
    live_map = {}
    for relpath, expected in plan_token.items():
        _kd_validate_relpath(relpath)
        if expected is not None and (not isinstance(expected, str) or not expected.strip()):
            raise KdInvalidInputError(f"plan_token 值非法: {relpath}={expected!r}")
        live = kd_live_sha(store, relpath)
        if live != expected:
            raise KdStaleBaseError(
                f"STALE_BASE: plan_token 失配 {relpath} "
                f"plan={expected if expected is not None else 'MISSING'} "
                f"live={live if live is not None else 'MISSING'}"
            )
        live_map[relpath] = live
    return live_map


def _kd_guard_sha_plan(ctx: KdGuardContext) -> None:
    """SHA / plan_token 守卫：逐个目标文件核对 base / 不存在期望与 plan_token；
    若锁内重算计划提供了 `plan_targets`（完整目标集合），先核对 token 目标集合
    与锁内重算集合一致（集合漂移 → STALE_BASE），再逐项核对 live SHA。"""
    snapshot = (ctx.extras or {}).get("snapshot") or {}
    for change in ctx.changes:
        snap = snapshot.get(change.relpath)
        live = snap["sha"] if snap is not None else kd_live_sha(ctx.store, change.relpath)
        if change.kind == KD_FILE_KIND_CREATE:
            if live is not None:
                raise KdStaleBaseError(
                    f"STALE_BASE: 目标已存在，拒绝 create: {change.relpath} live={live}"
                )
            continue
        if live is None or live != change.expected_sha:
            raise KdStaleBaseError(
                f"STALE_BASE: {change.relpath} base={change.expected_sha} "
                f"live={live if live is not None else 'MISSING'}"
            )
    if ctx.plan_token is not None:
        plan_targets = (ctx.extras or {}).get("plan_targets")
        if plan_targets is not None and set(ctx.plan_token) != set(plan_targets):
            raise KdStaleBaseError(
                f"STALE_BASE: plan_token 目标集合与锁内重算计划不符 "
                f"plan={sorted(ctx.plan_token)} live={sorted(plan_targets)}"
            )
        kd_verify_plan_token(ctx.store, ctx.plan_token)


def _kd_guard_undo_too_large(ctx: KdGuardContext) -> None:
    """UNDO_TOO_LARGE 守卫：单次 op 的 prospective committed undo 条目超过上限时
    拒绝（除非显式 no_undo；绝不静默驱逐自身腾位）。"""
    if (ctx.flags or {}).get("no_undo"):
        return
    if ctx.undo_entry_bytes > KD_UNDO_MAX_BYTES:
        raise KdGuardError(
            KD_GUARD_UNDO_TOO_LARGE,
            f"undo 载荷 {ctx.undo_entry_bytes} 字节超过上限 {KD_UNDO_MAX_BYTES} 字节；"
            "显式 --no-undo 可跳过 undo 记录",
        )


kd_register_guard(KD_GUARD_SHA_PLAN, _kd_guard_sha_plan)
kd_register_guard(KD_GUARD_UNDO_TOO_LARGE, _kd_guard_undo_too_large)
