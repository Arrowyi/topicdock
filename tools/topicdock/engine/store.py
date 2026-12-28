# ===================== L1: StoreResolver & LockGuard =====================

STORE_GITIGNORE = (
    "topicdock.db*\n.topicdock.lock\n*.tmp\n"
    ".topicdock-undo-pending.json\n.topicdock-amend-pending.json\n"
    ".topicdock-published.json\n.topicdock-tombstone-pending.json\n*.corrupt\n"
)

_REQUIRED_GITIGNORE_LINES = tuple(STORE_GITIGNORE.splitlines())


def resolve_state_dir() -> Path:
    """用户状态根 `${XDG_STATE_HOME:-~/.local/share}/topicdock`。

    固定根：`managed-hooks.json` 与 `recorder-metrics.json` 落在这里；不受
    `TOPICDOCK_WATERMARK_DIR` 覆盖影响。
    """
    base = os.environ.get("XDG_STATE_HOME") or ""
    if base:
        root = Path(base).expanduser()
    else:
        root = Path.home() / ".local" / "share"
    return root / "topicdock"


def resolve_watermark_dir() -> Path:
    """会话水位目录 `${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}`。"""
    override = os.environ.get("TOPICDOCK_WATERMARK_DIR") or ""
    if override:
        return Path(override).expanduser()
    return resolve_state_dir() / "watermarks"


@dataclass
class StoreContext:
    """已定位的 store：root 目录 + 各约定路径。"""

    root: Path

    @property
    def db_path(self) -> Path:
        return self.root / "topicdock.db"

    @property
    def topics_dir(self) -> Path:
        return self.root / "topics"

    @property
    def hops_dir(self) -> Path:
        return self.root / "hops"

    @property
    def meta_path(self) -> Path:
        return self.root / ".topicdock-meta.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".topicdock.lock"

    @property
    def gitignore_path(self) -> Path:
        return self.root / ".gitignore"

    @property
    def tombstones_path(self) -> Path:
        return self.root / "tombstones" / "index.json"

    def ensure_gitignore(self) -> None:
        """幂等补齐 .gitignore：缺失写全量常量，已有则仅追加缺失行。"""
        if self.gitignore_path.is_file():
            existing = self.gitignore_path.read_text(encoding="utf-8")
            existing_lines = existing.splitlines()
            missing = [
                line for line in _REQUIRED_GITIGNORE_LINES
                if line not in existing_lines
            ]
            if not missing:
                return
            content = existing
            if content and not content.endswith("\n"):
                content += "\n"
            content += "\n".join(missing) + "\n"
        else:
            content = STORE_GITIGNORE
        atomic_write_text(self.gitignore_path, content)

    def meta_json(self) -> dict:
        """读 meta；缺失或 JSON 损坏（含非 dict）时返回默认值。"""
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _default_meta()
        return data if isinstance(data, dict) else _default_meta()

    def write_meta(self, meta: dict) -> None:
        """原子写 meta JSON。"""
        atomic_write_text(
            self.meta_path,
            json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        )

    def shared_lock(self) -> FileLock:
        """以 lock_path 为锁文件的共享锁上下文管理器。"""
        return FileLock(self.lock_path, shared=True)

    def exclusive_lock(self) -> FileLock:
        """以 lock_path 为锁文件的排他锁上下文管理器。"""
        return FileLock(self.lock_path, shared=False)


def _pointer_store_dir(pointer_path: Path) -> Path | None:
    """从 topicdock 指针 JSON 读 store_dir；缺失/非法/无该键返回 None。"""
    try:
        data = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and "store_dir" in data:
        return Path(str(data["store_dir"])).expanduser().resolve()
    return None


def _is_store_dir(dir_path: Path) -> bool:
    """目录是 store ⇔ 含 topicdock.db 或含 topics/ 子目录。"""
    return dir_path.is_dir() and (
        (dir_path / "topicdock.db").exists() or (dir_path / "topics").is_dir()
    )


def _is_initialized_store(dir_path: Path) -> bool:
    """main 门禁谓词（独立于冒泡寻址的 _is_store_dir，不复用不放宽）。"""
    path = Path(dir_path)
    return path.is_dir() and any(
        (path / name).exists()
        for name in ("topics", "hops", "topicdock.db", ".topicdock-meta.json")
    )


def resolve_store(start_dir: Path | None, explicit_dir: str | None) -> StoreContext | None:
    """定位生效 store：explicit > 逐级向上（每级先指针后 .topicdock）> 全局回退。

    - explicit_dir 非空 → 直接返回该目录的 StoreContext（不检查存在性）。
    - 从 start_dir（None 时取 cwd）逐级向上直至文件系统根，命中即停。
    - 全程未命中 → 查 ~/.agents/topicdock/config.json 或 ~/.topicdock/；仍无 → None。
    """
    if explicit_dir:
        return StoreContext(Path(explicit_dir).expanduser().resolve())
    current = (Path(start_dir) if start_dir is not None else Path.cwd()).resolve()
    while True:
        pointer_dir = _pointer_store_dir(current / ".agents" / "topicdock.json")
        if pointer_dir is not None:
            return StoreContext(pointer_dir)
        local_store = current / ".topicdock"
        if _is_store_dir(local_store):
            return StoreContext(local_store)
        if current.parent == current:
            break
        current = current.parent
    home = Path.home()
    global_pointer = _pointer_store_dir(home / ".agents" / "topicdock" / "config.json")
    if global_pointer is not None:
        return StoreContext(global_pointer)
    if _is_store_dir(home / ".topicdock"):
        return StoreContext(home / ".topicdock")
    return None


