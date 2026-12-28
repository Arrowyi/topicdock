#!/usr/bin/env python3
"""共享切片基座：零领域知识的纯标准库导入与常量（由 scripts/build.py 拼接进各工具产物）。"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path

try:  # POSIX advisory locking
    import fcntl
except ImportError:  # pragma: no cover — Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows record locking
    import msvcrt
except ImportError:  # non-Windows
    msvcrt = None  # type: ignore[assignment]

# 文件锁有界轮询（FileLock.try_exclusive）的默认重试间隔（秒）。
_LOCK_POLL_INTERVAL_SECONDS = 0.01
