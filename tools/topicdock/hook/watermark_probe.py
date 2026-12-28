# ---------- 路径解析 / 只读探针 / 同步指针 ----------


def resolve_state_dir() -> Path:
    """`${XDG_STATE_HOME:-~/.local/share}/topicdock`（engine 同口径）。"""
    base = os.environ.get("XDG_STATE_HOME") or ""
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "topicdock"


def resolve_watermark_dir() -> Path:
    """`${TOPICDOCK_WATERMARK_DIR:-<state_dir>/watermarks}`（engine 同口径）。"""
    override = os.environ.get("TOPICDOCK_WATERMARK_DIR") or ""
    return Path(override).expanduser() if override else resolve_state_dir() / "watermarks"


def resolve_stop_guard_dir() -> Path:
    """`${TOPICDOCK_STOP_GUARD_DIR:-<state_dir>/stop-guard}`（engine 同口径）。"""
    override = os.environ.get("TOPICDOCK_STOP_GUARD_DIR") or ""
    return Path(override).expanduser() if override else resolve_state_dir() / "stop-guard"


_resolve_stop_guard_dir = resolve_stop_guard_dir


def watermark_file_name(client: str, session_id: str) -> str:
    digest = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^a-z0-9-]+", "-", str(client or "generic").strip().lower())
    slug = slug.strip("-") or "generic"
    return f"{slug}-{digest}.json"


_watermark_file_name = watermark_file_name  # 与引擎侧同名的契约别名


def append_readonly_mode(uri: str) -> str:
    """给 `file://` URI 追加只读查询参数（Windows `file:///C:/...` 同样有效）。"""
    return str(uri) + "?mode=ro"


def readonly_uri(db_path) -> str:
    return append_readonly_mode(Path(db_path).resolve().as_uri())


def probe_sha_match(stored, current) -> bool:
    """只读水位于当前 md_sha 的匹配：64-hex 全等，或 ≥6-hex 前缀。"""
    stored = str(stored or "")
    current = str(current or "")
    if _HEX_RE.fullmatch(stored) is None:
        return False
    if len(stored) == 64:
        return stored == current
    if len(stored) >= 6:
        return current.startswith(stored)
    return False


_probe_sha_match = probe_sha_match


def _safe(value, regex, fallback: str = "") -> str:
    text = str(value or "")
    return text if regex.fullmatch(text) is not None else fallback


def _strip_control(text: str) -> str:
    text = _ANSI_RE.sub("", str(text))
    cleaned = []
    for char in text:
        if char == "\n":
            cleaned.append(char)
        elif ord(char) < 32 or ord(char) == 127:
            cleaned.append(" ")
        else:
            cleaned.append(char)
    return "".join(cleaned)


def _sanitize_pointer(text: str) -> str:
    text = _strip_control(text)
    if len(text) > _POINTER_LIMIT:
        text = text[:_POINTER_LIMIT].rstrip()
    return text


