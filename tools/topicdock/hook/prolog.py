#!/usr/bin/env python3
"""TopicDock 独立同步钩子 / 锁自由探针 / stop-guard 内核。

单文件、仅标准库、Python ≥ 3.9、快速启动，绝不 import 引擎。七个子命令：

- `session-start`：TRAE `SessionStart` —— 把 `TOPICDOCK_SESSION_ID` /
  `TOPICDOCK_CLIENT` 写入相应 env 文件（client 严格路由），标记
  `session_started`，并对 watermarks/ 与 stop-guard/ 做白名单 GC。
- `prompt-submit`：TRAE / Claude `UserPromptSubmit` —— 盖 turn 戳、消费
  pending nudge、只读水位探测；无内容 **0 字节 stdout**。
- `probe`：OpenCode 插件 / Cursor / 手工 CLI —— 只读探针；`--stamp-turn`
  盖 turn 戳并消费 pending nudge；`--format json|pointer`。
- `before-prompt` / `post-tool-use` / `after-response` / `stop-check`：
  多宿主 stop-guard 内核（Phase A 记账 → Phase B 硬旁路 → Phase C 决策 →
  Phase D 先持久化后阻断）。

安全包络：只用 `mode=ro` URI 读取（绝不创建 DB、绝不 checkpoint WAL、绝不取
`.topicdock.lock`、绝不运行自愈）；ID 仅 `re.fullmatch` 白名单；指针 0 条存储
正文、0 次 `base_sha` 发放、≤600 字符；任意异常一律 exit 0。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time
import uuid
from pathlib import Path

try:  # POSIX advisory lock for the per-session stop-guard state file
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:  # Windows region lock fallback
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None

_ID_TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_ID_HOP_RE = re.compile(r"^H\d+$")
_ID_ITEM_RE = re.compile(r"^[CRQA]\d+$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# 契约别名（design C1/C3 的命名面）
_TOPIC_ID_RE = _ID_TOPIC_RE
_ITEM_ID_RE = _ID_ITEM_RE
_PENDING_GLOB = ".topicdock-*-pending.json"
_POINTER_LIMIT = 600

_GUARD_LOCK_BUDGET_SECONDS = 0.10
_GUARD_LOCK_STEP_SECONDS = 0.01
_STOP_GUARD_SENTINEL = "[TopicDock stop-guard]"
_ANCHOR_RE = re.compile(
    r"(?:⚓\s*)?TopicDock:\s*([a-z0-9][a-z0-9-]*)\s*"
    r"\(\s*(H\d+)\s*@\s*([0-9a-f]{6,64})"
)
_COMPLETION_SIGNAL_RE = re.compile(
    r"(总结|小结|汇总|收尾|归纳|综上|完成|wrap[- ]?up|summary|recap|"
    r"to summarize|in summary|in conclusion|conclusion|completed|finished|"
    r"all done|next steps)",
    re.IGNORECASE,
)
