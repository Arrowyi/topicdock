# ===================== ed L5.5: 2B 绑定地图自动同步器（C4/F1/F2/AC7） =====================
# 注册表 `${XDG_STATE_HOME:-~/.local/share}/experiencedock/managed-maps.json` 由安装器
# 写入（后续里程碑）；引擎只读。仅当 `store_root` 精确等于当前 store 归一化根路径且
# 目标路径父目录已存在时才刷新；否则零写盘。刷新前先经读前追赶入口同步漂移索引
# （接缝内调用方已持 store 排他锁并完成追赶，绝不二次加锁）。写地图时持
# `maps.lock` 并用 MS1 的符号链接安全原子写。地图内容为 ≤25 行纯指针抽屉，结构
# 性排除私密实体/条目、归档、needs_review、review_due 工程课与任何带 valid_until
# 的限时项；绝不写项目 `AGENTS.md`/`CLAUDE.md`。

ED_MAP_REGISTRY_NAME = "managed-maps.json"
ED_MAP_LOCK_NAME = "maps.lock"
ED_MAP_STATE_DIRNAME = "experiencedock"
ED_MAP_SENTINEL = "<!-- experiencedock:map-managed -->"
ED_MAP_MAX_LINES = 25
ED_MAP_MDC_FRONTMATTER = (
    "---\n"
    "description: ExperienceDock pointer map\n"
    "alwaysApply: true\n"
    "---"
)
_ED_MAP_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

_ED_MAP_SYNC_ACTIVE = False


