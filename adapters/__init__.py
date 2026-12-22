"""`ADAPTER_REGISTRY` —— 客户端元数据与行为的单一事实源（design P2a）。

7 个条目按固定顺序注册：claude, opencode, cursor, codex, trae, trae-cn, grok。
`scripts/install.py` 与 `scripts/install.sh` 都只消费该注册表，不再硬编码客户端表。
"""

from __future__ import annotations

from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .cursor import CursorAdapter
from .grok import GrokAdapter
from .opencode import OpenCodeAdapter
from .product import (
    DEFAULT_PRODUCT,
    INSTALL_TOOL_ORDER,
    PRODUCT_NAMES,
    PRODUCT_SPECS,
    ProductSpec,
    RetiredLegacyFile,
)
from .trae import TraeAdapter, TraeCnAdapter

_ADAPTERS = (
    ClaudeAdapter(),
    OpenCodeAdapter(),
    CursorAdapter(),
    CodexAdapter(),
    TraeAdapter(),
    TraeCnAdapter(),
    GrokAdapter(),
)

ADAPTER_REGISTRY = {adapter.name: adapter for adapter in _ADAPTERS}
CLIENT_NAMES = tuple(ADAPTER_REGISTRY)

__all__ = [
    "ADAPTER_REGISTRY",
    "CLIENT_NAMES",
    "DEFAULT_PRODUCT",
    "INSTALL_TOOL_ORDER",
    "PRODUCT_NAMES",
    "PRODUCT_SPECS",
    "ProductSpec",
    "RetiredLegacyFile",
]
