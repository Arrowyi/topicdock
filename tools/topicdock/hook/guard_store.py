# ---------- stop-guard: 状态、锁、原子写、标量归一化 ----------


def _guard_defaults() -> dict:
    return {
        "v": 1,
        "session_started": False,
        "turn_started_at": None,
        "turn_seq": 0,
        "turn_files_changed": 0,
        "turn_tool_calls": 0,
        "cumulative_files_changed": 0,
        "last_counted_turn_seq": 0,
        "substantive_turns_since_save": 0,
        "substantive_turns_since_rescue": 0,
        "total_substantive_turns": 0,
        "last_observed_save_at": 0.0,
        "reminded_turn_started_at": None,
        "reminded_turn_seq": None,
        "pending_rescue_eval": False,
        "consecutive_declines": 0,
        "quiet_topic_sig": "",
        "quiet_wrapup_used": False,
        "passive_nudged": False,
        "extreme_rescued": False,
        "pending_nudge": "",
        "is_stop_followup": False,
        "cursor_mounted_topic": "",
        "cursor_head_hop": "",
        "cursor_base_sha": "",
        "cursor_last_save_at": 0.0,
        "cursor_last_response": "",
    }


def _guard_file_path(client: str, session_id: str) -> Path:
    return resolve_stop_guard_dir() / watermark_file_name(client, session_id)


def _load_guard(path) -> dict:
    defaults = _guard_defaults()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    for key in defaults:
        if key == "v":
            continue
        if key in data:
            defaults[key] = data[key]
    return defaults


def _atomic_write_json_unique(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    token = uuid.UUID(bytes=os.urandom(16)).hex
    tmp_path = path.parent / f"{path.name}.{os.getpid()}.{token}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        os.close(dir_fd)


def _save_guard(path, guard: dict) -> None:
    payload = _guard_defaults()
    for key in payload:
        if key == "v":
            continue
        if key in guard:
            payload[key] = guard[key]
    payload["v"] = 1
    _atomic_write_json_unique(Path(path), payload)


def _try_save_guard(path, guard: dict) -> bool:
    try:
        _save_guard(path, guard)
        return True
    except BaseException:
        return False


def _acquire_guard_lock(lock_path: Path):
    """有界文件锁（≤100ms、10ms 步长）；不可得返回 None（fail-open）。"""
    deadline = time.monotonic() + _GUARD_LOCK_BUDGET_SECONDS
    while True:
        fd = None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            if os.name == "nt" and msvcrt is not None:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover
                os.close(fd)
                return None
            return fd
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(_GUARD_LOCK_STEP_SECONDS)


def _release_guard_lock(fd) -> None:
    if fd is None:
        return
    try:
        if os.name == "nt" and msvcrt is not None:
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        elif fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class _GuardLockContext:
    def __init__(self, guard_path) -> None:
        guard_path = Path(guard_path)
        self.lock_path = guard_path.with_name(guard_path.name + ".lock")
        self.fd = None

    def __enter__(self) -> bool:
        self.fd = _acquire_guard_lock(self.lock_path)
        return self.fd is not None

    def __exit__(self, exc_type, exc, tb) -> bool:
        _release_guard_lock(self.fd)
        self.fd = None
        return False


# ---------- stop-guard: 标量归一化 ----------


def _to_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _to_float_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_float(value, default: float = 0.0) -> float:
    parsed = _to_float_or_none(value)
    return default if parsed is None else parsed


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)