def _load_watermark(client: str, session_id: str):
    path = resolve_watermark_dir() / watermark_file_name(client, session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    return data


def _skip(status: str) -> dict:
    return {"v": 1, "status": status, "changed": False, "items": []}


def _topic_item(conn, topic_id: str, entry: dict):
    row = conn.execute(
        "SELECT head_hop, md_sha256 FROM topics WHERE topic_id=?",
        (topic_id,),
    ).fetchone()
    active = bool(entry.get("active"))
    unverified = bool(entry.get("unverified"))
    if row is None:
        return {
            "kind": "topic",
            "topic_id": topic_id,
            "state": "MISSING_OR_MERGED",
            "active": active,
            "unverified": unverified,
        }
    current_head = str(row["head_hop"])
    from_head = str(entry.get("head_hop") or "")
    advanced = current_head != from_head or not probe_sha_match(
        entry.get("base_sha"), row["md_sha256"]
    )
    if not advanced and not unverified:
        return None
    return {
        "kind": "topic",
        "topic_id": topic_id,
        "state": "ADVANCED",
        "from": from_head,
        "to": current_head,
        "active": active,
        "unverified": unverified,
    }


def _schema_version(conn):
    row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def probe_watermark(watermark: dict) -> dict:
    """对一份水位做锁自由只读探测（不创建 DB / 不 checkpoint / 不取自愈锁）。"""
    store_root = str(watermark.get("store_root") or "")
    if not store_root:
        return _skip("UNAVAILABLE_SKIP")
    store_dir = Path(store_root)
    db_path = store_dir / "topicdock.db"
    if not db_path.is_file():
        return _skip("UNAVAILABLE_SKIP")
    try:
        if any(store_dir.glob(_PENDING_GLOB)):
            return _skip("UNAVAILABLE_SKIP")
    except OSError:
        return _skip("UNAVAILABLE_SKIP")
    try:
        conn = sqlite3.connect(
            readonly_uri(db_path), uri=True, timeout=0.05
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=50")
            version = _schema_version(conn)
            if version is None or version > 1:
                return _skip("UNAVAILABLE_SKIP")
            items: list = []
            topics = watermark.get("topics")
            if isinstance(topics, dict):
                for topic_id, entry in topics.items():
                    topic_id = _safe(topic_id, _ID_TOPIC_RE)
                    if not topic_id or not isinstance(entry, dict):
                        continue
                    item = _topic_item(conn, topic_id, entry)
                    if item is not None:
                        items.append(item)
            # 遗留 `"knowledge"` 水位键：只读忽略（0 写/0 删除/0 崩溃），不再探测知识维
            return {
                "v": 1,
                "status": "OK",
                "changed": bool(items),
                "items": items,
            }
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            return _skip("BUSY_SKIP")
        return _skip("UNAVAILABLE_SKIP")
    except (sqlite3.Error, OSError, ValueError):
        return _skip("UNAVAILABLE_SKIP")


def _topic_line(item: dict) -> str:
    topic_id = _safe(item.get("topic_id"), _ID_TOPIC_RE)
    if not topic_id:
        return ""
    if item.get("state") == "MISSING_OR_MERGED":
        return f"{topic_id} missing/merged -> topicdock match --recent; remount only if resuming"
    from_head = _safe(item.get("from"), _ID_HOP_RE)
    to_head = _safe(item.get("to"), _ID_HOP_RE)
    if item.get("unverified"):
        line = f"{topic_id} unverified -> topicdock use {topic_id} --trace auto"
    else:
        line = (
            f"{topic_id} advanced {from_head}->{to_head}"
            f" -> topicdock use {topic_id} --trace auto"
        )
    return line


def render_pointer(result: dict) -> str:
    if not isinstance(result, dict) or result.get("status") != "OK":
        return ""
    active_parts: list = []
    background_parts: list = []
    for item in result.get("items") or []:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "topic":
            line = _topic_line(item)
        else:
            line = ""  # 未知/遗留实体类型一律忽略，不产出知识维指针行
        if not line:
            continue
        if item.get("active"):
            active_parts.append(line)
        else:
            background_parts.append(line)
    if active_parts:
        text = "[TopicDock sync] " + " | ".join(active_parts)
        if background_parts:
            tail = " || background: " + " | ".join(background_parts)
            if len(text) + len(tail) <= _POINTER_LIMIT:
                text += tail
    elif background_parts:
        text = "[TopicDock sync] background: " + " | ".join(background_parts)
    else:
        return ""
    return _sanitize_pointer(text)


# ---------- 白名单 GC（watermarks/ 与 stop-guard/，独立实现不导入引擎） ----------


def _gc_whitelist_dir(root: Path) -> dict:
    """白名单 GC 主体（水位与 stop-guard 共用）：仅
    `^[a-z0-9-]+-[0-9a-f]{16}\\.json$` 及其 `.lock`。

    阈值：>30 天 或 保有多于 200 个（按 mtime 保留最新 200）。绝不触碰
    `managed-hooks.json` / `recorder-metrics.json` 或其他文件名。
    """
    wm_root = Path(root)
    now_ts = time.time()
    removed = 0
    try:
        entries = list(wm_root.iterdir())
    except OSError:
        return {"removed": 0, "kept": 0}
    watermarks: list = []
    for path in entries:
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
        except OSError:
            continue
        name = path.name
        if name in ("managed-hooks.json", "recorder-metrics.json"):
            continue
        if re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{16}\.json", name) is not None:
            watermarks.append((mtime, path))
        elif re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{16}\.json\.lock", name) is not None:
            if now_ts - mtime > 30 * 24 * 60 * 60:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    kept: list = []
    for mtime, path in watermarks:
        if now_ts - mtime > 30 * 24 * 60 * 60:
            try:
                path.unlink(missing_ok=True)
                path.with_name(path.name + ".lock").unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        else:
            kept.append((mtime, path))
    kept.sort(key=lambda item: (item[0], item[1].name))
    while len(kept) > 200:
        _mtime, path = kept.pop(0)
        try:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".lock").unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return {"removed": removed, "kept": len(kept)}


def _gc_watermarks() -> dict:
    """与引擎同口径的白名单 GC（本脚本独立实现，不导入引擎）。"""
    return _gc_whitelist_dir(resolve_watermark_dir())


def _gc_stop_guard() -> dict:
    """stop-guard 目录白名单 GC（与水位同阈值/白名单）。"""
    return _gc_whitelist_dir(resolve_stop_guard_dir())