def ed_map_state_dir() -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/experiencedock`（与钩子/安装器同口径）。"""
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / ED_MAP_STATE_DIRNAME


def ed_map_registry_path() -> Path:
    return ed_map_state_dir() / ED_MAP_REGISTRY_NAME


def _ed_normalize_root(value) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        return str(Path(value).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return ""


def ed_load_managed_maps(strict: bool = False) -> list:
    """读取地图注册表；缺失 / 损坏 / 非 v1 一律静默返回空列表（零写盘）。

    `strict=True`：注册表存在但读取失败（OSError）时上抛，不降级为空。
    """
    path = ed_map_registry_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    except UnicodeDecodeError:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    version = data.get("schema_version")
    if isinstance(version, bool) or version != 1:
        return []
    maps = data.get("maps")
    if not isinstance(maps, list):
        return []
    entries = []
    for item in maps:
        if not isinstance(item, dict):
            continue
        path_value = item.get("path")
        store_root = item.get("store_root")
        if not isinstance(path_value, str) or not path_value.strip():
            continue
        if not isinstance(store_root, str) or not store_root.strip():
            continue
        entries.append(
            {
                "client": item.get("client") if isinstance(item.get("client"), str) else "",
                "path": Path(path_value).expanduser(),
                "store_root": store_root,
                "sentinel": item.get("sentinel")
                if isinstance(item.get("sentinel"), str)
                else ED_MAP_SENTINEL,
            }
        )
    return entries


_ED_PROTECTED_DOC_NAMES = frozenset(("agents.md", "claude.md"))


def _ed_map_has_protected_name(path: Path) -> bool:
    return path.name.lower() in _ED_PROTECTED_DOC_NAMES


def _ed_map_is_protected_target(path: Path) -> bool:
    """注册路径本身或其最终符号链接目标命中 AGENTS.md/CLAUDE.md → 拒绝写。

    与 `_resolve_symlink_target` 同语义：无法解析（含 3.9 符号链接环路 RuntimeError）
    一律 fail-closed 拒绝；绝不跟随链接写入受保护文件。
    """
    if _ed_map_has_protected_name(path):
        return True
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    try:
        if resolved.is_symlink():
            return True
    except OSError:
        return True
    return _ed_map_has_protected_name(resolved)


def _ed_bound_map_paths(store: EdStore, entries: list, strict: bool = False) -> list:
    """过滤出精确绑定当前 store 根且目标父目录存在、非受保护文件的注册项。

    `strict=True`：目标父目录因缺失以外的原因无法 stat 时上抛，不静默剔除。
    """
    current = _ed_normalize_root(str(store.root))
    bound = []
    for entry in entries:
        if _ed_normalize_root(entry["store_root"]) != current:
            continue
        target = Path(entry["path"])
        if strict:
            try:
                os.stat(target.parent)
            except (FileNotFoundError, NotADirectoryError):
                pass
        if _ed_map_is_protected_target(target):
            continue
        try:
            if not target.parent.is_dir():
                continue
            if target.exists() and target.is_dir():
                continue
        except OSError:
            continue
        bound.append(target)
    return bound


def _ed_map_entries_for_drawer(
    store: EdStore, *, lock_already_held: bool, today=None, no_map_sync: bool = False
):
    """经统一查询原语取结构性合格条目（私密/归档/needs_review/限时/超期工程课已排除）。"""
    rows = ed_map_entries(
        store,
        today=today,
        lock_already_held=lock_already_held,
        no_map_sync=no_map_sync,
    )
    docs = []
    seen = set()
    for row in rows:
        key = (row.get("kind"), row.get("doc_id"))
        if key in seen:
            continue
        seen.add(key)
        docs.append((str(row.get("doc_id") or ""), row.get("title", "")))
    docs.sort(key=lambda item: item[0])
    return docs


def _ed_map_sanitize_title(value) -> str:
    text = _ED_MAP_CONTROL_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def ed_render_map_text(path: Path, entries) -> str:
    """渲染 ≤25 行纯指针地图；`.mdc` 带 alwaysApply 前置元数据与哨兵行。"""
    suffix = str(path).lower()
    lines = []
    if suffix.endswith(".mdc"):
        lines.extend(ED_MAP_MDC_FRONTMATTER.split("\n"))
    lines.append(ED_MAP_SENTINEL)
    lines.append("hint: experiencedock show <id>")
    remaining = ED_MAP_MAX_LINES - len(lines)
    for doc_id, title in entries:
        if remaining <= 0:
            break
        safe_id = str(doc_id)[:64]
        safe_title = _ed_map_sanitize_title(title)
        line = f"- {safe_id} — {safe_title}" if safe_title else f"- {safe_id}"
        lines.append(line)
        remaining -= 1
    return "\n".join(lines) + "\n"


ED_MAP_STDOUT_NAME = "experiencedock-map.md"


def ed_map_drawer_text(
    store: EdStore, *, no_map_sync: bool = False, today=None
) -> str:
    """`map` 命令输出：与 2B 同步器同一抽屉条目与渲染器（非 .mdc → 无 frontmatter）。

    只读输出到 stdout；漂移追赶照常发生（`no_map_sync=True` 抑制绑定地图刷新）。
    """
    entries = _ed_map_entries_for_drawer(
        store, lock_already_held=False, today=today, no_map_sync=no_map_sync
    )
    return ed_render_map_text(Path(ED_MAP_STDOUT_NAME), entries)


def ed_refresh_bound_maps(store: EdStore, reason: str = "sync", no_map_sync: bool = False):
    """刷新精确绑定当前 store root 的 2B 地图；无绑定 / 禁用 / 损坏注册表零写盘。"""
    global _ED_MAP_SYNC_ACTIVE
    if no_map_sync:
        return None
    if _ED_MAP_SYNC_ACTIVE:
        return None  # 防止追赶路径重入
    _ED_MAP_SYNC_ACTIVE = True
    try:
        try:
            entries = ed_load_managed_maps(strict=True)
        except OSError as exc:
            return {
                "reason": str(reason),
                "refreshed": 0,
                "paths": [],
                "errors": [f"{ed_map_registry_path()}: {exc}"],
            }
        if not entries:
            return None
        bound = _ed_bound_map_paths(store, entries)
        if not bound:
            return None
        from_seam = bool(globals().get("_ED_MAP_REFRESH_IN_FLIGHT", False))
        if from_seam:
            # 接缝调用方已持 store 排他锁并完成漂移追赶：只读当前索引/磁盘视图
            drawer_entries = _ed_map_entries_for_drawer(
                store, lock_already_held=True
            )
        else:
            # 直接调用：先走读前追赶（锁忙则内存 overlay），重入由 ACTIVE 守卫拦截
            drawer_entries = _ed_map_entries_for_drawer(
                store, lock_already_held=False
            )
        state_dir = ed_map_state_dir()
        written = []
        errors = []
        with FileLock(state_dir / ED_MAP_LOCK_NAME):
            for target in bound:
                if _ed_map_is_protected_target(target):
                    continue
                text = ed_render_map_text(target, drawer_entries)
                try:
                    atomic_write_text_symlink_safe(target, text)
                    written.append(str(target))
                except (OSError, RuntimeError) as exc:
                    errors.append(f"{target}: {exc}")
        return {
            "reason": str(reason),
            "refreshed": len(written),
            "paths": written,
            "errors": errors,
        }
    finally:
        _ED_MAP_SYNC_ACTIVE = False


# 接线：默认 2B 地图刷新接缝直接指向真实同步器（分片按文件名序拼接后生效）。
ED_MAP_REFRESH_HOOK = ed_refresh_bound_maps
