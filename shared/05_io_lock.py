# ===================== Shared: IO / Lock =====================


def atomic_write_text(path: Path, content: str) -> None:
    """原子写文本：同目录 .tmp → flush+fsync → os.replace → 父目录 fsync。"""
    path = Path(path)
    tmp_path = path.parent / (path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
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


def atomic_write_text_unique(path: Path, content: str) -> None:
    """原子写文本（唯一临时名）：同目录 `<name>.<pid>.<uuid>.tmp` → os.replace。

    与 `atomic_write_text` 同等的 flush+fsync + BaseException 清理纪律；临时名带
    pid+uuid，允许同一进程/多进程并发写同一目标而互不覆盖彼此的临时文件。
    """
    path = Path(path)
    token = uuid.UUID(bytes=os.urandom(16)).hex
    tmp_name = f"{path.name}.{os.getpid()}.{token}.tmp"
    tmp_path = path.parent / tmp_name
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
        os.fsync(dir_fd)
    except OSError:
        pass  # 部分文件系统不支持目录 fsync；os.replace 本身已是原子操作
    finally:
        os.close(dir_fd)


def _resolve_symlink_target(path: Path) -> Path:
    """符号链接的最终目标；环路（3.9 抛 RuntimeError，3.13 返回仍是链接的路径）→ OSError。"""
    try:
        real = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise OSError(f"符号链接 {path} 无法解析（可能存在环路）: {exc}") from exc
    if real.is_symlink():
        raise OSError(f"符号链接 {path} 存在环路，无法解析真实目标")
    return real


def atomic_write_text_symlink_safe(path: Path, content: str) -> None:
    """原子写文本；路径是符号链接时写入其真实目标，链接本身绝不被替换或断开。

    非链接路径直接委托 `atomic_write_text_unique`；链接路径先解析最终真实目标
    （环路 → OSError），并要求目标父目录已存在（缺失 → OSError，零部分写入）。
    """
    path = Path(path)
    if not path.is_symlink():
        atomic_write_text_unique(path, content)
        return
    real = _resolve_symlink_target(path)
    if not real.parent.is_dir():
        raise OSError(f"符号链接 {path} 的真实目标父目录不存在: {real.parent}")
    atomic_write_text_unique(real, content)


def sha256_text(content: str) -> str:
    """UTF-8 编码后 SHA-256，64 位小写 hex。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    """文件字节流 SHA-256；文件缺失返回 'MISSING'。"""
    file_path = Path(path)
    if not file_path.is_file():
        return "MISSING"
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class FileLock:
    """跨平台文件锁上下文管理器（POSIX fcntl.flock / Windows msvcrt.locking）。

    - 排他模式（默认）: LOCK_EX / LK_LOCK(阻塞) 或 LK_NBLCK(非阻塞)。
    - 共享模式: LOCK_SH（Windows 的 msvcrt 无共享锁，退化为同区域排他锁近似）。
    - 进入时确保锁文件存在（不存在则创建），退出时解锁并关闭 fd。
    """

    def __init__(self, lock_path: Path, shared: bool = False) -> None:
        self.lock_path = Path(lock_path)
        self.shared = shared
        self._fd: int | None = None

    def acquire(self, shared: bool | None = None, blocking: bool = True) -> "FileLock":
        """获取锁；blocking=False 时不可得则抛 OSError（BlockingIOError）。"""
        if shared is not None:
            self.shared = shared
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.lock_path.exists():
            create_fd = os.open(self.lock_path, os.O_CREAT | os.O_WRONLY, 0o644)
            os.close(create_fd)
        fd = os.open(self.lock_path, os.O_RDWR)
        try:
            if os.name == "nt" and msvcrt is not None:
                # Windows: 仅提供区域排他锁；共享模式按同样方式近似。
                mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
                msvcrt.locking(fd, mode, 1)
            elif fcntl is not None:
                flags = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
                if not blocking:
                    flags |= fcntl.LOCK_NB
                fcntl.flock(fd, flags)
            else:  # pragma: no cover
                raise RuntimeError("当前平台无可用的文件锁原语")
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def exclusive(self) -> "FileLock":
        """阻塞获取排他锁（`acquire()` 默认模式的别名），返回自身。"""
        return self.acquire(shared=False, blocking=True)

    def try_shared(self) -> bool:
        """非阻塞获取共享锁；不可得返回 False（不抛 OSError）。"""
        return self._try_acquire(shared=True)

    def try_exclusive(self, timeout_ms: int = 200) -> bool:
        """有界轮询获取排他锁；成功返回 True，超时返回 False（不抛 OSError）。

        立即尝试一次，之后每 `_LOCK_POLL_INTERVAL_SECONDS`（10ms）重试一次，
        直到自调用起经过 `timeout_ms` 毫秒；`timeout_ms <= 0` 只尝试一次。
        """
        deadline = time.monotonic() + max(0.0, float(timeout_ms)) / 1000.0
        while True:
            if self._try_acquire(shared=False):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_LOCK_POLL_INTERVAL_SECONDS)

    def _try_acquire(self, shared: bool) -> bool:
        try:
            self.acquire(shared=shared, blocking=False)
        except OSError:
            return False
        return True

    def release(self) -> None:
        """释放锁；未持锁时为幂等空操作。"""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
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
            os.close(fd)

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
