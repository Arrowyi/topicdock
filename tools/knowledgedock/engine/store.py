# ===================== knowledgedock L1: store 布局与寻址（C2 / D5） =====================

_KD_STATE_PLACEHOLDER_FILES = ("knowledgedock.db", ".dirty", ".lock")
_KD_STATE_PLACEHOLDER_DIRS = ("undo", "site")


@dataclass
class KdStore:
    """已定位的 knowledgedock store：根目录 + 约定路径（C2 布局，零 .knowledgedock 嵌套碰撞）。"""

    root: Path
    source: str = ""

    @property
    def docs_dir(self) -> Path:
        return self.root / "docs"

    @property
    def books_dir(self) -> Path:
        return self.root / "books"

    @property
    def captures_dir(self) -> Path:
        return self.root / "captures"

    @property
    def assets_dir(self) -> Path:
        return self.root / "assets"

    @property
    def categories_path(self) -> Path:
        return self.root / KD_CATEGORIES_JSON

    @property
    def state_dir(self) -> Path:
        return self.root / KD_STATE_DIRNAME

    @property
    def marker_path(self) -> Path:
        return self.state_dir / KD_MARKER_NAME

    @property
    def db_path(self) -> Path:
        return self.state_dir / "knowledgedock.db"

    @property
    def undo_dir(self) -> Path:
        return self.state_dir / "undo"

    @property
    def site_dir(self) -> Path:
        return self.state_dir / "site"

    @property
    def dirty_path(self) -> Path:
        return self.state_dir / ".dirty"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / ".lock"

    @property
    def gitignore_path(self) -> Path:
        return self.root / ".gitignore"

    def is_initialized(self) -> bool:
        """store 标记存在且 kind 正确 ⇔ 已初始化。"""
        return _marker_payload(self.marker_path) is not None


def _marker_payload(marker_path: Path):
    """读 store.json 标记；缺失 / 损坏 / kind 不符 / schema_version != 1 返回
    None（fail-soft 只读，仅认 C2 钉死的 v1 契约）。"""
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("kind") != KD_MARKER_KIND:
        return None
    if data.get("schema_version") != KD_SCHEMA_VERSION:
        return None
    return data


def _is_store_root(dir_path: Path) -> bool:
    """目录是 knowledgedock store ⇔ 含 .kd/store.json 且 kind == knowledgedock。"""
    return dir_path.is_dir() and (
        _marker_payload(dir_path / KD_STATE_DIRNAME / KD_MARKER_NAME) is not None
    )


def read_pointer(pointer_path: Path):
    """读 .agents 指针 JSON 的 store_dir；缺失 / 非法 / 为空返回 None。"""
    try:
        data = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("store_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw).expanduser().resolve()


def initialize_store(root) -> "tuple[KdStore, bool]":
    """初始化（或幂等补齐）store 骨架：目录 + 标记 + .gitignore + .kd 占位。

    返回 (store, created)；created=False 表示标记已存在且合法（不重写，目录可
    补齐）。标记文件存在但无法按 C2 v1 契约解析（损坏 / kind 或 schema 不符）
    时 fail closed（INVALID_INPUT，0 磁盘写入），绝不静默覆盖陌生标记。
    本里程碑只落盘骨架与空占位，不实现 DB / undo / site 逻辑。
    """
    root_path = Path(root).expanduser().resolve()
    store = KdStore(root=root_path, source="explicit")
    if store.marker_path.exists():
        if _marker_payload(store.marker_path) is None:
            raise KdInvalidInputError(
                "store.json 标记损坏或 kind/schema_version 不符，拒绝覆盖: "
                f"{store.marker_path}"
            )
        created = False
    else:
        created = True
    for child in (
        store.docs_dir,
        store.books_dir,
        store.captures_dir,
        store.assets_dir,
        store.state_dir,
        *(store.state_dir / name for name in _KD_STATE_PLACEHOLDER_DIRS),
    ):
        child.mkdir(parents=True, exist_ok=True)
    if created:
        atomic_write_text(
            store.marker_path,
            json.dumps(KD_STORE_MARKER, ensure_ascii=False, sort_keys=True) + "\n",
        )
    for name in _KD_STATE_PLACEHOLDER_FILES:
        placeholder = store.state_dir / name
        if not placeholder.exists():
            atomic_write_text(placeholder, "")
    if not store.gitignore_path.exists():
        atomic_write_text(store.gitignore_path, KD_STORE_GITIGNORE)
    return store, created


def resolve_store(explicit_dir=None, start_dir=None, home=None):
    """定位生效 store（D5 优先级，严格实现；全程只读，0 写入）：

    1. explicit_dir（--store-dir / init 显式根，即 store 本身）；
    2. $KNOWLEDGEDOCK_DIR（store 根）；
    3. 自 start_dir（None 时取 cwd）逐级向上，**在进入 $HOME 之前停止**
       （绝不检查 $HOME 本身）；每级先查 `<dir>/.agents/knowledgedock.json`
       指针，再查 `<dir>/.knowledgedock/.kd/store.json` 标记，且只解析到
       `<dir>/.knowledgedock/`，绝不解析 `<dir>` 本身；
    4. 全局指针 `~/.agents/knowledgedock/config.json`；
    5. 默认全局 store `~/.knowledgedock/`（标记存在才算命中）。
    全程未命中返回 None。
    """
    if explicit_dir:
        return KdStore(Path(explicit_dir).expanduser().resolve(), source="explicit")
    env_value = os.environ.get(KD_ENV_STORE_DIR) or ""
    if env_value.strip():
        return KdStore(Path(env_value).expanduser().resolve(), source="env")
    home_path = (Path(home) if home is not None else Path.home()).resolve()
    current = (Path(start_dir) if start_dir is not None else Path.cwd()).resolve()
    while current != home_path:
        pointer = read_pointer(current / KD_POINTER_RELPATH)
        if pointer is not None:
            return KdStore(pointer, source="upward_pointer")
        local_store = current / KD_STORE_DIRNAME
        if _is_store_root(local_store):
            return KdStore(local_store, source="upward_marker")
        if current.parent == current:
            break
        current = current.parent
    global_pointer = read_pointer(home_path / KD_GLOBAL_POINTER_RELPATH)
    if global_pointer is not None:
        return KdStore(global_pointer, source="global_pointer")
    global_store = home_path / KD_STORE_DIRNAME
    if _is_store_root(global_store):
        return KdStore(global_store, source="global_default")
    return None
