"""共享切片 IO/锁原语测试：try_shared / try_exclusive(timeout_ms) / exclusive 别名
与原子写不变量。被测对象是拼接产物 scripts/topicdock.py 中的共享定义。"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

import topicdock

_REAL_HOME = Path.home()


class SharedIoTestCase(unittest.TestCase):
    """隔离 HOME 与 cwd 到临时目录，收尾恢复并断言真实 HOME 无变更。"""

    def setUp(self) -> None:
        self._real_home_entries = sorted(os.listdir(_REAL_HOME))
        self._real_had_topicdock = (_REAL_HOME / ".topicdock").exists()
        self._real_had_agents = (_REAL_HOME / ".agents").exists()
        self._orig_cwd = os.getcwd()
        self._orig_home = os.environ.get("HOME")
        self.tmp_root = Path(tempfile.mkdtemp(prefix="topicdock-shared-")).resolve()
        self.home_dir = self.tmp_root / "home"
        self.home_dir.mkdir()
        self.workspace_dir = self.tmp_root / "workspace"
        self.workspace_dir.mkdir()
        os.environ["HOME"] = str(self.home_dir)
        os.chdir(self.workspace_dir)
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        os.chdir(self._orig_cwd)
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home
        shutil.rmtree(self.tmp_root, ignore_errors=True)
        self.assertEqual(sorted(os.listdir(_REAL_HOME)), self._real_home_entries)
        self.assertEqual((_REAL_HOME / ".topicdock").exists(), self._real_had_topicdock)
        self.assertEqual((_REAL_HOME / ".agents").exists(), self._real_had_agents)


class TestFileLockNewSurface(SharedIoTestCase):
    def test_exclusive_alias_is_blocking_acquire(self):
        lock_path = self.tmp_root / "nested" / "surface1.lock"
        lock = topicdock.FileLock(lock_path)
        returned = lock.exclusive()
        self.assertIs(returned, lock)
        self.assertTrue(lock_path.exists())
        try:
            self.assertFalse(topicdock.FileLock(lock_path).try_exclusive(timeout_ms=0))
            self.assertFalse(topicdock.FileLock(lock_path, shared=True).try_shared())
            with self.assertRaises(OSError):
                topicdock.FileLock(lock_path).acquire(blocking=False)
        finally:
            lock.release()
        other = topicdock.FileLock(lock_path)
        self.assertTrue(other.try_exclusive(timeout_ms=0))
        other.release()

    def test_try_shared_nonblocking_and_coexists(self):
        lock_path = self.tmp_root / "surface2.lock"
        exclusive = topicdock.FileLock(lock_path).exclusive()
        try:
            self.assertFalse(topicdock.FileLock(lock_path, shared=True).try_shared())
        finally:
            exclusive.release()
        first = topicdock.FileLock(lock_path, shared=True)
        second = topicdock.FileLock(lock_path, shared=True)
        try:
            self.assertIs(first.try_shared(), True)
            self.assertIs(second.try_shared(), True)
            self.assertIs(
                topicdock.FileLock(lock_path).try_exclusive(timeout_ms=0), False
            )
        finally:
            first.release()
            second.release()
        checker = topicdock.FileLock(lock_path)
        self.assertIs(checker.try_exclusive(timeout_ms=0), True)
        checker.release()

    def test_try_exclusive_timeout_is_deadline_bounded(self):
        lock_path = self.tmp_root / "surface3.lock"
        holder = topicdock.FileLock(lock_path).exclusive()
        try:
            contender = topicdock.FileLock(lock_path)
            started = time.monotonic()
            acquired = contender.try_exclusive(timeout_ms=120)
            elapsed = time.monotonic() - started
            self.assertIs(acquired, False)
            self.assertGreaterEqual(elapsed, 0.09)
            self.assertLess(elapsed, 2.0)
        finally:
            holder.release()

    def test_try_exclusive_succeeds_once_holder_releases(self):
        lock_path = self.tmp_root / "surface4.lock"
        holder = topicdock.FileLock(lock_path).exclusive()
        releaser = threading.Timer(0.05, holder.release)
        releaser.start()
        try:
            contender = topicdock.FileLock(lock_path)
            self.assertIs(contender.try_exclusive(timeout_ms=1000), True)
            contender.release()
        finally:
            releaser.join(timeout=2.0)
            holder.release()

    def test_try_exclusive_zero_timeout_tries_once(self):
        lock_path = self.tmp_root / "surface5.lock"
        held = topicdock.FileLock(lock_path)
        self.assertIs(held.try_exclusive(timeout_ms=0), True)
        try:
            started = time.monotonic()
            self.assertIs(
                topicdock.FileLock(lock_path).try_exclusive(timeout_ms=0), False
            )
            self.assertLess(time.monotonic() - started, 0.05)
        finally:
            held.release()
        topicdock.FileLock(lock_path).release()  # 未持锁幂等空操作


class TestAtomicWriteInvariants(SharedIoTestCase):
    def test_atomic_write_text_replaces_and_leaves_no_tmp(self):
        target = self.workspace_dir / "sub" / "note.txt"
        target.parent.mkdir()
        topicdock.atomic_write_text(target, "第一版")
        topicdock.atomic_write_text(target, "second-longer")
        self.assertEqual(target.read_text(encoding="utf-8"), "second-longer")
        self.assertEqual([p.name for p in target.parent.iterdir()], ["note.txt"])

    def test_atomic_write_text_failure_leaves_no_tmp(self):
        target = self.workspace_dir / "missing-dir" / "note.txt"
        with self.assertRaises(OSError):
            topicdock.atomic_write_text(target, "x")
        self.assertFalse(target.parent.exists())

    def test_atomic_write_text_unique_concurrent_last_writer_wins(self):
        target = self.workspace_dir / "shared.txt"
        values = [f"writer-{index}" for index in range(8)]
        errors: list = []

        def writer(value: str) -> None:
            try:
                topicdock.atomic_write_text_unique(target, value)
            except BaseException as exc:  # pragma: no cover — 线程内异常汇总
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(v,)) for v in values]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertIn(target.read_text(encoding="utf-8"), values)
        self.assertEqual(
            [p.name for p in self.workspace_dir.iterdir()], ["shared.txt"]
        )

    def test_atomic_write_text_unique_failure_leaves_no_tmp(self):
        target = self.workspace_dir / "missing-dir" / "note.txt"
        with self.assertRaises(OSError):
            topicdock.atomic_write_text_unique(target, "x")
        self.assertFalse(target.parent.exists())

    def test_sha_helpers(self):
        self.assertEqual(
            topicdock.sha256_text("abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
        target = self.workspace_dir / "hash.txt"
        topicdock.atomic_write_text(target, "abc")
        self.assertEqual(topicdock.file_sha256(target), topicdock.sha256_text("abc"))
        self.assertEqual(topicdock.file_sha256(self.workspace_dir / "none"), "MISSING")


class TestSymlinkSafeAtomicWrite(SharedIoTestCase):
    """`atomic_write_text_symlink_safe`：普通文件委托 unique 写；链接写真实目标
    且链接本身绝不被替换；悬空链接（目标父目录缺失）与链接环路 → OSError。"""

    def _tmp_leftovers(self, directory: Path) -> list:
        return [p.name for p in directory.iterdir() if ".tmp" in p.name]

    def test_plain_file_target_writes_and_leaves_no_tmp(self):
        target = self.workspace_dir / "plain.txt"
        topicdock.atomic_write_text_symlink_safe(target, "第一版")
        topicdock.atomic_write_text_symlink_safe(target, "second-longer")
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "second-longer")
        self.assertEqual([p.name for p in self.workspace_dir.iterdir()], ["plain.txt"])
        self.assertEqual(self._tmp_leftovers(self.workspace_dir), [])

    def test_symlink_target_writes_real_file_and_keeps_link(self):
        dir_a = self.workspace_dir / "dirA"
        dir_b = self.workspace_dir / "dirB"
        dir_a.mkdir()
        dir_b.mkdir()
        target = dir_a / "target.txt"
        target.write_text("old", encoding="utf-8")
        link = dir_b / "link.mdc"
        link.symlink_to(target)
        topicdock.atomic_write_text_symlink_safe(link, "new-content")
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(target))
        self.assertEqual(target.read_text(encoding="utf-8"), "new-content")
        self.assertEqual([p.name for p in dir_a.iterdir()], ["target.txt"])
        self.assertEqual([p.name for p in dir_b.iterdir()], ["link.mdc"])
        self.assertEqual(self._tmp_leftovers(dir_a), [])
        self.assertEqual(self._tmp_leftovers(dir_b), [])

    def test_dangling_symlink_missing_parent_raises_and_writes_nothing(self):
        dir_a = self.workspace_dir / "dirA"
        dir_a.mkdir()
        link = dir_a / "link.txt"
        link.symlink_to(dir_a / "nosuchdir" / "target.txt")
        with self.assertRaises(OSError):
            topicdock.atomic_write_text_symlink_safe(link, "x")
        self.assertEqual([p.name for p in dir_a.iterdir()], ["link.txt"])
        self.assertEqual(self._tmp_leftovers(dir_a), [])
        self.assertFalse((dir_a / "nosuchdir").exists())

    def test_symlink_loop_raises_and_writes_nothing(self):
        dir_a = self.workspace_dir / "loopA"
        dir_b = self.workspace_dir / "loopB"
        dir_a.mkdir()
        dir_b.mkdir()
        link_a = dir_a / "link_a"
        link_b = dir_b / "link_b"
        link_a.symlink_to(link_b)
        link_b.symlink_to(link_a)
        with self.assertRaises(OSError):
            topicdock.atomic_write_text_symlink_safe(link_a, "x")
        self.assertEqual([p.name for p in dir_a.iterdir()], ["link_a"])
        self.assertEqual([p.name for p in dir_b.iterdir()], ["link_b"])
        self.assertEqual(self._tmp_leftovers(dir_a), [])
        self.assertEqual(self._tmp_leftovers(dir_b), [])


if __name__ == "__main__":
    unittest.main()
