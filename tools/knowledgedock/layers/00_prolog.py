#!/usr/bin/env python3
"""KnowledgeDock — 零依赖单文件知识常青库引擎（M3 首批分片：L1–L2 + CLI 骨架）。

Python ≥ 3.9，仅标准库，零第三方依赖。
层级: knowledgedock Prolog（异常/常量）→ L1 store 布局与寻址 → L2 YAML 子集与
Markdown 编解码 → L6 CLI 骨架。共享原语（原子写 / SHA-256 / FileLock）
来自 shared/05_io_lock，拼接后按模块级名直接可用；本目录不重复定义。
"""

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# ===================== knowledgedock 常量（C2 磁盘契约） =====================

KD_SCHEMA_VERSION = 1
KD_STORE_DIRNAME = ".knowledgedock"
KD_STATE_DIRNAME = ".kd"
KD_MARKER_NAME = "store.json"
KD_MARKER_KIND = "knowledgedock"
KD_STORE_MARKER = {"schema_version": KD_SCHEMA_VERSION, "kind": KD_MARKER_KIND}
KD_ENV_STORE_DIR = "KNOWLEDGEDOCK_DIR"
KD_POINTER_RELPATH = ".agents/knowledgedock.json"  # 逐级向上搜索的局部指针
KD_GLOBAL_POINTER_RELPATH = ".agents/knowledgedock/config.json"  # 相对 $HOME 的全局指针
KD_STORE_GITIGNORE = ".kd/\n"

KD_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}\Z")
KD_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")
KD_CAPTURE_STEM_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9]{4}\Z")

KD_CATEGORIES_JSON = "categories.json"
KD_CATEGORIES_SCHEMA_VERSION = 1
KD_CATEGORY_LABEL_MAX_CHARS = 64
KD_DEFAULT_CATEGORY_LABELS = {
    "llm-engineering": "大模型与 Agent 工程",
    "retrieval-and-algorithms": "信息检索与图算法",
    "system-architecture": "系统架构与数据一致性",
    "product-and-tooling": "交互设计与工程工具",
    "information-retrieval": "信息检索",
    "architecture-principles": "架构原则",
    "concurrency": "并发编程",
    "data-lifecycle": "数据生命周期",
    "data-portability": "数据可移植性",
    "interface-design": "接口设计",
    "storage-architecture": "存储架构",
    "general": "通用",
}

KD_STATUS_RAW = "raw"
KD_STATUS_CURATED = "curated"

KD_DOC_CORE_KEYS = (
    "k_uid",
    "title",
    "category",
    "tags",
    "summary",
    "valid_for",
    "status",
    "updated_at",
)
KD_DOC_OPTIONAL_KEYS = ("legacy_slugs",)
KD_BOOK_CORE_KEYS = ("book_id", "title", "category", "summary", "updated_at")
KD_CAPTURE_CORE_KEYS = ("captured_at", "target_slug", "target_k_uid", "source_hint")

KD_TOC_HEADING = "## 阅读目录"
KD_BOOK_PART_HEADING_PREFIX = "### "

# ===================== knowledgedock 退出码契约 =====================

KD_EXIT_OK = 0
KD_EXIT_ERROR = 1
KD_EXIT_USAGE_ERROR = 2
KD_EXIT_UNINITIALIZED_STORE = 3
KD_EXIT_STALE_BASE = 4
KD_EXIT_NOT_FOUND = 5
KD_EXIT_SCHEMA_VERSION = 6
KD_EXIT_INVALID_INPUT = 7


# ===================== knowledgedock 异常（按退出码分类） =====================


class KdError(Exception):
    """knowledgedock 基础异常（未细分错误 → exit 1）。"""


class KdUsageError(KdError):
    """用法错误 → exit 2。"""


class KdUninitializedStoreError(KdError):
    """store 未初始化 → exit 3。"""


class KdStaleBaseError(KdError):
    """并发写守卫：base 已漂移 → exit 4。"""


class KdNotFoundError(KdError):
    """目标不存在 → exit 5。"""


class KdSchemaVersionError(KdError):
    """schema 版本不受支持 → exit 6。"""


class KdInvalidInputError(KdError):
    """输入非法（含 slug / frontmatter 语法违规）→ exit 7。"""


_KD_EXC_EXIT_TABLE = (
    (KdUsageError, KD_EXIT_USAGE_ERROR, "USAGE_ERROR"),
    (KdUninitializedStoreError, KD_EXIT_UNINITIALIZED_STORE, "UNINITIALIZED_STORE"),
    (KdStaleBaseError, KD_EXIT_STALE_BASE, "STALE_BASE"),
    (KdNotFoundError, KD_EXIT_NOT_FOUND, "NOT_FOUND"),
    (KdSchemaVersionError, KD_EXIT_SCHEMA_VERSION, "SCHEMA_VERSION"),
    (KdInvalidInputError, KD_EXIT_INVALID_INPUT, "INVALID_INPUT"),
    (KdError, KD_EXIT_ERROR, "ERROR"),
)


def kd_exit_code(exc: Exception):
    """按异常类匹配返回 (退出码, 状态名)；未匹配回落 (1, "ERROR")。"""
    for exc_type, code, status in _KD_EXC_EXIT_TABLE:
        if isinstance(exc, exc_type):
            return code, status
    return KD_EXIT_ERROR, "ERROR"
